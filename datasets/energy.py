"""
Energy figures from the station's supply measurement (INA219, firmware 1.10+).

supply_voltage is measured at the charge controller's load output, which is the
battery voltage minus a few tens of mV; supply_current is what the whole station
draws from it (mA). No Django imports: the functions take plain arrays.

- daily_energy_wh: consumption per local calendar day from P = U * I.
- presunrise_voltage: battery voltage in the last minutes before sunrise. The
  station loads the 33 Ah battery so little that it is nearly at rest at night,
  so this voltage tracks the state of charge (lead-acid at 25 degC, rested:
  12.7 V full, 12.2 V half, 11.8 V empty).
"""
import datetime
from zoneinfo import ZoneInfo

import numpy as np

from .cloud_detection import jd_to_unix, solar_elevation, unix_to_jd

# Samples further apart than this count as a gap, not as consumption
MIN_GAP_CAP_S = 600.0
# Days with less coverage are reported but marked incomplete
MIN_DAY_COVERAGE = 0.8
PRESUNRISE_WINDOW_S = 1800.0
# Step of the sunrise search; the voltage window does not need more precision
SUNRISE_SEARCH_STEP_S = 60.0


def _finite_sorted(jd, *series):
    jd = np.asarray(jd, float)
    columns = [np.asarray(s, float) for s in series]
    ok = np.isfinite(jd)
    for column in columns:
        ok &= np.isfinite(column)
    order = np.argsort(jd[ok])
    return [jd[ok][order]] + [column[ok][order] for column in columns]


def _sample_durations(t):
    """Seconds each sample stands for: time to the next sample, capped at gaps."""
    if len(t) == 0:
        return np.array([])
    if len(t) == 1:
        return np.array([0.0])
    steps = np.diff(t)
    typical = float(np.median(steps))
    cap = max(2.0 * typical, MIN_GAP_CAP_S)
    return np.minimum(np.append(steps, typical), cap)


def daily_energy_wh(jd, voltage_v, current_ma, tz_name):
    """
    Energy drawn per local calendar day.

    Returns a list of (date, wh, coverage, complete) for every day that has
    samples. coverage is the fraction of the day covered by data; wh is the
    energy of the covered part (not extrapolated).
    """
    jd, voltage_v, current_ma = _finite_sorted(jd, voltage_v, current_ma)
    if len(jd) == 0:
        return []
    t = jd_to_unix(jd)
    duration = _sample_durations(t)
    energy = voltage_v * current_ma / 1000.0 * duration / 3600.0

    tz = ZoneInfo(tz_name)
    first = datetime.datetime.fromtimestamp(t[0], tz).date()
    last = datetime.datetime.fromtimestamp(t[-1], tz).date()
    days = [first + datetime.timedelta(days=i) for i in range((last - first).days + 2)]
    # Local midnights in unix seconds (handles DST: 23 h and 25 h days)
    edges = np.array([
        datetime.datetime.combine(day, datetime.time(), tz).timestamp() for day in days
    ])
    index = np.searchsorted(edges, t, side='right') - 1

    result = []
    for i, day in enumerate(days[:-1]):
        in_day = index == i
        if not np.any(in_day):
            continue
        coverage = float(np.sum(duration[in_day])) / (edges[i + 1] - edges[i])
        coverage = min(coverage, 1.0)
        result.append((day, float(np.sum(energy[in_day])), coverage,
                       coverage >= MIN_DAY_COVERAGE))
    return result


def _next_sunrise(t_start, lat_deg, lon_deg, horizon_s=86400.0):
    """First time >= t_start with the sun at or above the horizon, or None."""
    grid = t_start + np.arange(0.0, horizon_s, SUNRISE_SEARCH_STEP_S)
    up = np.nonzero(solar_elevation(grid, lat_deg, lon_deg) >= 0.0)[0]
    return float(grid[up[0]]) if len(up) else None


def presunrise_voltage(jd, voltage_v, lat_deg, lon_deg, window_s=PRESUNRISE_WINDOW_S):
    """
    Median supply voltage in the window before each sunrise covered by the data.

    Returns a list of (sunrise_jd, volts). A sunrise counts only if the data
    reaches it and has samples in the window before it.
    """
    jd, voltage_v = _finite_sorted(jd, voltage_v)
    if len(jd) == 0:
        return []
    t = jd_to_unix(jd)
    night = solar_elevation(t, lat_deg, lon_deg) < 0.0

    result = []
    search_from = t[0]
    while True:
        later_night = np.nonzero(night & (t >= search_from))[0]
        if not len(later_night):
            break
        sunrise = _next_sunrise(t[later_night[0]], lat_deg, lon_deg)
        if sunrise is None or sunrise > t[-1]:
            break
        in_window = (t >= sunrise - window_s) & (t < sunrise)
        if np.any(in_window):
            result.append((float(unix_to_jd(sunrise)), float(np.median(voltage_v[in_window]))))
        # Continue after the next sunset at the earliest
        search_from = sunrise + 3600.0
    return result
