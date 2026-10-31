import math
import time

from django.conf import settings
from rest_framework import serializers
from datasets.models import Dataset
import numpy as np

# Stored as anemometer revolutions per sample (see README); dashboard plots × 0.14 → m/s.
WIND_SPEED_MAX_REVOLUTIONS = 500.0
JD_UNIX_EPOCH = 2440587.5


def unix_to_jd(unix_ts: float) -> float:
    return JD_UNIX_EPOCH + float(unix_ts) / 86400.0


class DatasetSerializer(serializers.ModelSerializer):
    def _clamp_and_validate(self, value, min_value, max_value, field_name):
        if value is None:
            return value
        try:
            numeric = float(value)
        except Exception:
            raise serializers.ValidationError({field_name: f"{field_name} must be a number"})
        if not math.isfinite(numeric):
            raise serializers.ValidationError({field_name: f"{field_name} must be a finite number"})
        if numeric < min_value or numeric > max_value:
            raise serializers.ValidationError({field_name: f"{field_name} must be between {min_value} and {max_value}"})
        return numeric

    def validate_jd(self, value):
        if value is None:
            raise serializers.ValidationError({'jd': 'jd is required'})
        try:
            jd = float(value)
        except Exception:
            raise serializers.ValidationError({'jd': 'jd must be a number'})
        if not math.isfinite(jd):
            raise serializers.ValidationError({'jd': 'jd must be a finite number'})

        now_jd = unix_to_jd(time.time())
        max_age_days = float(getattr(settings, 'UPLOAD_JD_MAX_AGE_DAYS', 1.0))
        max_future_days = float(getattr(settings, 'UPLOAD_JD_MAX_FUTURE_DAYS', 5.0 / (24.0 * 60.0)))
        if jd < now_jd - max_age_days:
            raise serializers.ValidationError({'jd': 'jd is too old'})
        if jd > now_jd + max_future_days:
            raise serializers.ValidationError({'jd': 'jd is too far in the future'})
        return jd

    def validate_temperature(self, value):
        return self._clamp_and_validate(value, -50.0, 60.0, 'temperature')

    def validate_sky_temp(self, value):
        return self._clamp_and_validate(value, -100.0, 60.0, 'sky_temp')

    def validate_box_temp(self, value):
        return self._clamp_and_validate(value, -40.0, 80.0, 'box_temp')

    def validate_pressure(self, value):
        return self._clamp_and_validate(value, 800.0, 1200.0, 'pressure')

    def validate_humidity(self, value):
        return self._clamp_and_validate(value, 0.0, 100.0, 'humidity')

    def validate_illuminance(self, value):
        return self._clamp_and_validate(value, 0.0, 200000.0, 'illuminance')

    def validate_wind_speed(self, value):
        return self._clamp_and_validate(
            value, 0.0, WIND_SPEED_MAX_REVOLUTIONS, 'wind_speed',
        )

    def validate_rain(self, value):
        # Collector depth in mm (1.25 mm per tip from receive.py), not mm/m².
        return self._clamp_and_validate(value, 0.0, 1e6, 'rain')

    def validate_pm1_0(self, value):
        numeric = self._clamp_and_validate(value, 0.0, 1000.0, 'pm1_0')
        return int(round(numeric))

    def validate_pm2_5(self, value):
        numeric = self._clamp_and_validate(value, 0.0, 1000.0, 'pm2_5')
        return int(round(numeric))

    def validate_pm10(self, value):
        numeric = self._clamp_and_validate(value, 0.0, 1000.0, 'pm10')
        return int(round(numeric))

    def validate_uv_index(self, value):
        numeric = self._clamp_and_validate(value, 0.0, 20.0, 'uv_index')
        return int(round(numeric))

    def validate_supply_voltage(self, value):
        # Charge controller load output of a 12 V system; null without INA219
        return self._clamp_and_validate(value, 0.0, 30.0, 'supply_voltage')

    def validate_supply_current(self, value):
        # mA; INA219 range with a 0.1 ohm shunt, may be slightly negative near 0
        return self._clamp_and_validate(value, -3200.0, 3200.0, 'supply_current')

    def validate_is_raining(self, value):
        # Allow truthy strings/numbers, coerce to 0/1
        try:
            ivalue = int(round(float(value)))
        except Exception:
            raise serializers.ValidationError({"is_raining": "is_raining must be 0 or 1"})
        if ivalue not in (0, 1):
            raise serializers.ValidationError({"is_raining": "is_raining must be 0 or 1"})
        return ivalue

    def validate_note(self, value):
        if value is None:
            return value
        note = str(value)
        if len(note) > 2000:
            raise serializers.ValidationError({
                'note': 'note must be at most 2000 characters',
            })
        return note

    class Meta:
        model = Dataset
        fields = [
            'pk',
            'jd',
            'temperature',
            'pressure',
            'humidity',
            'illuminance',
            'wind_speed',
            'sky_temp',
            'box_temp',
            'rain',
            'is_raining',
            'pm1_0',
            'pm2_5',
            'pm10',
            'uv_index',
            'supply_voltage',
            'supply_current',
            'note',
            'merged',
            'added_on',
            'last_modified',
            ]
        read_only_fields = ('pk', 'added_on', 'last_modified', 'merged')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Convert NaN values to None (which becomes null in JSON)
        for key, value in data.items():
            if isinstance(value, float) and (np.isnan(value) or np.isinf(value)):
                data[key] = None
        return data


# Columns of the bulk upload CSV (datasets/bulk/), in the order the firmware sends them
BULK_COLUMNS = (
    'jd', 'temperature', 'pressure', 'humidity', 'illuminance', 'wind_speed', 'rain',
    'sky_temp', 'box_temp', 'is_raining', 'pm1_0', 'pm2_5', 'pm10', 'uv_index',
)

# Columns a bulk upload may add (firmware 1.10+); empty cells are stored as null
BULK_OPTIONAL_COLUMNS = ('supply_voltage', 'supply_current')


class BulkDatasetRowSerializer(DatasetSerializer):
    """One row of a bulk upload: same ranges as single uploads, all BULK_COLUMNS required."""

    class Meta(DatasetSerializer.Meta):
        fields = list(BULK_COLUMNS) + list(BULK_OPTIONAL_COLUMNS)
        read_only_fields = ()
        extra_kwargs = {
            **{name: {'required': True} for name in BULK_COLUMNS},
            **{name: {'required': False, 'allow_null': True} for name in BULK_OPTIONAL_COLUMNS},
        }
