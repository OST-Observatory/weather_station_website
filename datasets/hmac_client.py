"""Shared WEATHER-HMAC-V1 client helper for scripts and tests."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Mapping, MutableMapping, Optional, Tuple
from urllib.parse import urlencode


PROTOCOL = 'WEATHER-HMAC-V1'
DEFAULT_PATH = '/weather_station/weather_api/datasets/'
CONTENT_TYPE = 'application/x-www-form-urlencoded'
BULK_PATH = '/weather_station/weather_api/datasets/bulk/'
BULK_CONTENT_TYPE = 'text/csv'


def body_sha256_hex(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_canonical(
    *,
    device_id: str,
    key_id: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    path: str = DEFAULT_PATH,
    method: str = 'POST',
    content_type: str = CONTENT_TYPE,
) -> str:
    return '\n'.join([
        PROTOCOL,
        method,
        path,
        content_type,
        device_id,
        key_id,
        timestamp,
        nonce,
        body_sha256_hex(body),
    ])


def sign_body(
    secret: bytes,
    *,
    device_id: str,
    key_id: str,
    body: bytes,
    timestamp: Optional[str] = None,
    nonce: Optional[str] = None,
    path: str = DEFAULT_PATH,
    content_type: str = CONTENT_TYPE,
) -> Tuple[bytes, MutableMapping[str, str]]:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    nonce_hex = nonce if nonce is not None else secrets.token_hex(16)
    canonical = build_canonical(
        device_id=device_id,
        key_id=key_id,
        timestamp=ts,
        nonce=nonce_hex,
        body=body,
        path=path,
        content_type=content_type,
    )
    signature = hmac.new(secret, canonical.encode('utf-8'), hashlib.sha256).hexdigest()
    headers = {
        'Content-Type': content_type,
        'X-Weather-Device': device_id,
        'X-Weather-Key-Id': key_id,
        'X-Weather-Timestamp': ts,
        'X-Weather-Nonce': nonce_hex,
        'X-Weather-Signature': signature,
    }
    return body, headers


def encode_form(data: Mapping) -> bytes:
    # doseq=False; preserve caller key order (Py3.7+ dict order).
    return urlencode(list(data.items()), doseq=False).encode('utf-8')


def parse_secret_hex(secret_hex: str) -> bytes:
    cleaned = (secret_hex or '').strip().replace('\r', '').replace('\n', '')
    if len(cleaned) != 64:
        raise ValueError('HMAC secret must be 64 hex characters (32 bytes)')
    return bytes.fromhex(cleaned)


def encode_bulk_csv(rows) -> bytes:
    """
    Bulk upload body: header line + one line per sample dict (keys: BULK columns).

    The optional supply columns are added when any row has them; None is
    written as an empty cell.
    """
    columns = ('jd', 'temperature', 'pressure', 'humidity', 'illuminance', 'wind_speed', 'rain',
               'sky_temp', 'box_temp', 'is_raining', 'pm1_0', 'pm2_5', 'pm10', 'uv_index')
    optional = ('supply_voltage', 'supply_current')
    columns += tuple(c for c in optional if any(c in row for row in rows))

    def cell(value):
        return '' if value is None else str(value)

    lines = [','.join(columns)]
    lines += [','.join(cell(row.get(c)) for c in columns) for row in rows]
    return ('\n'.join(lines) + '\n').encode('utf-8')
