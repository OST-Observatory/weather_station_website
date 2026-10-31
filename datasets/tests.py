import base64
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

import numpy as np
from astropy.time import Time
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from . import cloud_detection, cloud_status
from .models import CloudBin, Dataset
from .plot_cache import plot_cache_enabled
from .plot_db import fetch_binned_rows, should_use_postgres_binning
from .plots import default_plots


@override_settings(UPLOAD_AUTH_MODE='dual')
class DatasetAPITests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='data_upload_user',
            password='test-password',
        )
        self.client = APIClient()
        self.create_url = reverse('datasets-api:dataset-create')
        self.detail_url = reverse('datasets-api:dataset-detail', kwargs={'pk': 1})
        self.last_url = reverse('datasets-api:last_dataset')
        self.download_url = reverse('datasets-api:download-csv')

    def _auth_header(self):
        token = base64.b64encode(b'data_upload_user:test-password').decode('ascii')
        return {'HTTP_AUTHORIZATION': f'Basic {token}'}

    def _sample_payload(self, **overrides):
        payload = {
            'jd': Time.now().jd,
            'temperature': 12.5,
            'pressure': 1013.0,
            'humidity': 55.0,
            'illuminance': 1000.0,
            'wind_speed': 3.0,
            'sky_temp': 10.0,
            'box_temp': 15.0,
            'rain': 0.0,
            'is_raining': 0,
            'pm1_0': 8,
            'pm2_5': 12,
            'pm10': 18,
            'uv_index': 3,
        }
        payload.update(overrides)
        return payload

    def test_create_dataset_authenticated(self):
        response = self.client.post(
            self.create_url,
            self._sample_payload(),
            format='json',
            **self._auth_header(),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Dataset.objects.count(), 1)

    def test_create_dataset_unauthenticated(self):
        response = self.client.post(
            self.create_url,
            self._sample_payload(),
            format='json',
        )
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_update_delete_forbidden(self):
        dataset = Dataset.objects.create(**self._sample_payload())
        detail_url = reverse('datasets-api:dataset-detail', kwargs={'pk': dataset.pk})

        put_response = self.client.put(
            detail_url,
            self._sample_payload(temperature=20.0),
            format='json',
            **self._auth_header(),
        )
        delete_response = self.client.delete(detail_url, **self._auth_header())

        self.assertEqual(put_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(delete_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_last_dataset_empty_db(self):
        response = self.client.get(self.last_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_last_dataset_multiple_same_added_on(self):
        shared_added_on = timezone.now()
        older = Dataset.objects.create(
            **self._sample_payload(jd=Time.now().jd - 0.01),
            added_on=shared_added_on,
        )
        newer = Dataset.objects.create(
            **self._sample_payload(jd=Time.now().jd),
            added_on=shared_added_on,
        )

        response = self.client.get(self.last_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['pk'], newer.pk)
        self.assertNotEqual(response.data['pk'], older.pk)

    def test_download_csv_invalid_range(self):
        start = date.today() - timedelta(days=40)
        end = date.today()
        response = self.client.get(self.download_url, {
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'dl': 'csv',
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_serializer_readonly_merged(self):
        response = self.client.post(
            self.create_url,
            self._sample_payload(merged=True),
            format='json',
            **self._auth_header(),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(Dataset.objects.get().merged)

    def test_create_dataset_accepts_anemometer_revolutions(self):
        response = self.client.post(
            self.create_url,
            self._sample_payload(wind_speed=139.0),
            format='json',
            **self._auth_header(),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Dataset.objects.get().wind_speed, 139.0)

    def test_create_dataset_rejects_excessive_wind_revolutions(self):
        response = self.client.post(
            self.create_url,
            self._sample_payload(wind_speed=501.0),
            format='json',
            **self._auth_header(),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class DashboardTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch('datasets.views.Observer')
    def test_dashboard_no_data(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')

        response = Client().get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Clear')
        self.assertContains(response, 'wi-day-sunny')
        self.assertContains(response, 'Expand to load additional plots')

    @patch('datasets.views.Observer')
    def test_dashboard_sets_no_cookies(self, mock_observer_cls):
        # The privacy policy says public visitors get no cookie at all.
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')

        response = Client().get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.cookies), 0)
        self.assertNotContains(response, 'csrfmiddlewaretoken')

    @patch('datasets.views.Observer')
    def test_dashboard_fresh_query_ignored_for_anonymous(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')

        params = {
            'plot_range': '0.5',
            'time_resolution': '300',
        }
        with patch('datasets.views.default_plots', wraps=default_plots) as mocked:
            Client().get(reverse('dashboard'), {**params, 'fresh': '1'})
            self.assertEqual(mocked.call_count, 1)
            self.assertFalse(mocked.call_args_list[0].kwargs.get('fresh'))

    @patch('datasets.views.Observer')
    def test_dashboard_clean_url_exposes_plot_defaults(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')

        response = Client().get(reverse('dashboard'))
        self.assertContains(response, '"plot_range": "0.5"')
        self.assertContains(response, '"time_resolution": "300"')

    def test_additional_plots_without_query_uses_defaults(self):
        Dataset.objects.create(
            jd=Time.now().jd,
            temperature=10.0,
            pressure=1010.0,
            humidity=50.0,
            illuminance=100.0,
            wind_speed=1.0,
            sky_temp=8.0,
            box_temp=12.0,
            rain=0.0,
            is_raining=0,
            pm1_0=8,
            pm2_5=12,
            pm10=18,
            uv_index=3,
        )
        response = APIClient().get(reverse('datasets-api:additional-plots'))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('figures', response.data)

    def test_additional_plots_empty_database(self):
        response = APIClient().get(reverse('datasets-api:additional-plots'), {
            'plot_range': '0.5',
            'time_resolution': '300',
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data.get('script'), '')
        self.assertEqual(response.data.get('figures'), {})

    def test_additional_plots_ignores_csrf_query_param(self):
        Dataset.objects.create(
            jd=Time.now().jd,
            temperature=10.0,
            pressure=1010.0,
            humidity=50.0,
            illuminance=100.0,
            wind_speed=1.0,
            sky_temp=8.0,
            box_temp=12.0,
            rain=0.0,
            is_raining=0,
            pm1_0=8,
            pm2_5=12,
            pm10=18,
            uv_index=3,
        )
        response = APIClient().get(reverse('datasets-api:additional-plots'), {
            'plot_range': '0.5',
            'time_resolution': '300',
            'csrfmiddlewaretoken': 'should-be-ignored',
            'start_date': '',
            'end_date': '',
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch('datasets.views.Observer')
    def test_additional_plots_endpoint(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')

        Dataset.objects.create(
            jd=Time.now().jd,
            temperature=10.0,
            pressure=1010.0,
            humidity=50.0,
            illuminance=100.0,
            wind_speed=1.0,
            sky_temp=8.0,
            box_temp=12.0,
            rain=0.0,
            is_raining=0,
            pm1_0=8,
            pm2_5=12,
            pm10=18,
            uv_index=3,
        )
        response = APIClient().get(reverse('datasets-api:additional-plots'), {
            'plot_range': '0.5',
            'time_resolution': '300',
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('script', response.data)
        self.assertIn('figures', response.data)
        self.assertIn('temp_combined', response.data['figures'])
        self.assertIn('uv_index', response.data['figures'])
        for key, div_html in response.data['figures'].items():
            if key == 'note':
                continue
            self.assertIn('id="', div_html)
            div_id = div_html.split('id="', 1)[1].split('"', 1)[0]
            self.assertIn(div_id, response.data['script'])


class PlotDbTests(TestCase):
    def test_should_use_postgres_binning_sqlite(self):
        self.assertFalse(should_use_postgres_binning(7))

    @patch('datasets.plot_db.is_postgresql', return_value=True)
    def test_should_use_postgres_binning_long_range(self, _mock_pg):
        self.assertFalse(should_use_postgres_binning(0.5))
        self.assertTrue(should_use_postgres_binning(7))

    def test_fetch_binned_rows_rejects_unknown_column(self):
        with self.assertRaises(ValueError):
            fetch_binned_rows(0.0, 1.0, 300, ['not_a_field'])

    def test_fetch_binned_rows_accepts_numpy_jd_scalars(self):
        import numpy as np
        from unittest.mock import MagicMock, patch

        jd = Time.now().jd
        Dataset.objects.create(
            jd=float(jd),
            temperature=10.0,
            pressure=1010.0,
            humidity=50.0,
            illuminance=100.0,
            wind_speed=1.0,
            rain=0.0,
            is_raining=0,
        )
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [(float(jd), 10.0)]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        with patch('datasets.plot_db.is_postgresql', return_value=True), patch(
            'datasets.plot_db.connection', mock_conn,
        ):
            fetch_binned_rows(
                np.float64(jd - 1),
                np.float64(jd),
                300,
                ['temperature'],
            )

        sql_params = mock_cursor.execute.call_args[0][1]
        self.assertIsInstance(sql_params[0], float)
        self.assertNotEqual(type(sql_params[0]).__module__, 'numpy')


class PlotCacheTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_plot_cache_fine_resolution_bypass(self):
        self.assertFalse(plot_cache_enabled(time_resolution=1, fresh=False))
        self.assertFalse(plot_cache_enabled(time_resolution=30, fresh=False))

    def test_plot_cache_coarse_enabled(self):
        self.assertTrue(plot_cache_enabled(time_resolution=60, fresh=False))
        self.assertTrue(plot_cache_enabled(time_resolution=300, fresh=False))

    def test_plot_cache_fresh_bypass(self):
        self.assertFalse(plot_cache_enabled(time_resolution=300, fresh=True))

    @override_settings(PLOT_CACHE_TTL_SECONDS=300)
    def test_plot_cache_coarse_live_hits(self):
        jd = Time.now().jd
        Dataset.objects.create(
            jd=jd,
            temperature=12.0,
            pressure=1013.0,
            humidity=55.0,
            illuminance=500.0,
            wind_speed=2.0,
            rain=0.0,
            is_raining=0,
        )
        params = {
            'plot_range': 0.041666667,
            'time_resolution': '300',
        }
        _, _, first_meta = default_plots(fresh=False, **params)
        _, _, second_meta = default_plots(fresh=False, **params)
        self.assertFalse(first_meta['cache_hit'])
        self.assertTrue(second_meta['cache_hit'])

    @override_settings(PLOT_CACHE_TTL_SECONDS=300)
    def test_plot_cache_fine_resolution_no_hit(self):
        jd = Time.now().jd
        Dataset.objects.create(
            jd=jd,
            temperature=12.0,
            pressure=1013.0,
            humidity=55.0,
            illuminance=500.0,
            wind_speed=2.0,
            rain=0.0,
            is_raining=0,
        )
        params = {
            'plot_range': 0.041666667,
            'time_resolution': '1',
        }
        _, _, first_meta = default_plots(fresh=False, **params)
        _, _, second_meta = default_plots(fresh=False, **params)
        self.assertFalse(first_meta['cache_enabled'])
        self.assertFalse(second_meta['cache_hit'])

    @override_settings(PLOT_CACHE_TTL_SECONDS=300)
    def test_plot_cache_invalidates_on_new_row(self):
        jd = Time.now().jd
        Dataset.objects.create(
            jd=jd - 0.001,
            temperature=12.0,
            pressure=1013.0,
            humidity=55.0,
            illuminance=500.0,
            wind_speed=2.0,
            rain=0.0,
            is_raining=0,
        )
        params = {
            'plot_range': 0.5,
            'time_resolution': '300',
        }
        default_plots(fresh=False, **params)
        Dataset.objects.create(
            jd=jd,
            temperature=13.0,
            pressure=1014.0,
            humidity=56.0,
            illuminance=600.0,
            wind_speed=3.0,
            rain=0.0,
            is_raining=0,
        )
        _, _, third_meta = default_plots(fresh=False, **params)
        self.assertFalse(third_meta['cache_hit'])


class PlotTimezoneTests(TestCase):
    def test_jd_array_to_local_dt_uses_berlin_wall_clock(self):
        from datetime import datetime as dt

        from bokeh.util.serialization import convert_datetime_type

        from .plots import (
            _plot_axis_label,
            _plot_axis_label_from_series,
            jd_array_to_local_dt,
        )

        # Noon UTC → 14:00 CEST in summer, 13:00 CET in winter
        summer_jd = Time('2024-07-01T12:00:00').jd
        winter_jd = Time('2024-01-15T12:00:00').jd
        summer_dt, winter_dt = jd_array_to_local_dt([summer_jd, winter_jd])

        self.assertIsNone(summer_dt.tzinfo)
        self.assertIsNone(winter_dt.tzinfo)
        self.assertEqual(summer_dt.hour, 14)
        self.assertEqual(winter_dt.hour, 13)
        self.assertEqual(_plot_axis_label(summer_dt), 'Time [CEST]')
        self.assertEqual(_plot_axis_label(winter_dt), 'Time [CET]')
        self.assertEqual(
            _plot_axis_label_from_series([winter_dt, summer_dt]),
            'Time [CET/CEST]',
        )

        # Bokeh encodes naive wall-clock as that clock time in UTC ms, so ticks
        # show local civil time (14:00 for summer, not 12:00 UTC).
        self.assertEqual(
            convert_datetime_type(summer_dt),
            convert_datetime_type(dt(2024, 7, 1, 14, 0)),
        )
        self.assertEqual(
            convert_datetime_type(winter_dt),
            convert_datetime_type(dt(2024, 1, 15, 13, 0)),
        )

    @override_settings(PLOT_DISPLAY_TIMEZONE='UTC')
    def test_plot_timezone_setting_utc(self):
        from .plots import _plot_axis_label, jd_array_to_local_dt

        summer_jd = Time('2024-07-01T12:00:00').jd
        summer_dt = jd_array_to_local_dt([summer_jd])[0]
        self.assertEqual(summer_dt.hour, 12)
        self.assertEqual(_plot_axis_label(summer_dt), 'Time [UTC]')

    @override_settings(PLOT_DISPLAY_TIMEZONE='America/New_York')
    def test_plot_timezone_setting_new_york(self):
        from .plots import _plot_axis_label, jd_array_to_local_dt

        # Noon UTC → 08:00 EDT in summer
        summer_jd = Time('2024-07-01T12:00:00').jd
        summer_dt = jd_array_to_local_dt([summer_jd])[0]
        self.assertEqual(summer_dt.hour, 8)
        self.assertEqual(_plot_axis_label(summer_dt), 'Time [EDT]')


class SecurityRemediationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.create_url = reverse('datasets-api:dataset-create')

    def _sample_payload(self, **overrides):
        payload = {
            'jd': Time.now().jd,
            'temperature': 12.5,
            'pressure': 1013.0,
            'humidity': 55.0,
            'illuminance': 1000.0,
            'wind_speed': 3.0,
            'sky_temp': 10.0,
            'box_temp': 15.0,
            'rain': 0.0,
            'is_raining': 0,
            'pm1_0': 8,
            'pm2_5': 12,
            'pm10': 18,
            'uv_index': 3,
        }
        payload.update(overrides)
        return payload

    def _provision_device(self, device_id='test-device', key_id='key1', secret=None):
        from django.utils import timezone as dj_tz

        from datasets.credentials import encrypt_secret
        from datasets.models import UploadDevice, UploadSigningKey

        if secret is None:
            secret = bytes.fromhex('00' * 32)
        user = User.objects.create_user(username=f'upload_{device_id}', password=None)
        user.set_unusable_password()
        user.save()
        device = UploadDevice.objects.create(
            device_id=device_id,
            label=device_id,
            service_user=user,
        )
        UploadSigningKey.objects.create(
            device=device,
            key_id=key_id,
            encrypted_secret=encrypt_secret(secret),
            valid_from=dj_tz.now(),
        )
        return device, secret

    def test_csv_formula_injection_neutralized(self):
        from datasets.csv_safe import sanitize_csv_cell

        self.assertTrue(sanitize_csv_cell('=1+1').startswith("'"))
        self.assertTrue(sanitize_csv_cell('  +cmd').startswith("'"))
        self.assertTrue(sanitize_csv_cell('@SUM(A1)').startswith("'"))
        self.assertEqual(sanitize_csv_cell('normal note'), 'normal note')

        Dataset.objects.create(**self._sample_payload(note='=CMD()'))
        response = self.client.get(reverse('datasets-api:download-csv'), {'dl': 'csv'})
        self.assertEqual(response.status_code, 200)
        body = b''.join(response.streaming_content).decode('utf-8')
        self.assertIn("'=CMD()", body)

    def test_additional_plots_xss_payload_not_reflected(self):
        response = self.client.get(reverse('datasets-api:additional-plots'), {
            'plot_range': '<script>alert(1)</script>',
            'time_resolution': '300',
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn('<script>', str(response.data))
        self.assertEqual(response.data.get('code'), 'invalid_plot_params')

    def test_jd_rejects_nan_and_old(self):
        User.objects.create_user(username='data_upload_user', password='test-password')
        token = base64.b64encode(b'data_upload_user:test-password').decode('ascii')
        with override_settings(UPLOAD_AUTH_MODE='dual'):
            # form-urlencoded avoids JSON NaN encoding issues
            response = self.client.post(
                self.create_url,
                {'jd': 'nan', 'temperature': 12.5, 'pressure': 1013.0, 'humidity': 55.0,
                 'illuminance': 1000.0, 'wind_speed': 3.0, 'sky_temp': 10.0, 'box_temp': 15.0,
                 'rain': 0.0, 'is_raining': 0, 'pm1_0': 8, 'pm2_5': 12, 'pm10': 18, 'uv_index': 3},
                HTTP_AUTHORIZATION=f'Basic {token}',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            response = self.client.post(
                self.create_url,
                self._sample_payload(jd=Time.now().jd - 2.0),
                format='json',
                HTTP_AUTHORIZATION=f'Basic {token}',
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_hmac_upload_and_idempotent_retry(self):
        import hashlib
        import hmac as hmac_mod
        import time as time_mod

        from datasets.hmac_client import build_canonical, encode_form

        device, secret = self._provision_device()
        payload = self._sample_payload()
        body = encode_form(payload)
        ts = str(int(time_mod.time()))
        nonce = 'aabbccddeeff00112233445566778899'
        canonical = build_canonical(
            device_id=device.device_id,
            key_id='key1',
            timestamp=ts,
            nonce=nonce,
            body=body,
        )
        signature = hmac_mod.new(secret, canonical.encode('utf-8'), hashlib.sha256).hexdigest()
        headers = {
            'HTTP_X_WEATHER_DEVICE': device.device_id,
            'HTTP_X_WEATHER_KEY_ID': 'key1',
            'HTTP_X_WEATHER_TIMESTAMP': ts,
            'HTTP_X_WEATHER_NONCE': nonce,
            'HTTP_X_WEATHER_SIGNATURE': signature,
        }
        with override_settings(UPLOAD_AUTH_MODE='hmac_only'):
            r1 = self.client.post(
                self.create_url,
                data=body,
                content_type='application/x-www-form-urlencoded',
                **headers,
            )
            r2 = self.client.post(
                self.create_url,
                data=body,
                content_type='application/x-www-form-urlencoded',
                **headers,
            )
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertEqual(Dataset.objects.count(), 1)
        self.assertEqual(Dataset.objects.get().upload_device_id, device.pk)

    def test_hmac_rejects_body_tamper(self):
        device, secret = self._provision_device(device_id='tamper-dev', key_id='k2')
        from datasets.hmac_client import encode_form, build_canonical
        import hashlib
        import hmac as hmac_mod
        import time as time_mod

        payload = self._sample_payload()
        body = encode_form(payload)
        ts = str(int(time_mod.time()))
        nonce = '11223344556677889900aabbccddeeff'
        canonical = build_canonical(
            device_id=device.device_id,
            key_id='k2',
            timestamp=ts,
            nonce=nonce,
            body=body,
        )
        signature = hmac_mod.new(secret, canonical.encode('utf-8'), hashlib.sha256).hexdigest()
        tampered = body + b'&note=x'
        with override_settings(UPLOAD_AUTH_MODE='hmac_only'):
            response = self.client.post(
                self.create_url,
                data=tampered,
                content_type='application/x-www-form-urlencoded',
                HTTP_X_WEATHER_DEVICE=device.device_id,
                HTTP_X_WEATHER_KEY_ID='k2',
                HTTP_X_WEATHER_TIMESTAMP=ts,
                HTTP_X_WEATHER_NONCE=nonce,
                HTTP_X_WEATHER_SIGNATURE=signature,
            )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_hmac_only_rejects_basic(self):
        User.objects.create_user(username='data_upload_user', password='test-password')
        token = base64.b64encode(b'data_upload_user:test-password').decode('ascii')
        with override_settings(UPLOAD_AUTH_MODE='hmac_only'):
            response = self.client.post(
                self.create_url,
                self._sample_payload(),
                format='json',
                HTTP_AUTHORIZATION=f'Basic {token}',
            )
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_signing_helpers_stable(self):
        from datasets.api import signing

        body = b'jd=2460000.00000&temperature=20.00'
        digest = signing.body_sha256_hex(body)
        self.assertEqual(
            digest,
            '272add28edef85bb137dd1dec6f7c69d5a74f13f2032f00507465a8e564fb7f9',
        )
        canonical = signing.canonical_string(
            method='POST',
            path='/weather_station/weather_api/datasets/',
            content_type='application/x-www-form-urlencoded',
            device_id='test-device',
            key_id='key1',
            timestamp='1700000000',
            nonce='00112233445566778899aabbccddeeff',
            body_digest_hex=digest,
        )
        secret = bytes.fromhex('00' * 32)
        sig = signing.sign_canonical(secret, canonical)
        self.assertEqual(
            sig,
            '17dcbd5904c2dbf8a7780e2e90a8b63cb91fda199810fa18a24b1a3fb9a87c3c',
        )
        self.assertTrue(signing.verify_signature(secret, canonical, sig))


class BulkUploadTests(TestCase):
    """Bulk endpoint datasets/bulk/: CSV body, WEATHER-HMAC-V1 bound to its own path."""

    VECTOR_BODY = (
        b'jd,temperature,pressure,humidity,illuminance,wind_speed,rain,sky_temp,box_temp,'
        b'is_raining,pm1_0,pm2_5,pm10,uv_index\n'
        b'2460000.0000000,20.00,1013.00,50.00,100.000,0,0.00,10.00,15.00,0,1,2,3,0\n'
    )

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.url = reverse('datasets-api:dataset-bulk-create')
        self.device, self.secret = SecurityRemediationTests._provision_device(self)

    def _row(self, offset_s=0.0, **overrides):
        row = SecurityRemediationTests._sample_payload(self, **overrides)
        if 'jd' not in overrides:
            row['jd'] = f'{Time.now().jd - 0.01 + offset_s / 86400.0:.7f}'
        return row

    def _post(self, body, *, path=None, content_type=None, nonce=None, headers_ct=None):
        from datasets.hmac_client import BULK_CONTENT_TYPE, BULK_PATH, sign_body

        _, headers = sign_body(
            self.secret, device_id=self.device.device_id, key_id='key1', body=body,
            nonce=nonce, path=path or BULK_PATH, content_type=content_type or BULK_CONTENT_TYPE,
        )
        meta = {
            'HTTP_X_WEATHER_DEVICE': headers['X-Weather-Device'],
            'HTTP_X_WEATHER_KEY_ID': headers['X-Weather-Key-Id'],
            'HTTP_X_WEATHER_TIMESTAMP': headers['X-Weather-Timestamp'],
            'HTTP_X_WEATHER_NONCE': headers['X-Weather-Nonce'],
            'HTTP_X_WEATHER_SIGNATURE': headers['X-Weather-Signature'],
        }
        return self.client.post(
            self.url, data=body, content_type=headers_ct or headers['Content-Type'], **meta,
        )

    def test_bulk_upload_and_idempotent_retry(self):
        from datasets.hmac_client import encode_bulk_csv

        body = encode_bulk_csv([self._row(i) for i in range(3)])
        nonce = 'aabbccddeeff00112233445566778899'
        r1 = self._post(body, nonce=nonce)
        r2 = self._post(body, nonce=nonce)
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r1.data['created'], 3)
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertEqual(r2.data, r1.data)
        self.assertEqual(Dataset.objects.filter(upload_device=self.device).count(), 3)

    def test_bulk_skips_invalid_rows_and_duplicates(self):
        from datasets.hmac_client import encode_bulk_csv

        first = self._row(0)
        body = encode_bulk_csv([first, self._row(1, pressure=-215.1), self._row(2)])
        r1 = self._post(body)
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual((r1.data['created'], r1.data['rejected']), (2, 1))
        self.assertEqual(r1.data['errors'][0]['row'], 2)
        self.assertIn('pressure', r1.data['errors'][0]['errors'])

        # Retry with a new nonce after a lost response: the stored sample is skipped
        r2 = self._post(encode_bulk_csv([first, self._row(3)]))
        self.assertEqual((r2.data['created'], r2.data['duplicates']), (1, 1))
        self.assertEqual(Dataset.objects.count(), 3)

    def test_bulk_signature_bound_to_path_and_content_type(self):
        from datasets.hmac_client import CONTENT_TYPE, DEFAULT_PATH, encode_bulk_csv

        body = encode_bulk_csv([self._row(0)])
        # Signed for the single-sample path
        self.assertEqual(self._post(body, path=DEFAULT_PATH).status_code, status.HTTP_401_UNAUTHORIZED)
        # Signed and sent as form-urlencoded
        self.assertEqual(
            self._post(body, content_type=CONTENT_TYPE).status_code, status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(Dataset.objects.count(), 0)

    def test_bulk_format_errors(self):
        from datasets.hmac_client import encode_bulk_csv

        missing_column = b'jd,temperature\n2460000.0,20.0\n'
        self.assertEqual(self._post(missing_column).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._post(b'').status_code, status.HTTP_400_BAD_REQUEST)
        with override_settings(BULK_UPLOAD_MAX_ROWS=2):
            body = encode_bulk_csv([self._row(i) for i in range(3)])
            self.assertEqual(self._post(body).status_code, status.HTTP_400_BAD_REQUEST)

    def test_single_endpoint_signature_rejected_at_bulk_and_vice_versa(self):
        from datasets.hmac_client import encode_form

        body = encode_form(SecurityRemediationTests._sample_payload(self))
        response = self._post(body, path='/weather_station/weather_api/datasets/',
                              content_type='application/x-www-form-urlencoded')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_bulk_signing_vector(self):
        """Same vector as docs/upload-hmac-v1.md and the firmware self-test."""
        from datasets.api import signing

        digest = signing.body_sha256_hex(self.VECTOR_BODY)
        self.assertEqual(digest, '012f723a4f081f2da62da1e2d7d3fcf7bcd4bb5a1405257ab8ffb33fd166f2df')
        canonical = signing.canonical_string(
            method='POST',
            path='/weather_station/weather_api/datasets/bulk/',
            content_type='text/csv',
            device_id='test-device',
            key_id='key1',
            timestamp='1700000000',
            nonce='00112233445566778899aabbccddeeff',
            body_digest_hex=digest,
        )
        self.assertEqual(
            signing.sign_canonical(bytes.fromhex('00' * 32), canonical),
            '1fc948e3deaaee6ea8f66087dc3e9e96a09c3f07efcb09e1141e3b9d7218b2e8',
        )


    # Firmware 1.10+: optional supply columns (INA219)
    SUPPLY_VECTOR_BODY = (
        b'jd,temperature,pressure,humidity,illuminance,wind_speed,rain,sky_temp,box_temp,'
        b'is_raining,pm1_0,pm2_5,pm10,uv_index,supply_voltage,supply_current\n'
        b'2460000.0000000,20.00,1013.00,50.00,100.000,0,0.00,10.00,15.00,0,1,2,3,0,12.734,86.4\n'
        b'2460000.0000116,20.00,1013.00,50.00,100.000,0,0.00,10.00,15.00,0,1,2,3,0,,\n'
    )

    def test_bulk_supply_vector_digest(self):
        """Same body and digest as the firmware's tools/bulk_csv_selftest.cpp."""
        from datasets.api import signing

        self.assertEqual(
            signing.body_sha256_hex(self.SUPPLY_VECTOR_BODY),
            '467527e81c439593d48a2f172f7903c7f37c94bb54646b411949b0a2d1cd5d7f',
        )

    def test_bulk_supply_columns_stored_and_empty_cells_null(self):
        from datasets.hmac_client import encode_bulk_csv

        rows = [
            self._row(0, supply_voltage=12.734, supply_current=86.4),
            self._row(1, supply_voltage=None, supply_current=None),
        ]
        body = encode_bulk_csv(rows)
        self.assertTrue(body.startswith(b'jd,') and b',supply_voltage,supply_current\n' in body)
        response = self._post(body)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['created'], 2)
        first, second = Dataset.objects.order_by('jd')
        self.assertAlmostEqual(first.supply_voltage, 12.734)
        self.assertAlmostEqual(first.supply_current, 86.4)
        self.assertIsNone(second.supply_voltage)
        self.assertIsNone(second.supply_current)

    def test_bulk_without_supply_columns_stores_null(self):
        from datasets.hmac_client import encode_bulk_csv

        body = encode_bulk_csv([self._row(0)])
        self.assertNotIn(b'supply_voltage', body)
        self.assertEqual(self._post(body).status_code, status.HTTP_201_CREATED)
        self.assertIsNone(Dataset.objects.get().supply_voltage)

    def test_bulk_rejects_unknown_or_duplicate_columns(self):
        from datasets.hmac_client import encode_bulk_csv

        body = encode_bulk_csv([self._row(0)])
        header, rest = body.split(b'\n', 1)
        unknown = header + b',battery_soc\n' + rest.replace(b'\n', b',50\n', 1)
        self.assertEqual(self._post(unknown).status_code, status.HTTP_400_BAD_REQUEST)
        duplicate = header + b',uv_index\n' + rest.replace(b'\n', b',0\n', 1)
        self.assertEqual(self._post(duplicate).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Dataset.objects.count(), 0)

    def test_bulk_skips_row_with_implausible_supply(self):
        from datasets.hmac_client import encode_bulk_csv

        body = encode_bulk_csv([
            self._row(0, supply_voltage=12.5, supply_current=90.0),
            self._row(1, supply_voltage=40.0, supply_current=90.0),
        ])
        response = self._post(body)
        self.assertEqual((response.data['created'], response.data['rejected']), (1, 1))
        self.assertIn('supply_voltage', response.data['errors'][0]['errors'])

class CookieIsolationTests(TestCase):
    """Several Django projects share this host, so cookie names must be ours."""

    def test_cookie_names_are_not_django_defaults(self):
        from django.conf import settings

        self.assertNotEqual(settings.SESSION_COOKIE_NAME, 'sessionid')
        self.assertNotEqual(settings.CSRF_COOKIE_NAME, 'csrftoken')

    def test_cookie_hardening_flags(self):
        from django.conf import settings

        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, 'Lax')
        self.assertEqual(settings.CSRF_COOKIE_SAMESITE, 'Lax')
        # Stated in the central privacy policy: admin session ≤ 12 h, CSRF cookie per browser session.
        self.assertLessEqual(settings.SESSION_COOKIE_AGE, 12 * 60 * 60)
        self.assertIsNone(settings.CSRF_COOKIE_AGE)

    # django-axes' backend requires a `request`, which `Client.login()` cannot
    # pass to `authenticate()`. This test is about the cookie name, not about
    # lockout behaviour, so axes is switched off for it.
    @override_settings(AXES_ENABLED=False)
    def test_login_sets_project_specific_session_cookie(self):
        from django.conf import settings

        User.objects.create_user(username='cookie_user', password='pw-for-tests-1234')
        client = Client()
        self.assertTrue(client.login(username='cookie_user', password='pw-for-tests-1234'))
        self.assertIn(settings.SESSION_COOKIE_NAME, client.cookies)
        self.assertNotIn('sessionid', client.cookies)

    def test_deploy_check_flags_default_cookie_names(self):
        from weather_station.checks import weather_deploy_checks

        with override_settings(
            DJANGO_ENV='production',
            DEBUG=False,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache'}},
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
            SESSION_COOKIE_NAME='sessionid',
            CSRF_COOKIE_NAME='csrftoken',
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
            UPLOAD_CREDENTIAL_MASTER_KEY='dummy',
            UPLOAD_AUTH_MODE='dual',
        ):
            ids = {error.id for error in weather_deploy_checks(None)}
        self.assertIn('weather.E008', ids)
        self.assertIn('weather.E009', ids)

    def test_deploy_check_passes_with_unique_cookie_names(self):
        from weather_station.checks import weather_deploy_checks

        with override_settings(
            DJANGO_ENV='production',
            DEBUG=False,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache'}},
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
            UPLOAD_CREDENTIAL_MASTER_KEY='dummy',
            UPLOAD_AUTH_MODE='dual',
        ):
            ids = {error.id for error in weather_deploy_checks(None)}
        self.assertEqual(ids, set())


class PurgePersonalDataTests(TestCase):
    """`manage.py purge_personal_data` enforces the retention in the privacy policy."""

    @override_settings(AXES_ACCESS_LOG_RETENTION_DAYS=30, AXES_COOLOFF_TIME=1.0)
    def test_removes_old_logs_expired_attempts_and_sessions(self):
        from io import StringIO

        from axes.models import AccessAttempt, AccessLog
        from django.contrib.sessions.backends.db import SessionStore
        from django.contrib.sessions.models import Session
        from django.core.management import call_command

        now = timezone.now()

        old_log = AccessLog.objects.create(username='admin', ip_address='192.0.2.1', user_agent='ua')
        recent_log = AccessLog.objects.create(username='admin', ip_address='192.0.2.1', user_agent='ua')
        AccessLog.objects.filter(pk=old_log.pk).update(attempt_time=now - timedelta(days=31))

        attempt_fields = {'username': 'admin', 'ip_address': '192.0.2.2', 'user_agent': 'ua',
                          'get_data': '', 'post_data': '', 'failures_since_start': 5}
        expired = AccessAttempt.objects.create(**attempt_fields)
        active = AccessAttempt.objects.create(**{**attempt_fields, 'ip_address': '192.0.2.3'})
        AccessAttempt.objects.filter(pk=expired.pk).update(attempt_time=now - timedelta(hours=2))

        old_session = SessionStore()
        old_session.create()
        Session.objects.filter(session_key=old_session.session_key).update(
            expire_date=now - timedelta(days=1)
        )

        out = StringIO()
        call_command('purge_personal_data', stdout=out)

        self.assertFalse(AccessLog.objects.filter(pk=old_log.pk).exists())
        self.assertTrue(AccessLog.objects.filter(pk=recent_log.pk).exists())
        self.assertFalse(AccessAttempt.objects.filter(pk=expired.pk).exists())
        self.assertTrue(AccessAttempt.objects.filter(pk=active.pk).exists())  # lockout still active
        self.assertFalse(Session.objects.filter(session_key=old_session.session_key).exists())
        self.assertIn('1 access log(s)', out.getvalue())


class AdminOtpSwitchTests(TestCase):
    """ADMIN_OTP_REQUIRED switches TOTP for the Django admin login on/off."""

    def test_otp_required_by_default(self):
        from django.conf import settings
        from django.contrib import admin
        from django_otp.admin import OTPAdminSite

        if not settings.ADMIN_OTP_REQUIRED:
            self.skipTest('ADMIN_OTP_REQUIRED switched off in the local .env')
        self.assertIsInstance(admin.site, OTPAdminSite)
        response = Client().get(reverse('admin:login'))
        self.assertContains(response, 'otp_token')

    def test_otp_can_be_switched_off(self):
        # The admin site class is chosen at import time, so check it in a fresh process.
        import os
        import subprocess
        import sys

        from django.conf import settings

        code = (
            'from django.contrib import admin; import datasets.admin; '
            'from django_otp.admin import OTPAdminSite; '
            'print(isinstance(admin.site, OTPAdminSite))'
        )
        env = {**os.environ, 'ADMIN_OTP_REQUIRED': 'False'}
        result = subprocess.run(
            [sys.executable, 'manage.py', 'shell', '-c', code],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'False')

    def test_deploy_check_warns_when_otp_off(self):
        from weather_station.checks import weather_deploy_checks

        with override_settings(
            DJANGO_ENV='production',
            DEBUG=False,
            CACHES={'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache'}},
            SESSION_COOKIE_SECURE=True,
            CSRF_COOKIE_SECURE=True,
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
            UPLOAD_CREDENTIAL_MASTER_KEY='dummy',
            UPLOAD_AUTH_MODE='dual',
            ADMIN_OTP_REQUIRED=False,
        ):
            messages = weather_deploy_checks(None)
        self.assertEqual([m.id for m in messages], ['weather.W001'])
        self.assertFalse(messages[0].is_serious())


def _night_ir(night_index):
    """Synthetic IR difference: even nights clear, odd nights overcast."""
    return -2.3 if night_index % 2 == 0 else -1.7


class CloudDetectionAlgorithmTests(TestCase):
    LAT, LON = 52.409184, 12.973185

    def test_solar_elevation(self):
        noon = datetime(2026, 6, 21, 11, 8, tzinfo=dt_timezone.utc).timestamp()
        midnight = datetime(2026, 6, 21, 23, 8, tzinfo=dt_timezone.utc).timestamp()
        self.assertAlmostEqual(
            float(cloud_detection.solar_elevation(noon, self.LAT, self.LON)), 61.0, delta=0.5)
        self.assertLess(float(cloud_detection.solar_elevation(midnight, self.LAT, self.LON)), -10)

    def test_clearsky_ghi(self):
        ghi = cloud_detection.clearsky_ghi(np.array([-5.0, 0.0, 30.0, 60.0]))
        self.assertEqual(ghi[0], 0.0)
        self.assertEqual(ghi[1], 0.0)
        self.assertTrue(0 < ghi[2] < ghi[3] < 1000)

    def test_bin_rows_labels_bins_by_end(self):
        t = np.array([1.0, 300.0, 600.0, 601.0, 900.0])
        end, n, med = cloud_detection.bin_rows(t, {'x': np.array([1.0, 3.0, 5.0, 7.0, np.nan])})
        np.testing.assert_array_equal(end, [600.0, 1200.0])
        np.testing.assert_array_equal(n, [3, 2])
        np.testing.assert_array_equal(med['x'], [3.0, 7.0])

    def test_raw_to_features_drops_artefacts(self):
        noon = datetime(2026, 6, 21, 11, 0, tzinfo=dt_timezone.utc).timestamp()
        t = noon + np.array([10.0, 20.0, 30.0])
        rows = {
            'sky_temp': np.array([0.0, 20.0, 20.0]),
            'box_temp': np.array([0.0, 30.0, 30.0]),
            'temperature': np.array([20.0, 20.0, 20.0]),
            'illuminance': np.array([0.0, 53000.0, 40000.0]),
            'uv_index': np.array([1.0, 1.0, 1.0]),
        }
        _, _, _, feats = cloud_detection.raw_to_features(t, rows, self.LAT, self.LON)
        self.assertAlmostEqual(feats['ir'][0], -10.0)  # dead MLX row (0/0) ignored
        ghi = cloud_detection.clearsky_ghi(
            cloud_detection.solar_elevation(noon + 300, self.LAT, self.LON))
        self.assertAlmostEqual(feats['lux'][0], np.log10(40100.0 / (ghi + 10.0)), places=3)

    def _nights(self, n_nights, start=datetime(2026, 3, 1, 12, tzinfo=dt_timezone.utc)):
        """10-min night bins (20:00-04:00 UTC) of n_nights consecutive nights."""
        t, ir = [], []
        for k in range(n_nights):
            night_start = start + timedelta(days=k, hours=8)
            for b in range(48):
                t.append((night_start + timedelta(minutes=10 * (b + 1))).timestamp())
                ir.append(_night_ir(k) + 0.02 * np.sin(b))
        t = np.array(t)
        sun_el = np.full(t.size, -30.0)
        nan = np.full(t.size, np.nan)
        return t, sun_el, {'ir': np.array(ir), 'lux': nan, 'box': nan, 'uv': nan}

    def test_classifies_clear_and_cloudy_nights_after_calibration(self):
        t, sun_el, feats = self._nights(12)
        results = cloud_detection.classify_series(t, sun_el, feats)
        labels = [r.label for r in results]
        # first nights: not enough history
        self.assertEqual(labels[0], cloud_detection.LABEL_CALIBRATING)
        # night 10 (even) is clear, night 11 (odd) overcast
        self.assertEqual(labels[10 * 48 + 24], cloud_detection.LABEL_CLEAR)
        self.assertEqual(labels[11 * 48 + 24], cloud_detection.LABEL_CLOUDY)
        # nights 0-10 plus the first half of night 11 (>= 12 bins)
        self.assertEqual(results[11 * 48 + 24].n_periods, 12)

    def test_new_epoch_restarts_calibration(self):
        t, sun_el, feats = self._nights(12)
        epoch = t[10 * 48]  # hardware change at the start of night 10
        results = cloud_detection.classify_series(t, sun_el, feats, epoch_starts=[epoch])
        self.assertEqual(results[11 * 48 + 24].label, cloud_detection.LABEL_CALIBRATING)
        self.assertEqual(results[11 * 48 + 24].n_periods, 2)  # nights 10 and 11

    def test_window_with_one_kind_of_sky_is_unknown(self):
        t, sun_el, feats = self._nights(12)
        feats['ir'] = np.full(t.size, -2.3)
        results = cloud_detection.classify_series(t, sun_el, feats)
        self.assertEqual(results[-1].label, cloud_detection.LABEL_UNKNOWN)

    def test_twilight_makes_no_statement(self):
        t, _, feats = self._nights(1)
        results = cloud_detection.classify_series(t, np.full(t.size, 2.0), feats)
        self.assertTrue(all(r.label == cloud_detection.LABEL_UNKNOWN for r in results))


class CloudStatusTests(TestCase):
    START = datetime(2026, 3, 1, 12, tzinfo=dt_timezone.utc)
    N_DAYS = 10

    def setUp(self):
        cache.clear()

    def _create_rows(self):
        """Rows every 5 min; nights alternate clear/overcast, days bright/dim."""
        rows = []
        t = self.START
        end = self.START + timedelta(days=self.N_DAYS)
        lat, lon = settings.STATION_LATITUDE, settings.STATION_LONGITUDE
        while t < end:
            unix = t.timestamp()
            el = float(cloud_detection.solar_elevation(unix, lat, lon))
            night_index = int((unix - self.START.timestamp()) // 86400)
            cloudy = night_index % 2 == 1
            ghi = float(cloud_detection.clearsky_ghi(el))
            rows.append(Dataset(
                jd=float(cloud_detection.unix_to_jd(unix)),
                temperature=5.0,
                box_temp=5.0 + (0.002 if cloudy else 0.02) * ghi,
                sky_temp=5.0 + _night_ir(night_index),
                humidity=60.0,
                pressure=1010.0,
                illuminance=(0.2 if cloudy else 1.0) * 100.0 * ghi,
            ))
            t += timedelta(minutes=5)
        Dataset.objects.bulk_create(rows, batch_size=500)

    def test_update_creates_and_classifies_bins_once(self):
        self._create_rows()
        now = self.START + timedelta(days=self.N_DAYS)
        new, classified = cloud_status.update(now=now, backfill_days=self.N_DAYS + 1)
        self.assertGreater(new, 1000)
        self.assertEqual(new, classified)
        self.assertEqual(new, CloudBin.objects.count())

        # night 9 (odd) is overcast, night 8 (even) clear
        def label_at(when):
            return CloudBin.objects.get(time=when).label

        night8 = self.START + timedelta(days=8, hours=12)  # 00:00 UTC
        night9 = self.START + timedelta(days=9, hours=12)
        self.assertEqual(label_at(night8), cloud_detection.LABEL_CLEAR)
        self.assertEqual(label_at(night9), cloud_detection.LABEL_CLOUDY)

        # second run: nothing new
        self.assertEqual(cloud_status.update(now=now), (0, 0))

    def test_current_status_reports_calibration_progress(self):
        now = timezone.now()
        CloudBin.objects.create(
            time=now - timedelta(minutes=5), jd=Time(now).jd, sun_el=-20.0, period='night',
            label='calibrating', calibration_periods=3,
        )
        status_ = cloud_status.current_status(now=now)
        self.assertEqual(status_['label'], 'calibrating')
        self.assertEqual(status_['text'], 'Calibrating (3/7 nights)')

    def test_current_status_ignores_old_bins(self):
        now = timezone.now()
        CloudBin.objects.create(
            time=now - timedelta(hours=2), jd=Time(now).jd, sun_el=-20.0, period='night',
            label='clear', score=0.1,
        )
        self.assertIsNone(cloud_status.current_status(now=now))

    def _latest_dataset(self):
        Dataset.objects.create(
            jd=Time.now().jd, temperature=10.0, pressure=1010.0, humidity=50.0,
            illuminance=100.0, sky_temp=8.0, box_temp=12.0,
        )

    @patch('datasets.views.Observer')
    def test_dashboard_shows_detector_result(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')
        self._latest_dataset()
        now = timezone.now()
        CloudBin.objects.create(
            time=now - timedelta(minutes=5), jd=Time(now).jd, sun_el=-20.0, period='night',
            label='cloudy', score=0.9,
        )
        response = Client().get(reverse('dashboard'))
        self.assertContains(response, 'wi-cloudy')
        self.assertContains(response, 'Clouds')
        self.assertContains(response, 'Cloudy')

    @patch('datasets.views.Observer')
    def test_dashboard_falls_back_while_calibrating(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')
        self._latest_dataset()  # ambient - sky = 2 K -> "Overcast" by the fixed thresholds
        now = timezone.now()
        CloudBin.objects.create(
            time=now - timedelta(minutes=5), jd=Time(now).jd, sun_el=-20.0, period='night',
            label='calibrating', calibration_periods=2,
        )
        response = Client().get(reverse('dashboard'))
        self.assertContains(response, 'Overcast')
        self.assertContains(response, 'Calibrating (2/7 nights)')

    def test_last_dataset_includes_cloud_status(self):
        self._latest_dataset()
        response = APIClient().get(reverse('datasets-api:last_dataset'))
        self.assertIn('cloud_status', response.data)
        self.assertIsNone(response.data['cloud_status'])

        now = timezone.now()
        CloudBin.objects.create(
            time=now - timedelta(minutes=5), jd=Time(now).jd, sun_el=30.0, period='day',
            label='clear', score=0.1,
        )
        response = APIClient().get(reverse('datasets-api:last_dataset'))
        self.assertEqual(response.data['cloud_status']['label'], 'clear')
        self.assertEqual(response.data['cloud_status']['period'], 'day')



@override_settings(UPLOAD_AUTH_MODE='dual')
class SupplyMeasurementTests(TestCase):
    """Supply voltage/current (INA219, firmware 1.10+): upload, display, export."""

    def setUp(self):
        cache.clear()
        User.objects.create_user(username='data_upload_user', password='test-password')
        self.client = APIClient()

    def _payload(self, **overrides):
        return DatasetAPITests._sample_payload(self, **overrides)

    def _post(self, payload):
        return self.client.post(
            reverse('datasets-api:dataset-create'), payload, format='json',
            **DatasetAPITests._auth_header(self),
        )

    def test_single_upload_with_and_without_supply(self):
        self.assertEqual(
            self._post(self._payload(supply_voltage=12.61, supply_current=92.5)).status_code,
            status.HTTP_201_CREATED,
        )
        self.assertEqual(self._post(self._payload()).status_code, status.HTTP_201_CREATED)
        with_supply, without = Dataset.objects.order_by('pk')
        self.assertAlmostEqual(with_supply.supply_voltage, 12.61)
        self.assertAlmostEqual(with_supply.supply_current, 92.5)
        self.assertIsNone(without.supply_voltage)

    def test_single_upload_rejects_implausible_supply(self):
        self.assertEqual(
            self._post(self._payload(supply_voltage=31.0)).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self._post(self._payload(supply_current=5000.0)).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_csv_download_has_supply_columns(self):
        Dataset.objects.create(**self._payload(supply_voltage=12.5, supply_current=80.0))
        Dataset.objects.create(**self._payload(jd=Time.now().jd - 0.001))
        response = self.client.get(reverse('datasets-api:download-csv'), {'dl': 'csv'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        lines = b''.join(response.streaming_content).decode().splitlines()
        header = lines[0].split(',')
        self.assertIn('supply_voltage', header)
        values = [dict(zip(header, line.split(','))) for line in lines[1:]]
        self.assertEqual(sorted(v['supply_voltage'] for v in values), ['', '12.5'])

    @patch('datasets.views.Observer')
    def test_dashboard_shows_battery_and_power(self, mock_observer_cls):
        observer = mock_observer_cls.return_value
        observer.sun_rise_time.return_value = Time('2026-04-16 04:30:00')
        observer.sun_set_time.return_value = Time('2026-04-16 20:15:00')
        Dataset.objects.create(**self._payload(supply_voltage=12.6, supply_current=100.0))
        response = Client().get(reverse('dashboard'))
        self.assertContains(response, '12.60 V')
        self.assertContains(response, '1.26 W')

    def _plots(self, plot_range):
        return APIClient().get(reverse('datasets-api:additional-plots'), {
            'plot_range': plot_range,
            'time_resolution': '3600',
        })

    def test_supply_figures_only_with_supply_data(self):
        now = Time.now().jd
        for i in range(30):
            Dataset.objects.create(**self._payload(jd=now - i * 0.01))
        figures = self._plots('0.5').data['figures']
        self.assertIn('uv_index', figures)
        self.assertNotIn('supply_voltage', figures)

        for i in range(300):
            Dataset.objects.create(**self._payload(
                jd=now - 0.005 - i * 0.01, supply_voltage=12.5, supply_current=80.0,
            ))
        cache.clear()
        figures = self._plots('3').data['figures']
        for key in ('supply_voltage', 'supply_power', 'energy_daily'):
            self.assertIn(key, figures)
        # Energy per day only for ranges of two days or more
        cache.clear()
        self.assertNotIn('energy_daily', self._plots('1').data['figures'])


class EnergyTests(TestCase):
    """datasets/energy.py with synthetic series."""

    TZ = 'Europe/Berlin'
    LAT, LON = 52.409184, 12.973185

    def _local_day_jd(self, day, step_s):
        from zoneinfo import ZoneInfo

        start = datetime.combine(day, datetime.min.time(), ZoneInfo(self.TZ)).timestamp()
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(),
                               ZoneInfo(self.TZ)).timestamp()
        t = np.arange(start, end, step_s)
        return cloud_detection.unix_to_jd(t)

    def test_constant_one_watt_gives_24_wh(self):
        from . import energy

        jd = self._local_day_jd(date(2026, 1, 15), 60.0)
        days = energy.daily_energy_wh(jd, np.full(len(jd), 12.5), np.full(len(jd), 80.0), self.TZ)
        self.assertEqual(len(days), 1)
        day, wh, coverage, complete = days[0]
        self.assertEqual(day, date(2026, 1, 15))
        self.assertAlmostEqual(wh, 24.0, places=6)
        self.assertAlmostEqual(coverage, 1.0)
        self.assertTrue(complete)

    def test_gap_is_not_counted_and_marks_day_incomplete(self):
        from . import energy

        jd = self._local_day_jd(date(2026, 1, 15), 60.0)
        jd = np.concatenate([jd[:600], jd[900:]])  # 5 h without data
        volts, ma = np.full(len(jd), 12.5), np.full(len(jd), 80.0)
        (_, wh, coverage, complete), = energy.daily_energy_wh(jd, volts, ma, self.TZ)
        # 599 + 540 one-minute samples; the one before the gap stands for at most
        # 10 min (MIN_GAP_CAP_S) instead of 5 h
        self.assertAlmostEqual(wh, (599 + 10 + 540) / 60.0, places=6)
        self.assertLess(coverage, energy.MIN_DAY_COVERAGE)
        self.assertFalse(complete)

    def test_nan_samples_ignored(self):
        from . import energy

        jd = self._local_day_jd(date(2026, 7, 1), 60.0)
        volts = np.full(len(jd), 12.5)
        volts[::2] = np.nan
        days = energy.daily_energy_wh(jd, volts, np.full(len(jd), 80.0), self.TZ)
        self.assertAlmostEqual(days[0][1], 24.0, places=6)
        self.assertEqual(energy.daily_energy_wh([], [], [], self.TZ), [])

    def test_presunrise_voltage_uses_window_before_sunrise(self):
        from . import energy

        start = cloud_detection.jd_to_unix(Time('2026-01-15 12:00:00').jd)
        t = np.arange(start, start + 86400.0, 60.0)
        sunrise = energy._next_sunrise(t[0] + 6 * 3600.0, self.LAT, self.LON)
        # Winter sunrise in Potsdam around 07:10 UTC
        self.assertTrue(
            Time('2026-01-16 06:50:00').unix < sunrise < Time('2026-01-16 07:30:00').unix
        )
        volts = np.where((t >= sunrise - energy.PRESUNRISE_WINDOW_S) & (t < sunrise), 12.1, 13.6)
        result = energy.presunrise_voltage(cloud_detection.unix_to_jd(t), volts, self.LAT, self.LON)
        self.assertEqual(len(result), 1)
        sunrise_jd, value = result[0]
        self.assertAlmostEqual(cloud_detection.jd_to_unix(sunrise_jd), sunrise, delta=1.0)
        self.assertAlmostEqual(value, 12.1)

    def test_presunrise_requires_data_up_to_sunrise(self):
        from . import energy

        start = cloud_detection.jd_to_unix(Time('2026-01-15 18:00:00').jd)
        t = np.arange(start, start + 10 * 3600.0, 60.0)  # ends at 04:00 UTC, before sunrise
        result = energy.presunrise_voltage(
            cloud_detection.unix_to_jd(t), np.full(len(t), 12.4), self.LAT, self.LON,
        )
        self.assertEqual(result, [])


class MergeCronSupplyTests(TestCase):
    """merge_data_cron.py keeps supply values and leaves them null where absent."""

    def test_merge_preserves_supply_fields(self):
        import runpy
        import sys
        from pathlib import Path

        start = Time.now().jd - 0.9
        for i in range(60):
            supply = {'supply_voltage': 12.5, 'supply_current': 80.0} if i < 30 else {}
            Dataset.objects.create(**DatasetAPITests._sample_payload(
                self, jd=start + i * 60.0 / 86400.0, **supply,
            ))
        script = Path(settings.BASE_DIR) / 'merge_data_cron.py'
        with patch.object(sys, 'argv', [str(script), '1', '0.5', '600']):
            try:
                runpy.run_path(str(script), run_name='__main__')
            except SystemExit as exc:
                self.assertIn(exc.code, (None, 0))

        merged = list(Dataset.objects.filter(merged=True).order_by('jd'))
        self.assertEqual(Dataset.objects.filter(merged=False).count(), 0)
        self.assertGreaterEqual(len(merged), 6)
        with_supply = [d for d in merged if d.supply_voltage is not None]
        self.assertTrue(with_supply)
        self.assertTrue(all(abs(d.supply_voltage - 12.5) < 1e-9 for d in with_supply))
        self.assertTrue(all(abs(d.supply_current - 80.0) < 1e-9 for d in with_supply))
        self.assertIsNone(merged[-1].supply_voltage)
