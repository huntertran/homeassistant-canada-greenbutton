"""Offline tests. Run from fetch_data with python -m unittest discover -s tests -v."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree as ET

import enbridge_parser
import fetch_enbridge as fetch

HERE = Path(__file__).resolve().parents[1]
SAMPLE = (HERE / "enbridge_sample.xml").read_bytes()
WEEK = 7 * 86400
START = 1_700_000_000


def bill(start=START, usage="1000", uom=167):
    return f"""<UsageSummary>
      <billingPeriod><start>{start}</start><duration>{4 * WEEK}</duration></billingPeriod>
      <billLastPeriod>42000</billLastPeriod>
      <costAdditionalDetailLastPeriod><note>Usage (unadjusted)</note>
        <measurement><uom>{uom}</uom><value>{usage}</value>
        <powerOfTenMultiplier>-3</powerOfTenMultiplier></measurement>
      </costAdditionalDetailLastPeriod>
    </UsageSummary>"""


def reading(start=START, value=1000, duration=WEEK):
    return f"""<IntervalReading><timePeriod><start>{start}</start>
      <duration>{duration}</duration></timePeriod><value>{value}</value></IntervalReading>"""


def feed(*parts):
    return ("<feed>" + "".join(parts) + "</feed>").encode()


def gas_bill(start=START, value=8000, quality=19, unit=42, multiplier=-3, days=29):
    # Enbridge's billing end is inclusive. An interval ending at the same
    # boundary lasts one day longer than the XML billingPeriod duration.
    details = f"""
        <currentBillingPeriodOverAllConsumption>
          <uom>{unit}</uom><powerOfTenMultiplier>{multiplier}</powerOfTenMultiplier>
          <value>{value}</value><timeStamp>999999999</timeStamp>
        </currentBillingPeriodOverAllConsumption>
        <qualityOfReading>{quality}</qualityOfReading>"""
    for note, amount in [
        ("Number of days in bill period", days),
        ("Billing Period - Previous Read Date", start - 86400),
        ("Billing Period - Current Read Date", start + 4 * WEEK),
    ]:
        details += f"""<costAdditionalDetailLastPeriod><note>{note}</note>
          <measurement><value>{amount}</value></measurement></costAdditionalDetailLastPeriod>"""
    return bill(start).replace("</UsageSummary>", details + "</UsageSummary>")


GAS_TYPE = """<ReadingType><commodity>7</commodity><kind>58</kind>
    <accumulationBehaviour>4</accumulationBehaviour><uom>42</uom>
    <powerOfTenMultiplier>-3</powerOfTenMultiplier></ReadingType>"""


# Exercise the real integration without loading HA's setup entry point. Replace
# only the storage/recorder boundaries used by the store and statistics modules.
component = ModuleType("offline_greenbutton")
component.__path__ = [str(HERE.parent / "custom_components" / "canada_greenbutton")]
recorder = MagicMock()
with patch.dict(sys.modules, {
    component.__name__: component,
    "homeassistant.core": MagicMock(),
    "homeassistant.const": MagicMock(),
    "homeassistant.helpers.storage": MagicMock(),
    "homeassistant.components.recorder.statistics": recorder,
    "homeassistant.components.recorder.models": SimpleNamespace(
        StatisticData=dict, StatisticMetaData=dict, StatisticMeanType=MagicMock(),
    ),
}):
    from offline_greenbutton.parser import EnbridgeParser, detect_source
    from offline_greenbutton.statistics import parse_start, push_enbridge_statistics
    from offline_greenbutton.store import GreenButtonStore


class ImportTests(unittest.TestCase):
    def test_sample_and_zero_usage(self):
        summary = enbridge_parser.validate_export(SAMPLE)
        self.assertEqual((summary.bills, summary.intervals), (1, 0))
        self.assertEqual(summary.latest_end.date().isoformat(), "2026-05-27")
        for xml in [SAMPLE, feed(bill(usage="0"), reading(duration=WEEK - 1))]:
            root = ET.fromstring(xml)
            self.assertEqual(detect_source(root), "enbridge")
            data = EnbridgeParser().parse_root(root)
            result = enbridge_parser.validate_export(xml)
            self.assertEqual(result.bills, len(data.billing_periods))
            self.assertEqual(result.intervals, len(data.readings))
        self.assertEqual(data.billing_periods[0].usage_cubic_meters, 0)

    def test_overlap_and_correction(self):
        store = GreenButtonStore(None)
        second = START + 4 * WEEK
        third = second + 4 * WEEK
        initial = feed(bill(), bill(second), reading(), reading(second))
        overlap = feed(bill(second), bill(third), reading(second), reading(third))
        corrected = feed(bill(second, "3000"), reading(second, 3000))
        for xml, expected in [(initial, [1, 2]), (overlap, [2, 3]),
                              (overlap, [2, 3]), (corrected, [4, 5])]:
            enbridge_parser.validate_export(xml)
            root = ET.fromstring(xml)
            self.assertEqual(detect_source(root), "enbridge")
            data = EnbridgeParser().parse_root(root)
            store.put("enbridge", "default", data)
            account = store.data["enbridge"]["default"]
            since = parse_start(data.readings[0].start)
            asyncio.run(push_enbridge_statistics(None, "default", account["readings"], since=since))
            points = recorder.async_add_external_statistics.call_args.args[2]
            self.assertEqual([p["sum"] for p in points], expected)
        self.assertEqual([b["usage_cubic_meters"] for b in account["billing_periods"]], [1, 3, 1])
        self.assertEqual([r["cubic_meters"] for r in account["readings"]], [1, 3, 1])


class GasStatisticsTests(unittest.TestCase):
    period = 29 * 86400

    def setUp(self):
        self.store = GreenButtonStore(None)

    def replay(self, xml):
        root = ET.fromstring(xml)
        self.assertEqual(detect_source(root), "enbridge")
        data = EnbridgeParser().parse_root(root)
        self.store.put("enbridge", "default", data)
        self.account = self.store.data["enbridge"]["default"]
        recorder.reset_mock()
        asyncio.run(push_enbridge_statistics(
            None, "default", self.account["readings"],
            billing_periods=self.account["billing_periods"],
        ))
        if not recorder.async_add_external_statistics.called:
            return []
        points = recorder.async_add_external_statistics.call_args.args[2]
        return [(point["state"], point["sum"]) for point in points]

    def test_billing_only_sample(self):
        self.assertEqual(self.replay(SAMPLE), [(172, 172)])
        self.assertEqual(self.account["readings"], [])
        stored = self.account["billing_periods"][0]
        self.assertEqual(stored["consumption_uom"], 42)
        self.assertEqual(stored["consumption_multiplier"], -3)
        self.assertEqual(stored["quality_of_reading"], 19)
        self.assertEqual(stored["coverage_end"], "2026-05-28T00:00:00+00:00")
        self.assertAlmostEqual(stored["usage_cubic_meters"], 171.315)

    def test_projection_replaced_and_later_sums_recomputed(self):
        second = START + self.period
        first = gas_bill()
        projected = gas_bill(second, 3000, quality=12)
        xml = feed(first, first, projected, gas_bill(second + self.period, 1000),
                   reading(START, 8000, self.period))
        for _ in range(2):
            self.assertEqual(self.replay(xml), [(8, 8), (3, 11), (1, 12)])
            self.assertEqual(len(self.account["readings"]), 1)
            self.assertEqual(len(self.account["billing_periods"]), 3)
        corrected = [(8, 8), (4, 12), (1, 13)]
        self.assertEqual(self.replay(feed(gas_bill(second, 4000))), corrected)
        self.assertEqual(self.replay(xml), corrected)
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.replay(feed(bill(second))), corrected)

    def test_late_meter_wins_in_either_order(self):
        interval = feed(GAS_TYPE, reading(START, 6500, self.period))
        summary = feed(gas_bill())
        self.assertEqual(self.replay(summary), [(8, 8)])
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.replay(interval), [(6.5, 6.5)])
            self.store = GreenButtonStore(None)
            self.assertEqual(self.replay(interval), [(6.5, 6.5)])
            self.assertEqual(self.replay(summary), [(6.5, 6.5)])

    def test_partial_then_complete_interval_coverage(self):
        self.assertEqual(self.replay(feed(gas_bill())), [(8, 8)])
        with self.assertLogs(level="WARNING"):
            points = self.replay(feed(GAS_TYPE, reading(START + WEEK, 6000, self.period - WEEK)))
        self.assertEqual(points, [(None, 0), (6, 6)])
        self.assertEqual(self.replay(feed(GAS_TYPE, reading(START, 2000, WEEK))), [(2, 2), (6, 8)])
        with self.assertLogs(level="WARNING"):
            points = self.replay(feed(GAS_TYPE, reading(START, 8000, self.period)))
        self.assertEqual(points, [(8, 8), (None, 8)])

    def test_overlap_between_two_bills_is_flagged(self):
        with self.assertLogs(level="WARNING"):
            points = self.replay(feed(gas_bill(), gas_bill(START + WEEK)))
        self.assertEqual(points, [(None, 0), (None, 0)])

    def test_zero_scaled_invalid_and_legacy_totals(self):
        self.assertEqual(self.replay(feed(bill())), [])
        for invalid in (gas_bill(unit=167), gas_bill(days=12), gas_bill(value=""),
                        gas_bill(multiplier="bad"), gas_bill(value=-1000)):
            with self.subTest(invalid=invalid), self.assertLogs(level="WARNING"):
                self.assertEqual(self.replay(feed(invalid)), [])
        self.assertEqual(self.replay(feed(gas_bill(value=0))), [(0, 0)])
        self.assertEqual(self.replay(feed(gas_bill(value=123, multiplier=-2))), [(1.23, 1.23)])


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / "result.xml.local"
        self.enterContext(patch.dict(os.environ, {
            "ENBRIDGE_EMAIL": "test@example.invalid", "ENBRIDGE_PASSWORD": "dummy-secret",
            "ENBRIDGE_SERVICE_ADDRESS": "123 TEST STREET", "ENBRIDGE_LOOKBACK_DAYS": "90",
            "HA_BASE_URL": "http://ha.invalid", "HA_TOKEN": "fake", "HEADLESS": "1",
            "GDRIVE_REFRESH_TOKEN": "fake", "SAVE_LOCAL": "",
            "LOCALAPPDATA": str(self.directory),
        }))
        self.enterContext(patch.object(fetch, "load_env_local"))
        self.enterContext(patch.object(fetch, "DIAG_DIR", self.directory))
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.enterContext(redirect_stderr(self.log))
        self.post = self.enterContext(patch("requests.post"))
        self.upload = self.enterContext(patch.object(fetch.ha_upload, "post_xml"))
        self.drive = self.enterContext(patch.object(fetch.enbridge_drive_upload, "upload_json"))
        self.playwright = self.enterContext(patch.object(fetch, "async_playwright"))
        self.launch = AsyncMock()
        self.playwright.return_value.__aenter__.return_value.chromium.launch = self.launch
        self.download = self.enterContext(patch.object(fetch, "_download", return_value=SAMPLE))
        self.enterContext(patch("asyncio.sleep", new_callable=AsyncMock))

    def trial(self):
        return fetch.main(["--download-only", str(self.output)])

    def test_preflight(self):
        for name, value in [("ENBRIDGE_EMAIL", " "), ("ENBRIDGE_PASSWORD", ""),
                            ("ENBRIDGE_SERVICE_ADDRESS", " "), ("ENBRIDGE_LOOKBACK_DAYS", "0"),
                            ("ENBRIDGE_LOOKBACK_DAYS", "invalid"), ("ENBRIDGE_LOOKBACK_DAYS", "-2")]:
            with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                self.assertEqual(self.trial(), 1)
                self.assertIn(name, self.log.getvalue())
        self.playwright.assert_not_called()
        self.post.assert_not_called()

    def test_visible_trial_never_uploads_or_overwrites(self):
        with patch.dict(os.environ, {"HA_TOKEN": "", "HA_BASE_URL": "",
                                     "SAVE_LOCAL": str(self.directory / "extra.xml")}):
            self.assertEqual(self.trial(), 0)
            self.assertEqual(self.trial(), 1)
        self.assertEqual(self.output.read_bytes(), SAMPLE)
        self.assertFalse((self.directory / "extra.xml").exists())
        self.assertEqual(self.launch.await_count, 1)
        self.assertFalse(self.launch.call_args.kwargs["headless"])
        self.assertGreaterEqual(self.launch.call_args.kwargs["slow_mo"], 1000)
        self.assertIn("Usable gas intervals: 0", self.log.getvalue())
        self.post.assert_not_called()
        self.upload.assert_not_called()
        self.drive.assert_not_called()

    def test_failed_trial_redacts_details_and_does_not_notify(self):
        self.download.side_effect = RuntimeError("dummy-secret test@example.invalid 123 TEST STREET")
        self.assertEqual(self.trial(), 1)
        self.download.assert_awaited_once()
        self.assertFalse(self.output.exists())
        self.post.assert_not_called()
        self.upload.assert_not_called()
        self.drive.assert_not_called()
        for key in ("ENBRIDGE_PASSWORD", "ENBRIDGE_EMAIL", "ENBRIDGE_SERVICE_ADDRESS"):
            self.assertNotIn(os.environ[key], self.log.getvalue())

    def test_invalid_downloads_never_uploaded(self):
        hourly = reading(duration=3600).replace("<value>", "<tou>1</tou><value>")
        for xml in [b"", b"<html>error</html>", b"<feed", feed(), feed(reading()),
                    feed(bill(usage="")), feed(bill(uom=72)), feed(bill(), hourly),
                    feed(bill().replace("42000", "bad")), feed(bill(), bill(usage=""))]:
            with self.subTest(xml=xml):
                self.download.return_value = xml
                self.assertEqual(fetch.main([]), 1)
        self.assertIn("Missing or invalid unadjusted gas usage", self.log.getvalue())
        self.upload.assert_not_called()
        self.drive.assert_not_called()

    def test_unexpected_receipt_stops_without_logging_private_path(self):
        self.upload.return_value = {"ok": True, "bytes": len(SAMPLE), "path": "/private/dummy-secret.xml"}
        self.assertEqual(fetch.main([]), 1)
        self.upload.assert_called_once()
        self.assertIn("Unexpected HA upload receipt", self.log.getvalue())
        self.assertNotIn("dummy-secret", self.log.getvalue())

    def test_ha_failure_and_recovery(self):
        filename = "enbridge_20261213-213800Z.xml"
        self.upload.side_effect = [RuntimeError("dummy-secret"), {
            "ok": True, "bytes": len(SAMPLE), "path": f"/private/{filename}",
        }]
        self.assertEqual(fetch.main([]), 1)
        self.assertEqual(fetch.main([]), 0)
        self.assertIn(filename, self.log.getvalue())
        self.assertNotIn("/private/", self.log.getvalue())
        self.upload.assert_called_with(SAMPLE, source="enbridge")
        self.assertEqual(self.post.call_count, 2)
        for call, action in zip(self.post.call_args_list, ("create", "dismiss")):
            self.assertTrue(call.args[0].endswith("/persistent_notification/" + action))
            self.assertEqual(call.kwargs["json"]["notification_id"], "greenbutton_fetch_enbridge")
            self.assertNotIn("dummy-secret", str(call))
        self.assertNotIn("dummy-secret", self.log.getvalue())

class PortalTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_opens_share_in_new_tab(self):
        async with fetch.async_playwright() as p:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            try:
                page = await browser.new_page()
                await page.context.set_offline(True)

                async def local(route):
                    if route.request.url == "https://offline.invalid/dashboard":
                        body = '<a href="/My-Account/Share-my-Data" target="_blank">Share My Data</a>'
                    else:
                        body = '<button class="overSelect">Address</button>'
                    await route.fulfill(content_type="text/html", body=body)

                await page.context.route("**/*", local)
                await page.goto("https://offline.invalid/dashboard")
                with patch.object(fetch, "_progress"):
                    target = await fetch._open_share_page(page)
                self.assertIsNot(target, page)
                self.assertTrue(await target.locator(".overSelect").is_visible())
                await target.set_content("""
                    <p>test@example.invalid Too many requests</p>
                    <div role="dialog" hidden>Rewards</div>
                    <div role="dialog">Terms and Conditions test@example.invalid</div>
                """)
                status = await fetch._navigation_status(target)
                self.assertIn("'rateLimit': True", status)
                self.assertIn("'visibleDialogs': 1", status)
                self.assertIn("'rewardsDialog': False", status)
                self.assertIn("'consentDialog': True", status)
                self.assertNotIn("example.invalid", status)
            finally:
                await browser.close()

    async def test_delayed_form_after_notification(self):
        async with fetch.async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.context.set_offline(True)
                page.set_default_timeout(2500)
                for link in ("", '<a href="#" onclick="window.clicked=true">Share My Data</a>'):
                    with self.subTest(link_present=bool(link)):
                        await page.set_content(f"""
                            <div id="notificationDiv">
                              <button id="closeNotification" onclick="
                                this.parentNode.hidden=true;
                                setTimeout(() => document.querySelector('.overSelect').hidden=false, 300)
                              ">Close</button>
                            </div>
                            {link}
                            <button class="overSelect" hidden>Address</button>
                        """)
                        with patch.object(fetch, "_progress"):
                            await fetch._open_share_page(page)
                        self.assertTrue(await page.locator(".overSelect").is_visible())
                        self.assertFalse(await page.evaluate("Boolean(window.clicked)"))
            finally:
                await browser.close()

    async def test_ambiguous_address_stops_before_selection(self):
        page = MagicMock()
        page.locator.return_value.click = AsyncMock()
        options = page.locator.return_value.get_by_text.return_value
        options.first.wait_for = AsyncMock()
        options.count = AsyncMock(return_value=2)
        with self.assertRaisesRegex(fetch.FetchError, "Ambiguous"), patch.object(fetch, "_progress"):
            await fetch._select_address(page, "123 TEST STREET")
        options.click.assert_not_called()

    async def test_changed_dates_or_unchecked_type_stops_export(self):
        page = MagicMock()
        checked = page.get_by_role.return_value.is_checked = AsyncMock()
        checked.side_effect = [True, False, True, True]
        dates = ("01/01/2026", "04/01/2026")
        page.locator.return_value.input_value = AsyncMock(side_effect=["03/01/2026", dates[1]])
        with self.assertRaisesRegex(fetch.FetchError, "deselected"):
            await fetch._verify_selection(page, dates)
        with self.assertRaisesRegex(fetch.FetchError, "dates"):
            await fetch._verify_selection(page, dates)

    async def test_http_rate_limit_stops_without_retry(self):
        page = MagicMock()

        async def limited(*args):
            page.context.on.call_args.args[1](SimpleNamespace(status=429))
            await asyncio.Future()

        with patch.object(fetch, "_request_export", side_effect=limited) as request:
            with self.assertRaisesRegex(fetch.FetchError, "429"):
                await fetch._download(page, "", "", "", ("", ""))
            request.assert_awaited_once()
