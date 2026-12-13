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

from .const import STAT_PREFIX, TOU_MID, TOU_OFF, TOU_ON
from .parser.alectra import dedupe_hourly

_LOGGER = logging.getLogger(__name__)


def _stat_id(source: str, account: str, suffix: str) -> str:
    safe_acct = (account or "default").replace(":", "_")
    return f"{STAT_PREFIX}:{source}_{safe_acct}_{suffix}"


def parse_start(value: str) -> datetime | None:
    """Parse a stored ISO start time to an hour-aligned aware datetime."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    # Snap to hour boundary (recorder requires hour alignment)
    return dt.replace(minute=0, second=0, microsecond=0)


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


async def push_enbridge_statistics(
    hass: HomeAssistant,
    account: str,
    readings: Iterable[dict],
    display_name: str | None = None,
    since: datetime | None = None,
) -> None:
    """Push gas readings as long-term stats.

    readings: every GasReading dict on record for the account. As with
    Alectra, the running `sum` counts from the first reading on record and
    only points at or after `since` are pushed (None pushes everything).
    """
    by_hour: dict[datetime, float] = {}
    for r in readings:
        start_dt = parse_start(r.get("start"))
        if start_dt is None:
            continue
        by_hour[start_dt] = by_hour.get(start_dt, 0.0) + float(r.get("cubic_meters", 0.0))
    if not by_hour:
        return

    since_hour = since.replace(minute=0, second=0, microsecond=0) if since is not None else None
    points: list[StatisticData] = []
    total = 0.0
    for start_dt in sorted(by_hour):
        cubic = by_hour[start_dt]
        total += cubic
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
