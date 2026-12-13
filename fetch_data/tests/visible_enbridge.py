"""Opt-in, visible Playwright rehearsal. No portal, real credentials or HA required."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fetch_enbridge as fetch

PAGE = """<!doctype html>
<html lang="en"><title>Offline test | Gas export</title>
<style>
body {background:#eef4f7; color:#153142; font:18px system-ui; margin:5vh auto; max-width:600px}
main {background:white; padding:24px 36px; border-radius:16px}
h1 {font-size:26px; margin:0 0 12px}
label {display:block; margin:14px 0}
input,button,a {font:inherit; padding:7px; border-radius:5px; border:1px solid #9ab}
button,a {background:#126453; color:white; cursor:pointer; padding:8px 16px}
p {color:#126453; font-weight:bold}
</style>
<main><h1>Offline test · Enbridge Gas fetch</h1>
Local simulation with dummy data. Network disabled.
<section id="login"><p>1 / 3 · Sign in</p>
<button onclick="this.remove()">Accept all cookies</button>
<label>Email address: <input type="text"></label>
<label>Password: <input type="password"></label>
<button onclick="login.hidden=true; enroll.hidden=false">Sign in</button></section>
<section hidden id="enroll"><p>Optional enrollment (simulation)</p>
<a id="btnSkipMFA" href="#" onclick="enroll.hidden=true; notificationDiv.hidden=false; return false">Skip MFA</a>
<a id="btnActivateMFA" href="#">Activate MFA</a></section>
<section id="notificationDiv" hidden><p>Test notification</p>
<button id="closeNotification" onclick="notificationDiv.hidden=true; share.hidden=false">X</button></section>
<section hidden id="share"><p>2 / 3 · Share My Data</p>
<div class="multi-address">
<button class="overSelect" onclick="document.getElementById('multi-checkboxes').hidden=false">Service address</button>
<div id="multi-checkboxes" hidden><label><input type="checkbox">123 TEST STREET</label></div></div>
<button onclick="types.hidden=false">Select one or more</button>
<div id="types" hidden>
<label><input type="checkbox">Billing</label>
<label><input type="checkbox">Gas usage</label></div>
<label>From <input id="fromDate"></label><label>To <input id="toDate"></label>
<label><input type="checkbox">I agree to the Terms and Conditions</label>
<button onclick="prepare()">Download my data</button></section>
<section id="result" hidden><p>3 / 3 · Test export ready</p>
<a id="file" download="offline.xml">Download</a>
<p id="status"></p></section></main>
<script>
function prepare() {
  if (document.querySelectorAll('input:checked').length !== 4) return;
  share.hidden=true; result.hidden=false;
  file.href=URL.createObjectURL(new Blob([%s], {type:'application/xml'}));
  file.onclick=()=>statusLine();
}
function statusLine() {
  document.querySelector('#status').textContent='Downloaded one simulated bill · No uploads';
}
</script></html>"""


class VisibleTrial(unittest.TestCase):
    def test_local_browser(self):
        start = datetime.now(timezone.utc) - timedelta(days=35)
        xml = f"""<feed><UsageSummary>
          <billingPeriod><start>{int(start.timestamp())}</start><duration>2592000</duration></billingPeriod>
          <billLastPeriod>42000</billLastPeriod>
          <costAdditionalDetailLastPeriod><note>Usage (unadjusted)</note>
          <measurement><uom>167</uom><value>0</value></measurement>
          </costAdditionalDetailLastPeriod></UsageSummary></feed>"""
        url = "https://offline.invalid/"
        download = fetch._download

        async def offline_download(page, *args):
            await page.context.set_offline(True)

            async def local_only(route):
                if route.request.url == url:
                    await route.fulfill(content_type="text/html; charset=utf-8", body=PAGE % json.dumps(xml))
                else:
                    await route.abort()

            await page.context.route("**/*", local_only)
            # No enrollment prompt on subsequent visits. A hidden banner
            # must not prevent detection of the visible address dropdown.
            await page.set_content('<div id="notificationDiv" hidden></div>'
                                   '<button class="overSelect">Service address</button>')
            await fetch._open_share_page(page)
            await page.set_content('<a id="btnSkipMFA" href="#">Skip MFA</a>')
            with self.assertRaisesRegex(fetch.FetchError, "Unrecognized"):
                await fetch._open_share_page(page)
            return await download(page, *args)

        base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
        with tempfile.TemporaryDirectory(dir=base) as directory, patch.dict(os.environ, {
            "ENBRIDGE_LOGIN_URL": url, "ENBRIDGE_EMAIL": "test@example.invalid",
            "ENBRIDGE_PASSWORD": "dummy", "ENBRIDGE_SERVICE_ADDRESS": "123 TEST STREET",
            "ENBRIDGE_LOOKBACK_DAYS": "90",
        }), patch.object(fetch, "load_env_local"), patch.object(fetch, "_download", offline_download), \
                patch("requests.post") as post:
            output = Path(directory) / "offline.xml.local"
            self.assertEqual(fetch.main(["--download-only", str(output)]), 0)
            self.assertEqual(output.read_bytes(), xml.encode())
            post.assert_not_called()
