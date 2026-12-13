"""Persistent storage for parsed GreenButton datasets."""
from __future__ import annotations

import logging
from dataclasses import asdict, is_dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import SOURCE_ALECTRA, SOURCE_ENBRIDGE, SOURCE_GENERIC, STORAGE_KEY, STORAGE_VERSION
from .parser.alectra import build_aggregates

_LOGGER = logging.getLogger(__name__)

_META_KEY = "_meta"


class GreenButtonStore:
    """Wrap HA Store to hold a {source: {account_id: data_dict}} map."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict[str, dict[str, dict[str, Any]]] = {
            SOURCE_ALECTRA: {},
            SOURCE_ENBRIDGE: {},
            SOURCE_GENERIC: {},
        }
        # Version of the statistics layout last pushed from this store. Kept
        # outside `data` because platforms iterate `data` as {source: accounts}.
        self.stats_version: int = 0

    async def async_load(self) -> None:
        loaded = await self._store.async_load()
        if isinstance(loaded, dict):
            for src in (SOURCE_ALECTRA, SOURCE_ENBRIDGE, SOURCE_GENERIC):
                if isinstance(loaded.get(src), dict):
                    self.data[src] = loaded[src]
            meta = loaded.get(_META_KEY)
            if isinstance(meta, dict):
                self.stats_version = int(meta.get("stats_version") or 0)

    async def async_save(self) -> None:
        await self._store.async_save({**self.data, _META_KEY: {"stats_version": self.stats_version}})

    def put(self, source: str, account_id: str, dataset: Any) -> None:
        """Insert/replace a dataset; merge if existing entries can be augmented."""
        if is_dataclass(dataset):
            payload = asdict(dataset)
        elif isinstance(dataset, dict):
            payload = dataset
        else:
            raise TypeError(f"Unsupported dataset type: {type(dataset)}")

        bucket = self.data.setdefault(source, {})
        key = account_id or "default"
        existing = bucket.get(key)
        if existing or source == SOURCE_ENBRIDGE:
            # Enbridge can repeat a period even within the first export.
            bucket[key] = _merge(existing or {}, payload, source)
        else:
            bucket[key] = payload

    async def async_clear(self, source: str | None = None) -> None:
        if source is None:
            for k in self.data:
                self.data[k] = {}
        else:
            self.data[source] = {}
        await self.async_save()


def _merge(old: dict, new: dict, source: str) -> dict:
    """Merge new dataset into old. New billing/readings replace by key; metadata wins from new."""
    merged = dict(old or new)
    # Scalar metadata: prefer new if non-empty
    for k in ("account_id", "customer_name", "address", "uom", "unit"):
        v = new.get(k)
        if v:
            merged[k] = v

    if source == "alectra":
        merged["billing_periods"] = _merge_list(old.get("billing_periods"), new.get("billing_periods"), key="start")
        merged["hourly_readings"] = _merge_pairs(old.get("hourly_readings"), new.get("hourly_readings"))
        # Aggregates are derived data. Merging them by key would let a short
        # upload window (e.g. 14 days crossing a month boundary) replace a
        # complete month or day with a partial one, so rebuild them from the
        # merged hourly readings instead. Months/days with no hourly data on
        # record keep whatever value they had.
        monthly, daily, heatmap = build_aggregates(merged["hourly_readings"])
        merged["monthly_tou"] = _merge_list(
            _merge_list(old.get("monthly_tou"), new.get("monthly_tou"), key="label"),
            [asdict(m) for m in monthly],
            key="label",
        )
        merged["daily_summaries"] = _merge_list(
            _merge_list(old.get("daily_summaries"), new.get("daily_summaries"), key="date_key"),
            [asdict(d) for d in daily],
            key="date_key",
        )
        merged["heatmap"] = (
            asdict(heatmap) if merged["hourly_readings"] else (new.get("heatmap") or old.get("heatmap"))
        )
    elif source == "enbridge":
        merged["readings"] = _merge_list(old.get("readings"), new.get("readings"), key="start")
        merged["billing_periods"] = _merge_gas_bills(old.get("billing_periods"), new.get("billing_periods"))
    else:
        merged["readings"] = _merge_list(old.get("readings"), new.get("readings"), key="start")
        merged["summaries"] = _merge_list(old.get("summaries"), new.get("summaries"), key="start")

    return merged


def _merge_gas_bills(old, new) -> list[dict]:
    """Keep a corrected total when a projected or incomplete export is replayed."""
    periods = {}
    for bill in [*(old or []), *(new or [])]:
        start = bill.get("start")
        if not start:
            continue
        previous = periods.get(start)
        if previous and previous.get("consumption_cubic_meters") is not None:
            if bill.get("consumption_cubic_meters") is None:
                _LOGGER.warning("Keeping previous Enbridge bill at %s. Missing valid total", start)
                continue
            if previous.get("quality_of_reading") == 19 and bill.get("quality_of_reading") == 12:
                continue
        periods[start] = bill
    return [periods[key] for key in sorted(periods)]


def _merge_list(old, new, key: str) -> list:
    out = {}
    for item in (old or []):
        if isinstance(item, dict) and key in item:
            out[item[key]] = item
    for item in (new or []):
        if isinstance(item, dict) and key in item:
            out[item[key]] = item
    return sorted(out.values(), key=lambda x: x.get(key, ""))


def _merge_pairs(old, new) -> list:
    """Hourly readings stored as [ts, kwh, tou] tuples — dedupe by ts."""
    out = {}
    for triple in (old or []):
        if isinstance(triple, (list, tuple)) and len(triple) >= 3:
            out[triple[0]] = list(triple)
    for triple in (new or []):
        if isinstance(triple, (list, tuple)) and len(triple) >= 3:
            out[triple[0]] = list(triple)
    return [out[k] for k in sorted(out.keys())]
