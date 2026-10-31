from email.utils import parsedate_to_datetime

import csv
import io
import logging
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

import pytz
from astropy.time import Time
from django.conf import settings
from django.db import transaction
from django.http import HttpResponseNotModified, StreamingHttpResponse
from django.utils import timezone
from django.utils.http import http_date
from django.views.decorators.cache import cache_page
from rest_framework import generics, status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from datasets import cloud_status
from datasets.csv_safe import sanitize_csv_cell
from datasets.forms import DateRangeForm, plot_form_from_query
from datasets.models import Dataset
from datasets.plots import additional_plots_components

from . import signing
from .authentication import DeviceHMACAuthentication, LegacyUploadBasicAuthentication
from .permissions import IsActiveUploadDevice
from .replay import (
    ReplayConflict,
    ReplayStoreUnavailable,
    get_success,
    get_success_result,
    mark_success,
    reserve_nonce,
)
from .serializers import (
    BULK_COLUMNS,
    BULK_OPTIONAL_COLUMNS,
    BulkDatasetRowSerializer,
    DatasetSerializer,
)
from .throttles import DownloadRateThrottle, PlotRateThrottle, UploadRateThrottle

logger = logging.getLogger('weather.api')

MAX_JSON_DOWNLOAD_ROWS = 10_000

PLOT_QUERY_KEYS = frozenset({
    'plot_range',
    'time_resolution',
    'start_date',
    'end_date',
    'fresh',
})


def _plot_query_params(request):
    """Strip non-plot GET params (e.g. csrfmiddlewaretoken from dashboard form)."""
    query = request.GET.copy()
    for key in list(query.keys()):
        if key not in PLOT_QUERY_KEYS:
            del query[key]
    for key in ('start_date', 'end_date'):
        if key in query and not str(query.get(key, '')).strip():
            del query[key]
    return query


def _staff_fresh_requested(request) -> bool:
    bypass_key = getattr(settings, 'PLOT_CACHE_BYPASS_QUERY', 'fresh')
    if request.GET.get(bypass_key) != '1':
        return False
    user = getattr(request, 'user', None)
    return bool(user is not None and user.is_authenticated and user.is_staff)


class CreateDatasetView(generics.CreateAPIView):
    """Device HMAC (and optional legacy Basic) POST-only ingestion endpoint."""

    queryset = Dataset.objects.all()
    serializer_class = DatasetSerializer
    authentication_classes = [
        DeviceHMACAuthentication,
        LegacyUploadBasicAuthentication,
    ]
    permission_classes = [IsAuthenticated]
    throttle_classes = [UploadRateThrottle]

    def get_permissions(self):
        mode = getattr(settings, 'UPLOAD_AUTH_MODE', 'hmac_only')
        if mode == 'hmac_only':
            return [IsAuthenticated(), IsActiveUploadDevice()]
        # dual: HMAC devices or legacy basic user
        return [IsAuthenticated()]

    def create(self, request, *args, **kwargs):
        mode = getattr(settings, 'UPLOAD_AUTH_MODE', 'hmac_only')
        hmac_meta = getattr(request, 'upload_hmac', None)
        device = getattr(request, 'upload_device', None)

        if mode == 'hmac_only' and hmac_meta is None:
            return Response(
                {'detail': 'Invalid upload credentials'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if hmac_meta is not None:
            try:
                existing_pk = get_success(
                    hmac_meta['device_id'],
                    hmac_meta['key_id'],
                    hmac_meta['nonce'],
                    hmac_meta['body_digest'],
                )
            except ReplayConflict:
                return Response(
                    {'detail': 'Invalid upload credentials'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            except ReplayStoreUnavailable:
                return Response(
                    {'detail': 'Upload service temporarily unavailable'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            if existing_pk is not None:
                instance = Dataset.objects.filter(pk=existing_pk).first()
                if instance is not None:
                    return Response(
                        DatasetSerializer(instance).data,
                        status=status.HTTP_200_OK,
                    )

            try:
                reservation = reserve_nonce(
                    hmac_meta['device_id'],
                    hmac_meta['key_id'],
                    hmac_meta['nonce'],
                    hmac_meta['body_digest'],
                )
            except ReplayConflict:
                return Response(
                    {'detail': 'Invalid upload credentials'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            except ReplayStoreUnavailable:
                return Response(
                    {'detail': 'Upload service temporarily unavailable'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            if not reservation.created:
                # Concurrent retry while pending — treat as conflict until success stored.
                try:
                    existing_pk = get_success(
                        hmac_meta['device_id'],
                        hmac_meta['key_id'],
                        hmac_meta['nonce'],
                        hmac_meta['body_digest'],
                    )
                except (ReplayConflict, ReplayStoreUnavailable):
                    existing_pk = None
                if existing_pk is not None:
                    instance = Dataset.objects.filter(pk=existing_pk).first()
                    if instance is not None:
                        return Response(
                            DatasetSerializer(instance).data,
                            status=status.HTTP_200_OK,
                        )
                return Response(
                    {'detail': 'Upload already in progress'},
                    status=status.HTTP_409_CONFLICT,
                )

            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            instance = serializer.save(upload_device=device)
            try:
                mark_success(reservation, hmac_meta['body_digest'], instance.pk)
            except ReplayStoreUnavailable:
                logger.error(
                    'replay_mark_failed device=%s key_id=%s pk=%s',
                    hmac_meta['device_id'],
                    hmac_meta['key_id'],
                    instance.pk,
                )
            headers = self.get_success_headers(serializer.data)
            return Response(
                DatasetSerializer(instance).data,
                status=status.HTTP_201_CREATED,
                headers=headers,
            )

        # Legacy Basic path (dual mode only)
        if mode != 'dual':
            return Response(
                {'detail': 'Invalid upload credentials'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        legacy_username = getattr(settings, 'UPLOAD_LEGACY_BASIC_USERNAME', 'data_upload_user')
        if request.user.username != legacy_username or request.user.is_staff:
            return Response(
                {'detail': 'Invalid upload credentials'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return super().create(request, *args, **kwargs)


class BulkFormatError(ValueError):
    pass


def parse_bulk_csv(body: bytes, max_rows: int):
    """
    Header line + data rows -> list of dicts keyed by the header names.

    The header must contain all BULK_COLUMNS and may add BULK_OPTIONAL_COLUMNS
    (any order). Empty cells in optional columns become None.
    """
    try:
        text = body.decode('utf-8')
    except UnicodeDecodeError:
        raise BulkFormatError('body must be UTF-8 text')
    rows = [row for row in csv.reader(io.StringIO(text)) if row and any(cell.strip() for cell in row)]
    if not rows:
        raise BulkFormatError('empty body')
    header = [name.strip() for name in rows[0]]
    allowed = set(BULK_COLUMNS) | set(BULK_OPTIONAL_COLUMNS)
    if (len(set(header)) != len(header) or not set(BULK_COLUMNS) <= set(header)
            or not set(header) <= allowed):
        raise BulkFormatError(
            'header must contain: ' + ','.join(BULK_COLUMNS)
            + ' (optional: ' + ','.join(BULK_OPTIONAL_COLUMNS) + ')'
        )
    data = rows[1:]
    if not data:
        raise BulkFormatError('no data rows')
    if len(data) > max_rows:
        raise BulkFormatError(f'at most {max_rows} rows per request')

    def to_dict(row):
        if len(row) != len(header):
            return None
        item = dict(zip(header, (cell.strip() for cell in row)))
        for name in BULK_OPTIONAL_COLUMNS:
            if item.get(name) == '':
                item[name] = None
        return item

    return [to_dict(row) for row in data]


class BulkCreateDatasetView(APIView):
    """
    Many samples in one WEATHER-HMAC-V1 signed POST (Content-Type: text/csv).

    Invalid rows and samples already stored for this device (same jd, e.g. after a
    retry whose response was lost) are skipped instead of failing the request, so
    one bad sample cannot block the upload of the others. The response summarises
    the outcome; an identical retry (same nonce and body) returns the same summary.
    """

    authentication_classes = [DeviceHMACAuthentication]
    permission_classes = [IsAuthenticated, IsActiveUploadDevice]
    throttle_classes = [UploadRateThrottle]
    hmac_content_type = signing.BULK_CONTENT_TYPE
    max_reported_errors = 10

    @property
    def hmac_canonical_path(self):
        return getattr(
            settings, 'UPLOAD_HMAC_BULK_CANONICAL_PATH', '/weather_station/weather_api/datasets/bulk/',
        )

    def post(self, request, *args, **kwargs):
        hmac_meta = getattr(request, 'upload_hmac', None)
        device = getattr(request, 'upload_device', None)
        if hmac_meta is None or device is None:
            return Response({'detail': 'Invalid upload credentials'}, status=status.HTTP_401_UNAUTHORIZED)
        replay_args = (hmac_meta['device_id'], hmac_meta['key_id'], hmac_meta['nonce'], hmac_meta['body_digest'])

        try:
            previous = get_success_result(*replay_args)
            if previous is not None:
                return Response(previous, status=status.HTTP_200_OK)
            reservation = reserve_nonce(*replay_args)
        except ReplayConflict:
            return Response({'detail': 'Invalid upload credentials'}, status=status.HTTP_401_UNAUTHORIZED)
        except ReplayStoreUnavailable:
            return Response(
                {'detail': 'Upload service temporarily unavailable'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not reservation.created:
            return Response({'detail': 'Upload already in progress'}, status=status.HTTP_409_CONFLICT)

        max_rows = int(getattr(settings, 'BULK_UPLOAD_MAX_ROWS', 600))
        try:
            rows = parse_bulk_csv(request.body, max_rows)
        except BulkFormatError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        valid, errors = [], []
        for number, row in enumerate(rows, start=1):
            if row is None:
                errors.append({'row': number, 'errors': {'row': 'wrong number of columns'}})
                continue
            serializer = BulkDatasetRowSerializer(data=row)
            if serializer.is_valid():
                valid.append(serializer.validated_data)
            else:
                errors.append({'row': number, 'errors': serializer.errors})

        # Skip samples already stored for this device (and repeats within the batch)
        duplicates = 0
        objects = []
        if valid:
            jds = [item['jd'] for item in valid]
            seen = {
                round(jd, 7) for jd in Dataset.objects.filter(
                    upload_device=device, jd__gte=min(jds) - 1e-6, jd__lte=max(jds) + 1e-6,
                ).values_list('jd', flat=True)
            }
            for item in valid:
                key = round(item['jd'], 7)
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                objects.append(Dataset(upload_device=device, **item))
        with transaction.atomic():
            Dataset.objects.bulk_create(objects, batch_size=500)

        result = {
            'created': len(objects),
            'rejected': len(errors),
            'duplicates': duplicates,
            'errors': errors[:self.max_reported_errors],
        }
        if errors:
            logger.info(
                'bulk_upload device=%s created=%d rejected=%d duplicates=%d',
                device.device_id, len(objects), len(errors), duplicates,
            )
        try:
            mark_success(reservation, hmac_meta['body_digest'], None, result=result)
        except ReplayStoreUnavailable:
            logger.error('replay_mark_failed device=%s key_id=%s bulk', device.device_id, hmac_meta['key_id'])
        return Response(result, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([])
@permission_classes([AllowAny])
def dataset_detail_not_allowed(request, pk=None):
    return Response(
        {'detail': 'Method not allowed.'},
        status=status.HTTP_405_METHOD_NOT_ALLOWED,
    )


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([PlotRateThrottle])
def additional_plots(request):
    form = plot_form_from_query(_plot_query_params(request))
    if not form.is_valid():
        return Response(
            {'code': 'invalid_plot_params', 'detail': 'Invalid plot parameters'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    fresh = _staff_fresh_requested(request)
    script, figures, plot_meta = additional_plots_components(
        fresh=fresh,
        **form.cleaned_data,
    )
    payload = {
        'script': script,
        'figures': figures,
        'cache_hit': plot_meta.get('cache_hit', False),
    }
    if figures.get('note'):
        payload['note'] = figures['note']
    return Response(payload)


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def get_last_dataset(request):
    dataset = (
        Dataset.objects
        .order_by('-added_on', '-jd', '-pk')
        .first()
    )
    if dataset is None:
        return Response(
            {'detail': 'No datasets available.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    payload = dict(DatasetSerializer(dataset).data)
    payload['cloud_status'] = cloud_status.current_status()
    return Response(payload)


def datetime_to_jd(dt):
    """Convert datetime or date to Julian Date."""
    if isinstance(dt, date) and not isinstance(dt, datetime):
        dt = datetime.combine(dt, time.min)

    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)

    dt_utc = dt.astimezone(pytz.UTC)
    return Time(dt_utc).jd


def _download_error_response(exc):
    logger.exception('download_csv failed')
    message = 'Internal server error'
    if settings.DEBUG:
        message = str(exc)
    return Response(
        {'status': 'error', 'message': message},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([DownloadRateThrottle])
@cache_page(60)
def download_csv(request):
    """
    API endpoint to generate CSV data.
    Returns streamed CSV (preferred) or a limited JSON payload.
    """
    try:
        if request.GET.get('last_24h'):
            end_date = timezone.now()
            start_date = end_date - timedelta(hours=24)
            start_jd = datetime_to_jd(start_date)
            end_jd = datetime_to_jd(end_date)
        elif 'start_date' in request.GET and 'end_date' in request.GET:
            date_form = DateRangeForm(request.GET)
            if date_form.is_valid():
                start_date = date_form.cleaned_data['start_date']
                end_date = date_form.cleaned_data['end_date']
                end_date = datetime.combine(end_date, time.max)
                end_date = timezone.make_aware(end_date)
                start_jd = datetime_to_jd(start_date)
                end_jd = datetime_to_jd(end_date)
            else:
                return Response({
                    'status': 'error',
                    'errors': date_form.errors,
                }, status=status.HTTP_400_BAD_REQUEST)
        else:
            end_date = timezone.now()
            start_date = end_date - timedelta(days=1)
            start_jd = datetime_to_jd(start_date)
            end_jd = datetime_to_jd(end_date)

        start_time = datetime.now()
        qs = Dataset.objects.filter(jd__range=[start_jd, end_jd]).order_by('jd')

        latest = qs.order_by('-added_on').values('added_on').first()
        last_modified = latest['added_on'] if latest and latest['added_on'] else None

        etag = None
        if last_modified is not None:
            try:
                etag = (
                    f'W/"{int(start_jd * 1e6)}-{int(end_jd * 1e6)}'
                    f'-{int(last_modified.timestamp())}"'
                )
            except Exception:
                etag = None

        inm = request.META.get('HTTP_IF_NONE_MATCH')
        ims = request.META.get('HTTP_IF_MODIFIED_SINCE')
        if etag and inm and inm == etag:
            not_mod = HttpResponseNotModified()
            not_mod['ETag'] = etag
            if last_modified:
                not_mod['Last-Modified'] = http_date(last_modified.timestamp())
            return not_mod
        if last_modified and ims:
            try:
                ims_dt = parsedate_to_datetime(ims)
                if ims_dt.tzinfo is None:
                    ims_dt = ims_dt.replace(tzinfo=dt_timezone.utc)
                if last_modified <= ims_dt:
                    not_mod = HttpResponseNotModified()
                    if etag:
                        not_mod['ETag'] = etag
                    not_mod['Last-Modified'] = http_date(last_modified.timestamp())
                    return not_mod
            except Exception:
                pass

        wants_csv = (
            request.GET.get('dl') == 'csv'
            or 'text/csv' in request.META.get('HTTP_ACCEPT', '')
        )
        if wants_csv:
            field_names = [
                'pk', 'jd', 'temperature', 'sky_temp', 'box_temp',
                'pressure', 'humidity', 'illuminance', 'wind_speed',
                'rain', 'is_raining', 'pm1_0', 'pm2_5', 'pm10', 'uv_index',
                'supply_voltage', 'supply_current',
                'note', 'merged', 'added_on', 'last_modified',
            ]

            class Echo:
                def write(self, value):
                    return value

            echo = Echo()
            writer = csv.writer(echo)

            def row_iter():
                yield writer.writerow(field_names)
                for row in qs.values_list(*field_names).iterator(chunk_size=2000):
                    normalized = []
                    for value in row:
                        if value is None:
                            normalized.append('')
                            continue
                        if isinstance(value, float):
                            if value != value or value in (float('inf'), float('-inf')):
                                normalized.append('')
                            else:
                                normalized.append(value)
                        elif isinstance(value, str):
                            normalized.append(sanitize_csv_cell(value))
                        else:
                            # Datetimes and ints: stringify then sanitize if needed
                            if hasattr(value, 'isoformat'):
                                normalized.append(value.isoformat())
                            else:
                                normalized.append(sanitize_csv_cell(value))
                    yield writer.writerow(normalized)

            response = StreamingHttpResponse(row_iter(), content_type='text/csv')
            if request.GET.get('last_24h'):
                filename = 'weather_last24h.csv'
            elif 'start_date' in request.GET and 'end_date' in request.GET:
                filename = (
                    f"weather_{request.GET.get('start_date')}_"
                    f"{request.GET.get('end_date')}.csv"
                )
            else:
                filename = 'weather_data.csv'
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            response['Cache-Control'] = 'public, max-age=60'
            if etag:
                response['ETag'] = etag
            if last_modified:
                response['Last-Modified'] = http_date(last_modified.timestamp())
            duration_ms = (datetime.now() - start_time).total_seconds() * 1000
            logger.info(
                'download_csv csv range=[%s,%s] duration_ms=%.1f',
                start_jd, end_jd, duration_ms,
            )
            return response

        row_count = qs.count()
        if row_count > MAX_JSON_DOWNLOAD_ROWS:
            return Response({
                'status': 'error',
                'message': (
                    f'JSON export limited to {MAX_JSON_DOWNLOAD_ROWS} rows. '
                    'Use dl=csv for full export.'
                ),
            }, status=status.HTTP_400_BAD_REQUEST)

        serializer = DatasetSerializer(qs, many=True)
        resp = Response({'status': 'success', 'data': serializer.data})
        resp['Cache-Control'] = 'public, max-age=60'
        if etag:
            resp['ETag'] = etag
        if last_modified:
            resp['Last-Modified'] = http_date(last_modified.timestamp())
        duration_ms = (datetime.now() - start_time).total_seconds() * 1000
        logger.info(
            'download_csv json range=[%s,%s] rows=%s duration_ms=%.1f',
            start_jd, end_jd, len(serializer.data), duration_ms,
        )
        return resp

    except Exception as exc:
        return _download_error_response(exc)
