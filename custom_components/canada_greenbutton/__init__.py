"""Canada GreenButton integration."""
from __future__ import annotations

import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_PUSH_STATS,
    CONF_WATCH_DIR,
    DOMAIN,
    IMPORT_DIR,
    PLATFORMS,
    SERVICE_CLEAR_DATA,
    SERVICE_IMPORT_XML,
    SOURCE_ALECTRA,
    SOURCE_AUTO,
    SOURCE_ENBRIDGE,
    SOURCE_GENERIC,
    STATS_VERSION,
    WATCH_INTERVAL_S,
)
from .coordinator import GreenButtonCoordinator
from .http_view import GreenButtonUploadView
from .parser import parse_xml
from .statistics import parse_start, push_alectra_statistics, push_enbridge_statistics
from .store import GreenButtonStore

_LOGGER = logging.getLogger(__name__)

IMPORT_SCHEMA = vol.Schema({
    vol.Required("path"): cv.string,
    vol.Optional("source", default=SOURCE_AUTO): vol.In(
        [SOURCE_AUTO, SOURCE_ALECTRA, SOURCE_ENBRIDGE, SOURCE_GENERIC]
    ),
})

CLEAR_SCHEMA = vol.Schema({
    vol.Optional("source"): vol.In([SOURCE_ALECTRA, SOURCE_ENBRIDGE, SOURCE_GENERIC]),
})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    store = GreenButtonStore(hass)
    await store.async_load()

    coordinator = GreenButtonCoordinator(hass, store)
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {
        "store": store,
        "coordinator": coordinator,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Resolve effective watch dir: explicit option > default under HA config
    watch_dir_opt = (entry.options.get(CONF_WATCH_DIR) or "").strip()
    watch_dir = Path(watch_dir_opt) if watch_dir_opt else Path(hass.config.path(IMPORT_DIR))
    await hass.async_add_executor_job(lambda: watch_dir.mkdir(parents=True, exist_ok=True))

    # Register HTTP upload endpoint for external fetchers (GitHub Actions etc.)
    hass.http.register_view(GreenButtonUploadView(hass, watch_dir))

    async def _import_one(path: str, source: str) -> dict[str, Any]:
        if not os.path.isfile(path):
            raise HomeAssistantError(f"File not found: {path}")
        resolved, dataset = await hass.async_add_executor_job(parse_xml, path, source)
        account = getattr(dataset, "account_id", "") or "default"
        store.put(resolved, account, dataset)
        # Save and refresh sensors before pushing statistics, so a statistics
        # failure (e.g. a recorder API change) cannot discard the imported data.
        await coordinator.async_notify_change()
        if entry.options.get(CONF_PUSH_STATS, True):
            try:
                await _push_stats(resolved, account, dataset)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Imported %s but pushing statistics failed; the next import or a "
                    "restart after a fix will push them again", path,
                )
        return {"source": resolved, "account": account}

    async def _push_stats(source: str, account: str, dataset=None) -> None:
        """Push statistics from the merged store, starting where `dataset` starts.

        Running sums are computed over everything on record for the account, so
        they stay continuous across uploads. With no dataset, push all of it.
        """
        stored = store.data.get(source, {}).get(account) or {}
        display_name = stored.get("customer_name") or None
        if source == SOURCE_ALECTRA:
            since_ts = None
            if dataset is not None:
                if not dataset.hourly_readings:
                    return
                since_ts = min(r[0] for r in dataset.hourly_readings)
            await push_alectra_statistics(
                hass, account, stored.get("hourly_readings") or [],
                display_name=display_name, since_ts=since_ts,
            )
        elif source == SOURCE_ENBRIDGE:
            since = None
            if dataset is not None:
                starts = [s for s in (parse_start(r.start) for r in dataset.readings) if s]
                if not starts:
                    return
                since = min(starts)
            await push_enbridge_statistics(
                hass, account, stored.get("readings") or [],
                display_name=display_name, since=since,
            )

    async def _rebuild_all_stats() -> None:
        """One-time full re-push after a statistics layout change.

        Overwrites every hour on record, which repairs sums written by older
        versions that restarted at 0 on each upload.
        """
        for source in (SOURCE_ALECTRA, SOURCE_ENBRIDGE):
            for account in list(store.data.get(source, {})):
                await _push_stats(source, account)
        store.stats_version = STATS_VERSION
        await store.async_save()
        _LOGGER.info("Rebuilt GreenButton statistics (version %s)", STATS_VERSION)

    if entry.options.get(CONF_PUSH_STATS, True) and store.stats_version < STATS_VERSION:
        entry.async_create_background_task(
            hass, _rebuild_all_stats(), "canada_greenbutton_rebuild_statistics"
        )

    async def handle_import(call: ServiceCall) -> None:
        await _import_one(call.data["path"], call.data.get("source", SOURCE_AUTO))

    async def handle_clear(call: ServiceCall) -> None:
        await store.async_clear(call.data.get("source"))
        await coordinator.async_notify_change()

    hass.services.async_register(DOMAIN, SERVICE_IMPORT_XML, handle_import, schema=IMPORT_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CLEAR_DATA, handle_clear, schema=CLEAR_SCHEMA)

    # Folder watcher — runs against the resolved watch_dir (option or default)
    watch_dir_str = str(watch_dir)

    async def _scan(_now=None) -> None:
        # Filesystem calls go through the executor: HA flags blocking I/O in the event loop.
        try:
            names = await hass.async_add_executor_job(os.listdir, watch_dir_str)
        except FileNotFoundError:
            _LOGGER.warning("Watch dir disappeared: %s", watch_dir_str)
            return
        for name in names:
            if not name.lower().endswith(".xml"):
                continue
            fpath = os.path.join(watch_dir_str, name)
            try:
                await _import_one(fpath, SOURCE_AUTO)
                await hass.async_add_executor_job(os.rename, fpath, fpath + ".imported")
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Import failed for %s: %s", fpath, err)
                try:
                    await hass.async_add_executor_job(os.rename, fpath, fpath + ".failed")
                except OSError:
                    pass

    unsub = async_track_time_interval(hass, _scan, timedelta(seconds=WATCH_INTERVAL_S))
    hass.data[DOMAIN][entry.entry_id]["watch_unsub"] = unsub
    hass.async_create_task(_scan())

    entry.async_on_unload(entry.add_update_listener(_update_listener))
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    bucket = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
    unsub = bucket.get("watch_unsub")
    if unsub:
        unsub()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not hass.data[DOMAIN]:
        for svc in (SERVICE_IMPORT_XML, SERVICE_CLEAR_DATA):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
    return unloaded
