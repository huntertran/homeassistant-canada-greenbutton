"""Push parsed datasets to HA long-term statistics for Energy dashboard."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Iterable

from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.core import HomeAssistant
from homeassistant.const import UnitOfEnergy, UnitOfVolume

from .const import STAT_PREFIX, TOU_MID, TOU_OFF, TOU_ON, UOM_VOLUME_M3
from .parser.alectra import dedupe_hourly

_LOGGER = logging.getLogger(__name__)


def _stat_id(source: str, account: str, suffix: str) -> str:
    safe_acct = (account or "default").replace(":", "_")
    return f"{STAT_PREFIX}:{source}_{safe_acct}_{suffix}"


def _parse_time(value: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_start(value: str) -> datetime | None:
    """Align a stored timestamp to a recorder hour."""
    dt = _parse_time(value)
    return dt.replace(minute=0, second=0, microsecond=0) if dt else None


async def push_alectra_statistics(
    hass: HomeAssistant,
    account: str,
    hourly_readings: Iterable[list],
    display_name: str | None = None,
    since_ts: int | None = None,
) -> None:
    """Push hourly kWh as long-term stats.

    hourly_readings: every (epoch_ts, kwh, tou) on record for the account, not
    just the latest file. The cumulative `sum` must count from the first hour
    on record, or each upload would restart it at 0 and the Energy dashboard
    would show a large negative step where the upload window begins.

    since_ts: only push hours at or after this time (the start of the file just
    imported). Earlier hours are unchanged, so re-pushing them is wasted work.
    None pushes everything.

    Emits one total + three TOU statistic series.
    """
    readings = dedupe_hourly(hourly_readings)
    if not readings:
        return

    stream_names = ("energy", "on_peak", "mid_peak", "off_peak")
    tou_stream = {TOU_ON: "on_peak", TOU_MID: "mid_peak", TOU_OFF: "off_peak"}

    # Bucket readings by hour
    hours: dict[int, dict[str, float]] = {}
    for ts, kwh, tou in readings:
        bucket = hours.setdefault(ts - (ts % 3600), {k: 0.0 for k in stream_names})
        bucket["energy"] += kwh
        if tou in tou_stream:
            bucket[tou_stream[tou]] += kwh

    since_hour = since_ts - (since_ts % 3600) if since_ts is not None else None
    streams: dict[str, list[StatisticData]] = {k: [] for k in stream_names}
    sums = {k: 0.0 for k in stream_names}
    for hour_ts in sorted(hours):
        bucket = hours[hour_ts]
        for stream in stream_names:
            sums[stream] += bucket[stream]
        if since_hour is not None and hour_ts < since_hour:
            continue
        dt = datetime.fromtimestamp(hour_ts, tz=timezone.utc)
        for stream in stream_names:
            streams[stream].append(StatisticData(start=dt, state=bucket[stream], sum=sums[stream]))

    base_name = display_name or f"Alectra {account}"
    metas = {
        "energy": (f"{base_name} energy", _stat_id("alectra", account, "energy")),
        "on_peak": (f"{base_name} on-peak", _stat_id("alectra", account, "on_peak")),
        "mid_peak": (f"{base_name} mid-peak", _stat_id("alectra", account, "mid_peak")),
        "off_peak": (f"{base_name} off-peak", _stat_id("alectra", account, "off_peak")),
    }

    for stream, points in streams.items():
        if not points:
            continue
        name, sid = metas[stream]
        meta = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=STAT_PREFIX,
            statistic_id=sid,
            unit_class="energy",
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        async_add_external_statistics(hass, meta, points)


def _gas_volumes(
    readings: Iterable[dict], billing_periods: Iterable[dict],
) -> dict[datetime, float | None]:
    """Prefer actual intervals. Fill only whole periods missing from the meter series."""
    meters: dict[datetime, tuple[datetime | None, float]] = {}
    for reading in readings:
        start = _parse_time(reading.get("start"))
        end = _parse_time(reading.get("end"))
        if start is not None:
            meters[start] = (end, float(reading["cubic_meters"]))
    volumes: dict[datetime, float | None] = {}
    last_end = None
    for start, (end, value) in sorted(meters.items()):
        # A late full interval may subsume shorter readings already in the
        # store. Keep their original records, but do not add their volume twice.
        if last_end is not None and start < last_end:
            _LOGGER.warning("Overlapping Enbridge meter interval at %s. Excluding it from totals", start)
            volumes[start] = None
            continue
        volumes[start] = value
        last_end = end

    bills: dict[datetime, tuple[datetime, float, int | None]] = {}
    for bill in billing_periods:
        start = _parse_time(bill.get("start"))
        end = _parse_time(bill.get("coverage_end"))
        volume = bill.get("consumption_cubic_meters")
        # Legacy bills only have unadjusted usage, not the billed volume.
        if (
            start is not None and end is not None and start < end
            and bill.get("consumption_uom") == UOM_VOLUME_M3 and volume is not None
        ):
            bills[start] = (end, volume, bill.get("quality_of_reading"))

    for start, (end, volume, quality) in sorted(bills.items()):
        overlaps = sorted(
            (s, e, value) for s, (e, value) in meters.items()
            if s < end and (e is None or e > start)
        )
        if overlaps:
            cursor = start
            total = 0.0
            for s, e, value in overlaps:
                if s != cursor or e is None or e > end:
                    break
                cursor = e
                total += value
            if cursor != end:
                _LOGGER.warning("Partial Enbridge meter coverage at %s. Suppressing bill total", start)
            elif abs(total - volume) > 0.001:
                _LOGGER.warning("Enbridge meter and bill disagree at %s. Using meter readings", start)
        elif any(s != start and s < end and e > start for s, (e, _, _) in bills.items()):
            _LOGGER.warning("Conflicting Enbridge bill periods at %s. Suppressing bill total", start)
        else:
            _LOGGER.debug("Using Enbridge bill volume at %s (quality %s)", start, quality)
            volumes[start] = volume
            continue
        # A previous import may have published this fallback before a later
        # overlapping interval arrived. Replace it with a flat cumulative sum
        # if there is no meter point at this timestamp. Never invent a reading.
        volumes.setdefault(start, None)
    return volumes


async def push_enbridge_statistics(
    hass: HomeAssistant,
    account: str,
    readings: Iterable[dict],
    display_name: str | None = None,
    since: datetime | None = None,
    *,
    billing_periods: Iterable[dict] = (),
) -> None:
    """Push gas readings as long-term stats.

    Supply all readings and billing periods stored for the account. Calculate
    coverage and cumulative sums over the full history before filtering by since.
    """
    by_hour: dict[datetime, float | None] = {}
    for start, value in _gas_volumes(readings, billing_periods).items():
        hour = start.replace(minute=0, second=0, microsecond=0)
        if value is None:
            by_hour.setdefault(hour, None)
        else:
            by_hour[hour] = (by_hour.get(hour) or 0.0) + value
    if not by_hour:
        return

    since_hour = since.replace(minute=0, second=0, microsecond=0) if since is not None else None
    points: list[StatisticData] = []
    total = 0.0
    for start_dt in sorted(by_hour):
        cubic = by_hour[start_dt]
        total += cubic or 0.0
        if since_hour is not None and start_dt < since_hour:
            continue
        points.append(StatisticData(start=start_dt, state=cubic, sum=total))
    if not points:
        return

    name = display_name or f"Enbridge {account}"
    sid = _stat_id("enbridge", account, "gas")
    meta = StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=f"{name} gas",
        source=STAT_PREFIX,
        statistic_id=sid,
        unit_class="volume",
        unit_of_measurement=UnitOfVolume.CUBIC_METERS,
    )
    async_add_external_statistics(hass, meta, points)


async def clear_statistics(hass: HomeAssistant, source: str | None = None) -> None:
    """No-op placeholder. Use HA's recorder UI/dev tools to drop stats by id."""
    _LOGGER.info(
        "clear_statistics called (source=%s). Stats deletion not yet implemented; "
        "use Developer Tools → Statistics in HA UI.",
        source,
    )
