# Enbridge Gas daily fetch

**Proposed rollout, 2026-12-13.** Alectra is running daily. Reuse its Proxmox container
(CT 102, `web-fetch`), Python environment and Home Assistant (HA) upload path. Leave
Alectra's schedule, settings and stored history alone. This account uses email and
password only. Two-step authentication, Gmail, Google Drive and GitHub Actions are
outside this rollout.

## What counts as success

Fetch **Billing** and **Gas usage** daily for one service address. A successful run can
return the same bill for many days. The important test is whether the next published
bill or correction reaches HA exactly once in the account's history.

| Decision | Reason |
| --- | --- |
| Keep the [existing timer](../deploy/local/greenbutton-enbridge.timer) at 09:45 America/Toronto with up to 30 minutes of random delay. | This staggers normal runs after Alectra. A missed run can fire on startup. No specific Enbridge publishing hour is assumed. |
| Start with `ENBRIDGE_LOOKBACK_DAYS=90` on the container. | The [sample export](../fetch_data/enbridge_sample.xml) covers 35 days inclusive. The 90-day live trial returned three complete bills. |
| Upload valid, unchanged exports during the trial. | HA [merges](../custom_components/canada_greenbutton/store.py) bills and readings by start time within each account. Repeated imports test that behavior and let corrected values replace earlier ones. |

The sample has no `IntervalReading` or `CustomerAccount`. HA can populate both last-bill
sensors from a `UsageSummary` alone. Its [gas parser](../custom_components/canada_greenbutton/parser/enbridge.py)
keeps intervals lasting at least seven days. Billing-only files can now supply
period totals for Energy statistics. The integration does not estimate daily use.

## 1. Prepare the fetcher and test offline

- [x] Extend [fetch_enbridge.py](../fetch_data/fetch_enbridge.py) with a download-only
  mode for the first live check. Require a private output path and skip all uploads
  and notifications in this mode. Today `SAVE_LOCAL` saves a copy **and still uploads**.
- [x] Validate nonempty credentials, a specific service address and a positive lookback
  before launching Chromium. Wait for the signed-in page, require one matching address
  in the dropdown and verify both checkboxes and the dates before downloading.
  Stop on unexpected login prompts. Remove routine sign-in screenshots and HTML dumps.
  Keep failure diagnostics private and redact account details from errors and logs.
- [x] Validate the XML before upload. Reject HTML, malformed or empty exports, and
  files that HA would classify as another utility. The [watcher](../custom_components/canada_greenbutton/__init__.py)
  uses [XML detection](../custom_components/canada_greenbutton/parser/detect.py), including
  the m³ measurement code 167. The `X-Source` header only names the file.
- [x] Log the requested range, bill count, latest bill end and usable interval count.
  The shared `latest_reading()` only checks interval starts. Accept a valid bill with
  zero intervals or zero usage. Flag missing usage fields separately from a measured zero.
  Investigate a usage-only response before enabling daily billing imports.
- [x] Test the sample, a synthetic overlapping export, a corrected bill with the same
  start, and invalid downloads. Verify one record per start, retained older history,
  continuous cumulative m³ for qualifying intervals and no upload on validation failure.
  Mock an HA upload failure and recovery to check exit status and the
  `greenbutton_fetch_enbridge` notification without changing real credentials.

**Offline results, 2026-12-13.** All ten [unit tests](../fetch_data/tests/test_enbridge.py)
passed. The [visible rehearsal](../fetch_data/tests/visible_enbridge.py) took about
32 seconds with networking disabled. It saved one simulated bill and zero intervals.
Live results are recorded below.

## 2. Verify one live export before writing to HA

**First live attempt, 2026-12-13 at 16:05 Toronto time.** The visible trial stopped
at the optional MFA enrollment prompt. No export was requested or uploaded. The
fetcher now selects **Skip MFA** once when the portal offers both enrollment choices.
Required verification stays out of scope. The updated offline rehearsal passed with
the enrollment prompt present, absent and missing its expected second choice.

**Second live attempt, 2026-12-13 at 16:09 Toronto time.** The visible download-only
run handled the optional prompt and notification, selected one matching address and
downloaded a 90-day export. The local HA parser detected Enbridge. Both existing HA
last-bill sensors use the same `default` account key as the export. No upload was made.

- Three consecutive bills have distinct starts. The first starts before the requested
  window. Inclusive dates match the bill day counts, and each total matches the XML's
  Total Gas Charges. The bill values have not been compared with separate statements.
- The file contains one interval covering the oldest bill. See the investigation below
  before enabling gas statistics. Keep the original trial file private.
- The container timer state is still unverified. Check it before deployment. Use the
  saved export for further local tests to avoid additional portal requests.

1. On CT 102 check `systemctl list-timers --all 'greenbutton*'` and
   `systemctl is-enabled greenbutton-enbridge.timer`. Keep only the Enbridge timer
   disabled during testing. Check for an active service before starting a manual run.
   Avoid rerunning [install.sh](../deploy/local/install.sh) for activation because it
   updates shared dependencies and can start both timers.
2. On the Windows desktop, follow the [visible trial instructions](../fetch_data/README.md#enbridge-testing).
   Use `--download-only` with a private output file and the proposed 90-day lookback.
   Run once and watch each step. On a login prompt or rate limit, stop and review.
3. Review the download locally before making any further requests.
   Check the Toronto dates, selected address, most recent closed bill, unadjusted m³
   and CAD against My Account. If 90 days is rejected, test the longest accepted
   range that includes a complete bill. Check whether boundary periods are truncated.
4. Parse the private export using HA's auto-detection offline. Confirm it resolves to
   `enbridge` and matches any existing HA account key. A missing account ID becomes
   `default`. Stop if this would split history or mix service addresses. Resolve
   missing bills, partial periods or mismatched totals before uploading.

### Gas interval investigation, 2026-12-13

The trial XML contains one `IntervalBlock` with one 31-day `IntervalReading` and
three `UsageSummary` entries. There is no next-page link. The [parser](../custom_components/canada_greenbutton/parser/enbridge.py)
kept the only interval, so lowering the seven-day threshold would recover nothing.
The export does not say why the two newer intervals are absent. The newest bill has
the same quality flag as the oldest, so quality alone cannot explain the omission.

Each summary has a nonzero `currentBillingPeriodOverAllConsumption` with unit 42
and multiplier −3. The first matches the interval exactly. All three match the
export's “Usage (unadjusted)” times the atmospheric factor to within 0.001 m³.
`overallConsumptionLastPeriod` is zero on all three. The older repository sample
also has a period total with no interval. Use the explicit total instead of guessing
from meter differences or recomputing rounded values.

The [Green Button gas metering specification](https://www.greenbuttonalliance.org/fb10)
identifies 42 as m³. The [ESPI schema](https://dev.greenbuttonalliance.org/espiusecase.html)
defines 167 as compensated m³ despite the export's “unadjusted” detail label.
Keep the fields distinct. The [quality codes](https://www.greenbuttonalliance.org/accuracy)
mark the middle summary as projected (12) and the outer two as billing quality (19).

Before the fix, replaying the file twice through the local parser, store and [statistics code](../custom_components/canada_greenbutton/statistics.py)
with a mock recorder preserved three bills and emitted only one gas point each time.
The card and last-bill sensor use billing details. The old Energy series used only
interval readings. This test used an empty store and made no changes to live HA.

**Implemented locally and tested offline, 2026-12-13**

- The parser keeps the period total, unit, multiplier, quality and exclusive coverage
  end separately from the bill details. It checks day counts and read dates when present.
- Each import rebuilds the small gas series from merged history, including bill-only
  imports. Meter readings take priority. Validated totals fill whole uncovered
  periods. A later billing-quality total can replace a projection. Replaying the
  projection cannot overwrite the corrected total.
- Partial coverage and conflicting periods log warnings. A flat sum with no reading
  replaces a superseded fallback when the next meter point starts later.
- Replaying the private export twice through the import service with simulated HA
  storage and recorder produced three points both times. Importing the earlier
  bill-only sample then updated all subsequent cumulative sums. No live import or
  schedule change was made.
- Older stored bills lack the new fields. Reimport their original XML to recover
  missing totals. Review the existing gas series before importing in HA.

## 3. Prove the import, then enable the timer

**HA deployment and saved-file import verified, 2026-12-13 at 16:30 Toronto time.**
The six changed Python files were backed up, deployed and verified by checksum.
Core restarted once with the gas fallback and the existing folder scan fix.
The saved 90-day export was transferred by SSH to the configured watch directory.
The watcher marked it imported. Both last-bill sensors matched, and the recorder
added exactly three gas points while preserving all four older points. All four
Alectra sensors were available after restart. No extra portal request was made.

**CT 102 preflight, 2026-12-13.** The Enbridge timer was enabled but inactive
with no previous trigger. It was disabled during testing. The existing HA destination
matched the live instance and returned 15 distinct Enbridge bills. Alectra's 09:25
run had exited successfully. The original files are in a root-only backup at
`/root/enbridge-before-6f4eu2eg` on the container. The two Enbridge scripts were
updated without running the shared installer. The Enbridge instance uses
`/etc/systemd/system/greenbutton@enbridge.service.d/90-headless.conf`.

**First headless attempt, 16:44 Toronto time.** Sign-in reached the optional
enrollment screen and the account notification. The service then timed out waiting
for Share My Data before requesting an export. There was no reported HTTP 429.
An offline reproduction showed that the old code could wait for a dashboard link
even when the form appeared directly after a delay. The exact live cause is unknown.
The fetcher now waits for either destination, allows the form to render before
using a dashboard link, and uses the visible trial's pacing. All 18 offline tests
passed, including both delayed-form cases. CT 102 passed a network-disabled
rehearsal with a delayed form. The upload log now identifies the filename from
HA's receipt without exposing private paths.

**Second headless attempt, 16:49 Toronto time.** The dashboard link was clicked,
but the address dropdown never appeared in the original tab. No export was
requested and no HTTP 429 was reported. A delayed form alone did not explain
the live failure. The next build uses the full Chromium browser headlessly and
can follow a same-origin Share My Data popup. It watches all tabs for HTTP 429
and reports fixed diagnostic categories on navigation timeouts. The 19 offline
tests passed, including a new-tab reproduction. CT 102 also passed a simulated
same-tab dashboard export with full Chromium.

**Third headless attempt, 16:55 Toronto time.** Full Chromium stayed in one tab
with one frame. The path was neither sign-in nor Share My Data. There were no
address controls or date fields. A dialog element existed, but this check did
not establish visibility. The page showed none of the tested rate limit, access
denied or verification phrases. No HTTP 429 was reported. The three service
runs made zero export requests and zero uploads. The timer remains disabled.
Subsequent offline tests distinguish hidden dialogs from visible ones without
logging page text. The updated version is on CT 102. All 19 tests passed.

**Timer check, 2026-12-13 about 17:10 Toronto time.** The installed Enbridge timer
matches the repository and is disabled and inactive. Only the Alectra timer is
scheduled. The headless drop-in, three credentials and the 90-day lookback are
set. The last service run is still the failed 16:55 attempt, so the timer stays off.

**Headed browser on a virtual display, 17:13 Toronto time.** `xauth` was installed
(`xvfb` was already present). The old drop-in is backed up in
`/root/enbridge-before-xvfb-20261213-171331`. It was replaced by
[90-xvfb.conf](../deploy/local/greenbutton@enbridge.service.d/90-xvfb.conf), which sets
`HEADLESS=0` and wraps the script in `xvfb-run`. The installer now installs both.
The offline rehearsal passed under Xvfb with the service's sandbox settings.

**Fourth service run, 17:14 Toronto time: passed.** Share My Data opened in about
10 seconds. Three bills and one usable interval. 63,020 bytes
were uploaded and marked `.imported` within one watcher cycle. HA logged no
warnings. The account still has 15 distinct bills and five readings. The gas
series still has seven points with the same cumulative total. Both last-bill
sensors are unchanged. This 90-day window repeats the 16:30 import,
so it also counts as the overlapping check.

**Timer enabled, 2026-12-13 about 17:25 Toronto time.** `greenbutton-enbridge.timer`
is enabled and active. It did not start a run immediately. The first scheduled run is
Mon 2026-12-14 10:00, after Alectra at 09:26. Start the seven-run follow-up from there.

The default account still has 15 distinct bills and five raw readings. The
seven recorder points kept the same cumulative total. Both last-bill sensors and all four
Alectra states matched the preflight. The Alectra script, timer, service
template, shared helpers and all non-Enbridge settings matched their originals.

Only after the visible checks pass, deploy the tested changes to `/opt/greenbutton/repo`.
In `/etc/greenbutton/fetch.env` set `ENBRIDGE_EMAIL`, `ENBRIDGE_PASSWORD`,
`ENBRIDGE_SERVICE_ADDRESS` and the tested lookback. Preserve Alectra and HA settings
and file permissions. Set `HEADLESS=1` specifically for the Enbridge service.

Run inside CT 102 with the normal [service](../deploy/local/greenbutton@.service).

```bash
systemctl start greenbutton@enbridge.service
journalctl -u greenbutton@enbridge.service -n 60 --no-pager
```

- [x] Confirm exit 0 and an uploaded path. Allow at least one 60-second watcher cycle
  for that file to become `enbridge_*.xml.imported`. Check HA logs if it remains
  pending or becomes `.failed`. An accepted upload only confirms the file was saved.
- [x] Compare **Enbridge last bill m³** and **Enbridge last bill amount** with the
  verified bill. If statistics are enabled and the export contains qualifying readings,
  check the gas series and HA logs separately. Statistics can fail after import.
- [x] Repeat with an overlapping window. Verify the account, bill count and cumulative
  gas total are stable for unchanged data. Only then enable the schedule.

```bash
systemctl enable --now greenbutton-enbridge.timer
systemctl list-timers --all 'greenbutton*'
```

## Follow-up and rollback

Check seven consecutive scheduled runs, including the next Alectra run. Compare the
journal with HA imports and record the newest bill end. Keep the first new bill as a
separate acceptance check, even if it arrives after the trial week. Once verified,
document the tested lookback in [deployment instructions](../deploy/local/README.md)
and align the Enbridge environment examples and script default.

If the wrong account, duplicate totals or repeated failures appear, run
`systemctl disable --now greenbutton-enbridge.timer`. Check for an already running
`greenbutton@enbridge.service` separately. Pausing the timer leaves previous imports
intact. Preserve history, diagnose the affected export and repeat the manual checks
before resuming. If HA is unreachable, use the journal because failure notifications
also depend on HA.
