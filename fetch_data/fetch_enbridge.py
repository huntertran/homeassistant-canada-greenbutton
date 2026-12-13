"""Fetch Enbridge Gas bills and usage. Use --download-only PATH for a visible trial."""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.async_api import Page, Response, TimeoutError as PWTimeout, async_playwright

import enbridge_drive_upload
import enbridge_parser
import fetch_support
import ha_upload
from env_local import load_env_local

LOGIN_URL = "https://myaccount.enbridgegas.com/sign-in?returnUrl=%2FMy-Account%2FShare-my-Data"
DIAG_DIR = Path(__file__).parent / "_diag"
TORONTO = ZoneInfo("America/Toronto")


class FetchError(RuntimeError):
    """Only fixed, non-sensitive messages may reach the journal or HA."""


def _progress(message: str) -> None:
    print(f"[{datetime.now(TORONTO):%H:%M:%S %Z}] {message}", flush=True)


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise FetchError(f"Missing {name}.")
    return value


def _date_range() -> tuple[str, str]:
    try:
        days = int(os.environ.get("ENBRIDGE_LOOKBACK_DAYS", "14"))
        if days <= 0:
            raise ValueError
        today = datetime.now(TORONTO).date()
        start = today - timedelta(days=days)
    except (ValueError, OverflowError):
        raise FetchError("ENBRIDGE_LOOKBACK_DAYS must be a positive day count.") from None
    return start.strftime("%m/%d/%Y"), today.strftime("%m/%d/%Y")


def _check_destination(path: Path) -> None:
    # Windows files inherit their directory's ACL. Keep trials under LocalAppData.
    parent = path.parent.resolve()
    if not parent.is_dir() or path.exists() or path.is_symlink():
        raise FetchError("Choose a new file in an existing private directory.")
    if os.name == "nt":
        if not parent.is_relative_to(Path(_required("LOCALAPPDATA")).resolve()):
            raise FetchError("Choose a private output path under %LOCALAPPDATA%.")
    elif parent.stat().st_mode & 0o077 or parent.stat().st_uid != os.getuid():
        raise FetchError("Choose a directory owned by you with permissions 0700.")


def _save_private(path: Path, data: bytes) -> None:
    with path.open("xb") as output:
        if os.name != "nt":
            os.fchmod(output.fileno(), 0o600)
        output.write(data)


async def _fill_date_field(page: Page, field_id: str, date_str: str) -> None:
    """Set a jQuery UI datepicker field via JS (direct fill fights the picker)."""
    await page.evaluate(
        """([id, val]) => {
            const el = document.getElementById(id);
            // jQuery UI datepicker
            if (typeof $ !== 'undefined' && $(el).data('datepicker')) {
                $(el).datepicker('setDate', val);
            } else {
                // Fallback: native value setter so React/Vue detect the change
                const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, val);
            }
            el.dispatchEvent(new Event('input',  {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        [field_id, date_str],
    )


async def _request_export(
    page: Page, email: str, password: str, address: str, dates: tuple[str, str],
) -> bytes:
    _progress("Opening My Account.")
    await page.goto(os.environ.get("ENBRIDGE_LOGIN_URL") or LOGIN_URL, wait_until="domcontentloaded")
    cookie = page.get_by_role("button", name="Accept all cookies")
    try:
        await cookie.wait_for(timeout=5_000)
    except PWTimeout:
        pass
    else:
        await cookie.click()

    _progress("Signing in once. Waiting for Share My Data.")
    await page.get_by_role("textbox", name="Email address:").fill(email)
    password_field = page.get_by_label("Password:", exact=True).or_(
        page.get_by_role("textbox", name="Password:")
    )
    await password_field.fill(password)
    await page.get_by_role("button", name="Sign in", exact=True).click()

    page = await _open_share_page(page)
    await _select_address(page, address)

    _progress("Selecting Billing and Gas usage.")
    await page.get_by_role("button", name="Select one or more").click()
    for name in ("Billing", "Gas usage"):
        await page.get_by_role("checkbox", name=name).check()
    _progress(f"Setting dates from {dates[0]} through {dates[1]}.")
    await _fill_date_field(page, "fromDate", dates[0])
    await _fill_date_field(page, "toDate", dates[1])
    await page.locator("body").click(position={"x": 1, "y": 1})
    await page.get_by_role("checkbox", name="I agree to the Terms and").check()
    await _verify_selection(page, dates)

    _progress("Requesting one export. Waiting for the Download link.")
    await page.get_by_role("button", name="Download my data").click()
    trigger = page.get_by_text("Download", exact=True)
    await trigger.wait_for(timeout=60_000)
    _progress("Downloading the XML file.")
    async with page.expect_download(timeout=120_000) as pending:
        await trigger.click()
    download = await pending.value
    return Path(await download.path()).read_bytes()


async def _navigation_status(page: Page) -> str:
    """Only fixed categories and counts. URLs and page text can contain account data."""
    path = urlsplit(page.url).path.lower().rstrip("/")
    location = ("share" if path.endswith("/share-my-data") else
                "sign-in" if path.endswith("/sign-in") else "other")
    flags = await page.evaluate(r"""() => {
        const text = document.body?.innerText || '';
        const visible = selector => Array.from(document.querySelectorAll(selector))
            .filter(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible');
        const dialogs = visible('[role=dialog],[role=alertdialog],dialog[open],.modal');
        const message = dialogs.map(el => el.innerText).join(' ');
        return {
            rateLimit: /too many (requests|attempts)|rate limit|try again later/i.test(text),
            accessDenied: /access denied|request blocked|forbidden/i.test(text),
            verification: /verification code|verify you are human|security check/i.test(text),
            visibleDialogs: dialogs.length,
            rewardsDialog: /rewards/i.test(message),
            consentDialog: /consent|terms and conditions|agree/i.test(message),
            notification: visible('#notificationDiv').length > 0,
            shareLink: visible('a').some(a => /share my data/i.test(a.innerText)),
            dropdowns: document.querySelectorAll('.overSelect').length,
            dateFields: document.querySelectorAll('#fromDate,#toDate').length
        };
    }""")
    return f"page={location} tabs={len(page.context.pages)} frames={len(page.frames)} {flags}"


async def _open_share_page(page: Page) -> Page:
    # Wait for visible controls only. A hidden banner can precede the active
    # form in document order, causing an unfiltered .first to time out.
    skip = page.locator("a#btnSkipMFA:visible").and_(page.get_by_text("Skip MFA", exact=True))
    activate = page.locator("a#btnActivateMFA:visible")
    share = page.get_by_role("link", name="Share My Data")
    dropdown = page.locator(".overSelect:visible")
    banner = page.locator("#notificationDiv:visible")
    ready = share.or_(dropdown).or_(banner)
    stage = "waiting for the signed-in page"
    try:
        await skip.or_(ready).first.wait_for(timeout=45_000)
        if await skip.is_visible():
            if not await activate.is_visible():
                raise FetchError("Unrecognized sign-in prompt. No choice was made.")
            _progress("Optional enrollment offered. Selecting Skip MFA once.")
            await skip.click()
            await skip.wait_for(state="hidden")
            await ready.first.wait_for()
        if await banner.is_visible():
            _progress("Closing the account notification.")
            stage = "closing the account notification"
            await banner.locator("#closeNotification").click()
            await banner.wait_for(state="hidden")
        # The notification can disappear before the return URL finishes
        # rendering. Don't commit to waiting for a dashboard-only link.
        stage = "waiting for the address dropdown or dashboard link"
        await dropdown.or_(share).first.wait_for()
        try:
            # Navigation links can render before the form on the same page.
            await dropdown.wait_for(timeout=5_000)
        except PWTimeout:
            stage = "opening the dashboard link"
            _progress("Opening Share My Data from the dashboard.")
            origin = urlsplit(page.url)
            target = None
            try:
                async with page.expect_popup(timeout=10_000) as popup:
                    await share.click()
                    stage = "checking for a new tab"
                target = await popup.value
            except PWTimeout:
                if stage == "opening the dashboard link":
                    raise
            stage = "waiting for the address dropdown after navigation"
            # Follow only a same-origin Share My Data popup opened by this page.
            if target is not None:
                await target.wait_for_load_state("domcontentloaded")
                dest = urlsplit(target.url)
                if ((dest.scheme, dest.netloc) != (origin.scheme, origin.netloc)
                        or not dest.path.lower().rstrip("/").endswith("/share-my-data")):
                    raise FetchError("Unexpected destination from the dashboard.")
                page = target
            await page.locator(".overSelect:visible").wait_for(timeout=45_000)
        return page
    except PWTimeout:
        _progress(await _navigation_status(page))
        raise FetchError(f"Portal timed out while {stage}. Check for a prompt or login error.") from None


async def _select_address(page: Page, address: str) -> None:
    _progress("Checking the service address.")
    await page.locator(".overSelect:visible").click()
    options = page.locator(
        "#multi-checkboxes, #checkboxes, .multiselect, [role=listbox]"
    ).get_by_text(address)
    try:
        await options.first.wait_for(timeout=10_000)
    except PWTimeout:
        raise FetchError("No matching address in the dropdown.") from None
    if await options.count() != 1:
        raise FetchError("Ambiguous service address. Use a more specific match.")
    await options.click()


async def _verify_selection(page: Page, dates: tuple[str, str]) -> None:
    for name in ("Billing", "Gas usage"):
        if not await page.get_by_role("checkbox", name=name, include_hidden=True).is_checked():
            raise FetchError("Billing or Gas usage was deselected.")
    actual = (
        await page.locator("#fromDate").input_value(),
        await page.locator("#toDate").input_value(),
    )
    if actual != dates:
        raise FetchError("Portal changed the requested dates. Check the allowed range.")


async def _download(
    page: Page, email: str, password: str, address: str, dates: tuple[str, str],
) -> bytes:
    # Stop the current attempt even if the site reports a limit through an XHR.
    attempt = asyncio.create_task(_request_export(page, email, password, address, dates))

    def stop_if_limited(response: Response) -> None:
        if response.status == 429:
            attempt.cancel()
        elif response.status >= 400 and response.request.resource_type in ("document", "xhr", "fetch"):
            _progress(f"Portal request returned HTTP {response.status} ({response.request.resource_type}).")

    page.context.on("response", stop_if_limited)
    try:
        return await attempt
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise FetchError("HTTP 429. Stop and wait for the portal's rate limit to clear.") from None
    finally:
        page.context.remove_listener("response", stop_if_limited)


async def _fetch(output: Path | None) -> None:
    email = _required("ENBRIDGE_EMAIL").strip()
    password = _required("ENBRIDGE_PASSWORD")
    address = _required("ENBRIDGE_SERVICE_ADDRESS").strip()
    if len(address.split()) < 2:
        raise FetchError("Use a specific ENBRIDGE_SERVICE_ADDRESS, including the street name.")
    dates = _date_range()
    if output is not None:
        _check_destination(output)
        _progress("Visible trial. Local file only. No uploads or HA notifications.")
    else:
        _required("HA_BASE_URL")
        _required("HA_TOKEN")
        _progress("Upload mode. Validated XML will be sent to HA.")

    headed = output is not None or os.environ.get("HEADLESS", "0") != "1"
    async with async_playwright() as p:
        # Use the same full Chromium build as the visible trial in both modes.
        browser = await p.chromium.launch(channel="chromium", headless=not headed, slow_mo=1500)
        try:
            page = await browser.new_page(accept_downloads=True, timezone_id="America/Toronto")
            raw = await _download(page, email, password, address, dates)
            summary = enbridge_parser.validate_export(raw)
            _progress(
                f"Validated {len(raw)} bytes. Bills: {summary.bills}. "
                f"Latest bill end: {summary.latest_end:%Y-%m-%d %H:%M UTC}. "
                f"Usable gas intervals: {summary.intervals}."
            )
            if output is not None:
                _save_private(output, raw)
                _progress("Saved locally. Closing the browser in 10 seconds.")
                return
        finally:
            if output is not None:
                await asyncio.sleep(10)
            await browser.close()

    if local_copy := os.environ.get("SAVE_LOCAL"):
        Path(local_copy).write_bytes(raw)
    if os.environ.get("GDRIVE_REFRESH_TOKEN"):
        try:
            payload = enbridge_parser.parse_xml(raw)
            payload["savedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            enbridge_drive_upload.upload_json(payload)
            _progress("Drive sync complete.")
        except Exception:
            print("Drive upload failed (non-fatal).", file=sys.stderr)

    _progress("Uploading to HA.")
    try:
        receipt = ha_upload.post_xml(raw, source="enbridge")
        filename = Path(receipt["path"]).name
        if (receipt.get("ok") is not True or receipt.get("bytes") != len(raw)
                or not re.fullmatch(r"enbridge_[0-9]{8}-[0-9]{6}Z\.xml", filename)):
            raise FetchError("Unexpected HA upload receipt. Check the watcher before retrying.")
    except FetchError:
        raise
    except Exception:
        raise FetchError("HA upload failed. Check HA connectivity and configuration.") from None
    _progress(f"Uploaded {len(raw)} bytes to HA as {filename}. Check the watcher for import status.")


async def run(output: Path | None = None) -> None:
    # Playwright errors can contain filled values, selectors, URLs and page content.
    try:
        await _fetch(output)
    except (FetchError, enbridge_parser.InvalidExport):
        raise
    except PWTimeout:
        raise FetchError("Portal timed out. See the last progress message.") from None
    except Exception as err:
        raise FetchError(f"{type(err).__name__} during fetch. See the last progress message.") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download-only", type=Path, metavar="PATH",
                        help="Open a slow, visible browser and save a new private file only.")
    args = parser.parse_args(argv)
    load_env_local()
    if args.download_only is None:
        return fetch_support.run_main("enbridge", run, DIAG_DIR)
    # Bypass the shared runner entirely, including its success notification dismissal.
    try:
        asyncio.run(run(args.download_only))
    except (FetchError, enbridge_parser.InvalidExport) as err:
        print(f"Trial failed: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
