# Access Point tradeoffs and delivery verification

**Research date:** 2026-12-13
**Status:** Recommendation is to keep the Access Point. Every delivery-
verification surface we have found is AP-side infrastructure; direct Bluetooth
would trade an observable failure mode for an unobservable one. No change made
to the topology.

This also records the first hard failure evidence on this system, and — after
an incident was caught live the same evening — identifies the dominant failure
class as an **AP firmware BLE-task wedge** that is already fixed upstream. See
[The BLE-task wedge](#the-ble-task-wedge). An AP firmware update is pending as
a result.

Versions at the time: epaper_scribe 2.4.3, Home Assistant Core 2026.12.2,
Home Assistant OS 18.4, OpenEPaperLink HA integration 4.0.3, OpenEPaperLink AP
firmware BLE_ONLY_AP build 2.91 (sha 9dc5767) — four releases behind, and the
wedge below is fixed in 2.96.

Companion to
[2026-09-16 E-ink refresh behavior and Gicisky custom firmware](2026-09-16-eink-refresh-and-gicisky-firmware.md),
which deferred flashing custom firmware. That decision is reinforced here for a
new reason: flashing is also the step that would cost us the verification
surfaces below.

## Questions

1. Does OpenEPaperLink 4's support for talking to Bluetooth tags directly,
   without an AP, apply to our tags?
2. If the AP were removed, what would be lost? The AP has been a recurring
   source of trouble, so simplifying is attractive on its own terms.
3. How can a shared placard-delivery provider detect whether a tag actually
   updated, and tell a failed delivery apart from one that was correctly
   skipped?

Context: both placards (this component's 2.9" panel and the art placard's
4.2") push through the same AP, deliveries sometimes silently fail, and the
plan is one shared owner for placard communication that verifies delivery,
schedules retries, and handles AP recovery.

## Answer to question 1: not as our tags are now

OEPL 4's Bluetooth path matches only tags already running ATC firmware. Three
conditions must all hold, in `config_flow.py`'s `async_step_bluetooth`
("Handle a tag running ATC firmware seen over Bluetooth"):

- manufacturer data under ID 4919 (0x1337), per the `bluetooth` matcher in
  the integration manifest
- that data parses as ATC advertising data
- the device name matches the ATC naming pattern

Anything else aborts as `not_supported`. Our tags run stock Gicisky firmware
and advertise 7 bytes of manufacturer data beginning `0x53 0x50`
(`ble_filter.cpp:162`), so they are not discovered at all.

Two further gates behind that:

**OEPL 4 does not convert stock tags to ATC.** `ATCFirmwareUpdate` in
`update.py` is "the firmware of a tag running ATC firmware" and is only
created for entries already added over Bluetooth. It updates ATC to newer ATC.
The initial flash is still the external Telink web-OTA procedure described in
the September document, with its unchanged risks: no route back to stock, and
a soft-brick needing SWS soldering.

**The radio chip gates it, and ours is only half known.** ATC publishes a
firmware image for Telink tags only; Realtek ones run a separate
`ATC_RTL_BLE_OEPL` and get no update entity at all — that was the 4.0.3
bugfix. The 2.9" is confirmed Telink (September document). The 4.2" is
unconfirmed, and atc1441's Gicisky notes say the Telink flasher applies "for
newer models with TLSR SoC", implying older generations are not Telink.

### Determining the 4.2"'s chip

Neither the AP nor the integration can tell us.

- The AP's tag-type definition (`/tagtypes/B5.json`) names only the panel,
  "Gicisky BLE EPD BWR 4.2"".
- OEPL only knows a chip after flashing: `device.chip` comes from
  `py-atc-ble-oepl` and exists solely for ATC entries.
- **There is no OUI to look up.** The OEPL tag ID is a 2-byte display-type
  prefix followed by the tag's 6-byte BLE address, and the `FFFF` in
  `404B·FFFF·94200831` is part of the address itself, not padding — an earlier
  reading of this document had that wrong. HA's `bluetooth.remote_scanners`
  cache shows the 2.9" advertising from `FF:FF:92:99:33:42` as
  `NEMR92993342`. The top two bits of the leading octet are set, which makes it
  a **random static address**, and those are not vendor-derived. A phone scan
  would return the same `FF:FF` address, so it cannot identify the chip either.
- **The advertisement's manufacturer payload is display metadata, not
  silicon.** The 2.9" sends company ID `0x5053` with `33 1e 81 01 40`. Decoding
  it against `ble_filter.cpp`, which takes `src[6] = manuData[2]` and
  `src[7] = manuData[6]`, reproduces `giciType` `0x4033` exactly — matching the
  tag ID prefix, and yielding `availColors = 1` (BWR) and the no-compression
  flag. Bytes 4–5 are `0x8101` = 33025, matching `get_db`'s `ver` field. So the
  payload carries panel type and firmware version, with nothing about the radio.

Remote avenues are therefore exhausted. What remains:

1. **Open the case and read the chip marking.** Now the only way to settle it.
   Genuinely risky: community reports say flashing these needs opening and
   soldering, and would destroy the label in most cases.
2. **atc1441's Telink web flasher, connect-only**, which identifies the SoC
   over Bluetooth before writing anything — but it must connect to the tag, and
   the 4.2" is currently out of range of any scanner HA can see.

Given the ATC path is deferred twice over — once for the red-buffer limitation
and again for the verification surfaces below — this is not worth opening a
working placard for until something changes.

## Answer to question 2: four verification surfaces, all AP-side

### 1. Delivery confirmation, written only on transfer-complete

`/current/<MAC>.raw` is not written when an upload arrives. The AP uses a
two-stage lifecycle, visible in the filenames:

```
upload received            ->  /current/<MAC>_<millis>.pending
tag reports xfer complete  ->  renamed to /current/<MAC>.raw
```

The rename lives inside the transfer-complete handler in `newproto.cpp`, the
same function that emits the `reports xfer complete` log line. So the `.raw`
file reflects what the tag **acknowledged receiving**, making it an end-to-end
signal rather than a record of what the AP intended to send.

Measured separation between the two stages on a live art delivery: upload
logged at 17:03:59, tag `updatelast` at 17:04:29, `updatecount` 1698 → 1699.
About 30 s, roughly a check-in interval.

Because the state is encoded in the filename, no timestamp is needed — which
matters, since `/edit?list=` returns only type, name and size.

Two conditions: the rename is gated on the AP's `config.preview` option being
enabled, and skipped for `DATATYPE_FW_UPDATE` and `DATATYPE_NOUPDATE`. If
preview is ever turned off the signal disappears silently, so a provider
should assert it is on rather than assume. (Checked after the 2.91 → 3.01
firmware update: both `.raw` files still present at the expected sizes, so
preview survived it.)

### 1a. The delivered payload's hash, served by the AP

`/get_db?mac=<MAC>` returns a `hash` field holding the **first 8 bytes of the
MD5 of the delivered payload**, zero-padded to 16. Verified on both tags
against freshly downloaded `.raw` files on firmware 3.01:

| Tag | `hash` field | `md5(.raw)` |
|---|---|---|
| 404BFFFF94200831 | `575954fb7c639b40`… | `575954fb7c639b40`​`1cf64927e05f3584` |
| 4033FFFF92993342 | `e2f7e9c888a023da`… | `e2f7e9c888a023da`​`4189f916475de692` |

This is the better primitive for delivery confirmation, for three reasons.

1. **It is cheap.** One small JSON response instead of downloading 9–30 KB.
   Compute the MD5 once at render time and compare 8 bytes. The `.raw`
   download is then only needed for the colour check, not the delivery check.
2. **It predicts dedupe instead of being surprised by it.** `prepareDataAvail`
   does `memcmp(md5bytes, taginfo->md5, 8)` before logging "new image is the
   same as current image. not updating tag." — the same 8 bytes. So a provider
   can know in advance that a payload will be skipped, and treat that as
   success rather than as a delivery that never appeared. This closes the
   success-versus-silent-failure ambiguity that otherwise makes retries
   guesswork, and it resolves the "no `.pending` ever appeared" case, where the
   dedupe happens before the upload is queued at all.
3. **It is independent of the filename lifecycle**, so the two corroborate each
   other: the hash says what the tag holds, the filenames say what is in flight
   or stranded.

### 2. Payload inspection, which is the only colour check available

The stored `.raw` is the payload itself, so it can be decoded and compared
against what was rendered. Nothing else in the stack can do this:

- The image entity's preview is **render-side**. `async_image` returns the
  preview "until the tag reports rendering it, which is what makes a dry run
  visible" (`image.py`), so it shows what we drew, not what was sent.
- The per-tag image hash is not readable **from Home Assistant**. There is no
  `extra_state_attributes` in `image.py` or `entity.py`; `tag.hash` is internal
  coordinator state. Its *change* is observable, because
  `_handle_coordinator_update` moves `_attr_image_last_updated` when
  `(tag.hash, preview)` changes — but that tuple includes the preview, so the
  timestamp fires twice per delivery and the two edges cannot be told apart
  from the state alone. **The AP serves the hash directly, however** — see
  below — so this is a limitation of the integration, not of the system.

This matters specifically because the one unresolved bug on the ATC path,
[issue #327](https://github.com/OpenEPaperLink/Home_Assistant_Integration/issues/327),
is red rendering as black on Gicisky BWR panels, where "a dry run previews red,
but a real run previews black" — colour lost at send, not at layout. A
hash-based delivery check cannot catch that by construction: the hash would
change correctly while the panel showed the wrong colour. Colour needs its own
check, and only the AP's stored payload provides one.

### 3. Failure forensics

Orphaned `.pending` files are a record of deliveries that were never confirmed.
See [Failure evidence](#failure-evidence) below. The record only survives
within one reboot cycle: a reboot sweeps them, so the evidence is erased every
morning at 03:56.

### 4. Colour conversion and plane selection

The AP decides whether an image contains red and picks the wire format
accordingly, in `contentmanager.cpp`:

```c
imageParams.hasRed = false;
imageParams.dataType = DATATYPE_IMG_RAW_1BPP;   // default
...
} else if (imageParams.hasRed) {
    imageParams.dataType = DATATYPE_IMG_RAW_2BPP;
}
```

Removing the AP moves this into `py-oepl` / `odl-renderer` on the HA side —
changing the pipeline our palette-exactness currently depends on.

## The tradeoff

| | AP + stock firmware | Direct Bluetooth (ATC) |
|---|---|---|
| Delivery confirmation | delivered payload's MD5-8 from `/get_db`, plus the `.pending` → `.raw` rename on transfer-complete | tag-advertised image CRC, pushed in advertisements |
| Loss detection | orphaned `.pending` accumulates | `_async_check_image` fires when the tag blanks |
| Payload inspection (colour) | the stored `.raw` | none — no payload copy exists |
| Failure forensics | countable, per tag, from one HTTP call | none |
| Colour conversion | AP, with 1BPP/2BPP selection | moves to the HA side |
| Known defects | BLE-task wedge on 2.91, fixed in 2.96 with a self-heal; nightly restart | #327 red loss, closed unverified |
| Reversibility | firmware updates both ways | flash is irreversible |

Direct Bluetooth genuinely wins on delivery confirmation: the tag itself
advertises an image CRC and the coordinator tracks what it sent, which is a
stronger signal than anything AP-side and needs no polling. The AP wins on
everything else.

**The AP is simultaneously our best instrumentation and our leading failure
source**, which is the real tension. But the failure source turns out to be a
known firmware bug four releases behind, fixed upstream with a watchdog, rather
than anything inherent to the topology — while the instrumentation is inherent
to it. That asymmetry settles the question: keep the AP, update its firmware,
and make the provider own its liveness. Removing it would trade a failure mode
we can see and count for one we could not observe at all, on a path whose one
open bug is a red bug on our palette-exact panel.

## Failure evidence

First hard evidence of delivery failure on this system. The AP log records only
successes, with no failure lines at all — but the filesystem keeps the
failures.

`/edit?list=/current/` on 2026-12-13 returned 2 `.raw` files and **14
`.pending` files, all for the art placard (404BFFFF94200831), none for the
2.9" panel**. Fingerprinting every one: 13 distinct images across 14 files,
none matching the currently delivered `.raw`, one image appearing twice.

Supersession does not explain them. `newproto.cpp:1411` deletes the still-queued
items' `.pending` files when a new plain image is queued for a tag ("showing an
outdated image first is pointless"), and `dequeueAllItems` does the same. A
shuffle overtaking a queued image cleans up after itself, so an orphan is not a
superseded upload.

**Reboots sweep `.pending` files.** Measured across a user-triggered reboot the
same evening: 15 pending files went to 0, including all 14 above. So a restart
is the *cleanup*, not the cause — the opposite of what was first assumed here.

That re-dates the orphans rather than leaving them undated. A nightly reboot had
swept the directory at 03:56 that morning, so all 14 accumulated in the roughly
13.5 hours since, against about 23 uploads logged that day. A failure rate on
that order is far worse than "14 files of unknown age" suggested.

It also explains why this was invisible rather than merely unnoticed: the log
records only successes **and** the nightly reboot erases the filesystem evidence
every morning. The failures are only visible by looking between 03:56 and the
next morning, which is what happened here by chance.

The raw counts are still not rates. The art placard takes roughly 30 uploads a
day against the 2.9" panel's ~1, so it is simply the only tag with enough push
volume to usually have something queued when contact drops — which is why all 14
orphans were on it and none on the calendar panel. Conversely a single miss on a
once-a-day tag leaves a full day of wrong content on the wall, which is why it is
conspicuous to a human and invisible in a success-only log.

## The BLE-task wedge

An incident was caught live on 2026-12-13, 17:21–17:43, and its signature
identifies the dominant failure class.

- The AP was **fully healthy over WiFi**: HTTP 200, accepted uploads, logged
  every one as `http imageUpload`.
- It was **deaf to both tags simultaneously**. Both `lastseen` values froze at
  the same instant, 17:21:39.
- Good last-contact RSSI and LQI, no reboot, no panic in the log.
- Every queued delivery stranded as `.pending` — 3 in the 22 minutes observed.
- Recovery required an AP reboot; the tags re-associated about 40 s later.

Decisively, the calendar tag had `pending = 0` — nothing queued, no single-plane
payload anywhere near it — and was equally deaf. The fault is therefore neither
payload-shaped nor tag-specific.

**Probable root cause: AP firmware, and it is already fixed upstream.** The
2.96 release notes describe this exact fault, verbatim:

> **The BLE task could stop for good** after a failed write or service search,
> while images kept queueing (#622). Every BLE step now has a timeout, and if
> the task still hangs for 10 minutes, the AP logs it and reboots.

On a `BLE_ONLY_AP` build the BLE task *is* the tag path, so a wedged task means
total deafness with the web interface still healthy — exactly the observed
signature. The absent self-heal explains why the outage ran 22 minutes with no
recovery; 2.91 has no such watchdog.

The same release fixes two further causes of stranded BLE images:

> BLE images were dropped before they were sent, because the AP also announced
> them to the 802.15.4 radio, which then timed them out (#622).

> An unreachable display no longer stays pending forever: the upload is given up
> after 5 tries.

So at least three distinct mechanisms producing orphaned `.pending` files on
2.91 are addressed in 2.96. The AP is being updated from 2.91 to 3.01
(2026-11-26, latest), over the air from its own update page. One caveat from the
2.95 notes: a corrected timezone may need re-selecting, and no release note
promises other settings survive. 3.00's radio-protocol v2 work targets C6/H2
hardware and is largely irrelevant to a BLE-only build.

**Do not design the provider assuming the wedge is gone** — but once on 2.96 or
later, do assume a self-healing AP, which changes the provider's job from
"detect and reboot" to "detect, and reboot only if the AP's own watchdog has not
acted within its 10-minute window".

### Detection rule

The two failure classes need different responses, and are cheap to tell apart by
comparing `lastseen` across all tags:

```
ALL tags simultaneously stale  ->  AP wedge   ->  reboot the AP
ONE tag stale                  ->  tag issue  ->  retry that tag
```

A per-tag retry loop is useless against the wedge: it would have retried into a
deaf AP for 22 minutes. The "third failure class that no per-tag retry fixes" is
not an edge case on this system — on the evidence so far it is the main one.
**AP liveness should therefore be built before per-tag retry**, which inverts
the natural build order.

## The `.raw` format, and the colour canary contract

Verified by decoding the live file and matching it against a local render,
pixel for pixel.

**Layout.** Two 1-bit planes, not a 2-bit colour index. Plane 1 is ink
(a set bit is black), plane 2 is the red mask.

**Geometry is per tag type, and declared by the AP.** `/tagtypes/<hex>.json`
gives width, height, `bpp` and `rotatebuffer`:

| | 2.9" (0xB3) | 4.2" (0xB5) |
|---|---|---|
| Resolution | 296×128 | 400×300 |
| `rotatebuffer` | 1 | 0 |
| Stored as | 128 wide × 296 tall, MSB-first | 400×300, unrotated |
| Landscape transform | rotate 270° (CCW) | none |

A provider should read this from the AP rather than hard-coding it.

**The length is semantic, and must be branched on.** A red-free render is
stored as a single plane, by design, per the `contentmanager.cpp` excerpt
above — `DATATYPE_IMG_RAW_1BPP` is a first-class protocol type, spanning
`_1BPP` to `_4BPP` in `isImageDataType`. So:

```
len == 2 * W*H/8  ->  2BPP; red = popcount(plane 2)
len == 1 * W*H/8  ->  1BPP; red = 0 BY DECLARATION, the AP found no red
otherwise          ->  malformed; do not interpret as a colour result
```

Without that branch a truncated payload silently reports red = 0 and is
indistinguishable from a legitimate red-free render. Reading
`bytes[len/2 : len]` unconditionally is wrong, and produced two bogus figures
during this investigation before it was caught on real data.

For the palette-exact calendar panels the single-plane case is not an
ambiguous zero but the alarm itself: a 1BPP `.raw` where red is expected means
total red loss upstream of the tag, which is the #327 signature, affirmatively
rather than by inference.

**Known-good readings.** Saints panel, Advent: 9472 bytes = 2 × 4736, ink 8438,
red 383 — byte-identical before and after the Core and OEPL upgrades, and
matching a local render of the Advent flame pixel for pixel. Art placard on a
post-upgrade delivery: 30000 = 2 × 15000, ink 10367, red 1860, confirming
colour is carried through 4.0.3 and giving a negative result for #327 on live
hardware.

**Expectations must travel with the payload.** A lookup table of per-season red
counts does not work, on either placard. Some museum placard renders carry no
accent colour at all, so zero red is legitimate there. And on the calendar
panels a dithered saint portrait emits red freely: the same Advent panel reads
383 without a portrait and 9674 with one. Region-restricting to the season
glyph's bounding box does not rescue it either — the portrait variant lays the
panel out differently, giving 114 rather than 383. So whoever renders must
record the expectation and hand it over with the payload; the delivery layer
compares and knows nothing about panels, seasons or portraits.

Where the renderer owns the bitmap, as epaper_scribe does, it can record the
full red *mask* rather than a population count, making the check exact rather
than statistical. A renderer that returns a payload rather than an image, as
the art manager does, can only supply a count. Count is therefore the contract
at the interface, with mask comparison as an optional stronger check.

## What OEPL 4.0.3 exposes

Confirmed present, as `sensor.<lowercase_mac>_<key>`: `update_count`,
`pending_updates`, `last_seen`, `next_checkin`, `content_mode`, `rssi` (now in
dBm), `lqi`.

Confirmed removed: `runtime`, `boot_count`, `checkin_count`, `block_requests`,
and the AP's `system_time`. Any detection built on AP log-string scraping or
those sensors is a dead end; rendering moved out to `odl-renderer` and
`SIGNAL_TAG_IMAGE_UPDATE` is gone, replaced by `SIGNAL_TAG_INTERACTION`
(per-entry, per-MAC) and `SIGNAL_ENTRIES_CHANGED`.

The dedupe ambiguity remains the reason naive retries cannot work: the AP
compares MD5 and logs "new image is the same as current image. not updating
tag." (`newproto.cpp`), so "the tag did not change" means either *succeeded,
nothing to do* or *failed silently*. Sending a byte-identical payload should be
treated as success.

## Implications for the shared provider

- **Build AP liveness first, before per-tag retry.** The wedge is the dominant
  failure class on the evidence so far, not a long-tail case, and per-tag retry
  is inert against it. Distinguish the two by comparing `lastseen` across all
  tags, per [the detection rule](#detection-rule).
- **The provider must record what it queued.** It cannot age an orphan from the
  filesystem: reboots sweep `.pending`, and the filenames use `millis()`, which
  resets each boot. Delivery state has to be held by the provider, with the AP
  filesystem as corroboration rather than as the system of record.
- **Confirm delivery by hash, inspect colour by payload.** `/get_db?mac=<MAC>`
  gives the delivered payload's MD5-8 in one small response; compare it against
  an MD5 computed at render time. Download the `.raw` only when the colour
  check is wanted. And `/edit?list=/current/` gives the in-flight picture:
  `.pending` present means not yet confirmed, orphans accumulating means
  deliveries lost. None of it needs an integration API, which is why it
  survived the 2.8 → 4.x jump untouched.
- **A payload whose hash already matches will be skipped, and that is
  success.** Checking this before sending avoids both a pointless upload and a
  retry loop chasing a delivery that was correctly never made.
- **Payload-opaque interface.** The art placard's unit of delivery is a
  `drawcustom` payload containing a QR code built from a manager URL, with no
  bitmap anywhere, so the interface is `(target, payload, options,
  expectation)` rather than anything image-typed.
- **Retry backoff needs a refresh budget, not a timer.** Manufacturer guidance
  from the September document: at least 180 s between updates, a full refresh
  after every 5 partials, and three-colour panels refreshed at least daily. A
  tight retry loop on the frequently-updated 2.9" panel is both futile and bad
  for the hardware. The budget must also be able to override a caller's
  `refresh_type`, since the art blueprint exposes it as a user input and can
  select Partial every time.
- **Known outage window.** The AP's nightly 03:56 reboot kills in-flight
  deliveries. Model it as a known outage, not a failure, and do not schedule
  retries into it. Note it plays two roles: it strands whatever is in flight,
  and it sweeps the evidence of everything stranded since the last one. On
  2.96+ the self-heal watchdog adds further unscheduled reboots with the same
  two effects.

## Open questions

1. ~~Does the boot path sweep leftover `.pending` files?~~ **Answered: yes.**
   15 → 0 across a reboot. The orphan count is therefore a figure for the
   period since the last reboot, not a lifetime total.
2. ~~Can orphans be dated?~~ **Answered, with a caveat.** Not individually —
   the `millis()`-derived names reset each boot — but collectively they are
   bounded by the preceding reboot, which dated the 14 to a single 13.5-hour
   window.
3. Does the wedge recur on 3.01? The firmware update is the first test. If it
   does, the provider's AP liveness work carries the whole load; if it does
   not, the remaining question is only how often the self-heal watchdog fires.
4. Is the 4.2"'s radio Telink or Realtek? Gates any flashing. **Not remotely
   answerable**: the tags use random static BLE addresses with no OUI, and the
   advertisement's manufacturer payload carries only panel type and firmware
   version. Only opening the case would settle it, which is not worth doing to
   a working placard while the ATC path stays deferred.
5. Does #327 still occur on 4.x? Closed as "should be fixed in v4" with no
   commit, no PR and no confirmation from the reporter. The post-upgrade art
   delivery carrying red is a negative result on stock firmware, but the bug is
   specific to ATC-flashed tags, so it stays untested where it matters.
6. ~~Do 1BPP transfers fail systematically?~~ **Answered: no, tested.** Re-run
   on 3.01 against the art placard with a black-and-white-only payload: it
   landed as a 15000-byte `.pending`, was renamed to `.raw` at 15000 B within
   about 20 s, `pending` went 1 → 0, `updatecount` 1701 → 1702, and the panel
   showed the test pattern correctly. A single-plane payload transfers exactly
   as a two-plane one does. The duplicate among the 14 orphans also being the
   only 1BPP image was coincidence. (The earlier attempt on 2.91 neither
   cleared nor convicted 1BPP: the tag stopped checking in 42 s before the
   push, and the recovery reboot swept the pending item.)

   One consequence for the canary: after that test the art tag's live `.raw`
   was genuinely 15000 bytes, so reading plane 2 unconditionally would have
   read past the end of real data on a healthy, correct delivery. The length
   branch is required, not defensive.

## Sources

- OpenEPaperLink AP firmware, `ESP32_AP-Flasher/src/`: `newproto.cpp`
  (pending/raw lifecycle, MD5 dedupe, queue cleanup), `contentmanager.cpp`
  (`hasRed`, 1BPP/2BPP selection), `ble_filter.cpp` (Gicisky advertisement
  matching, tag ID construction), `web.cpp`
- OpenEPaperLink HA integration 4.0.3: `config_flow.py`, `update.py`,
  `image.py`, `entity.py`, `services.py`, `atc_coordinator.py`, `sensor.py`
- AP endpoints on this network: `/get_db` (including its `hash` field),
  `/tagtypes/<hex>.json`,
  `/edit?list=/current/`, `/edit?download=/current/<name>`, `/sysinfo`
- [AP firmware 2.96 release notes](https://github.com/OpenEPaperLink/OpenEPaperLink/releases/tag/2.96)
  (BLE task wedge, the 10-minute self-heal, the 802.15.4 announce bug and the
  5-try limit, all under issue #622), and
  [3.01](https://github.com/OpenEPaperLink/OpenEPaperLink/releases/tag/3.01)
- [Issue #327](https://github.com/OpenEPaperLink/Home_Assistant_Integration/issues/327)
- [4.0.0 release notes](https://github.com/OpenEPaperLink/Home_Assistant_Integration/releases/tag/4.0.0)
  and 4.0.1 (refresh_type default removed)
- [atc1441/ATC_GICISKY_ESL](https://github.com/atc1441/ATC_GICISKY_ESL)
- [Home Assistant community thread on Gicisky BLE ESLs](https://community.home-assistant.io/t/support-for-gicisky-e-ink-ble-esl-labels/778693)
- HA's `bluetooth.remote_scanners` cache, for the 2.9" tag's advertised address,
  name and manufacturer payload
- Measurements on the live system contributed by a parallel session working on
  the art placard: upload-to-confirm timing (~30 s against a nominal 60 s
  check-in), the post-upgrade entity inventory, the single-plane file sizes,
  the 17:21–17:43 wedge incident, the reboot-sweep measurement, the 1BPP
  delivery test, and the Bluetooth scanner cache read.
