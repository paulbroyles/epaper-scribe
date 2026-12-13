# Access Point tradeoffs and delivery verification

**Research date:** 2026-12-13
**Status:** Recommendation is to keep the Access Point. Every delivery-
verification surface we have found is AP-side infrastructure; direct Bluetooth
would trade an observable failure mode for an unobservable one. No change made
to the topology. This also records the first hard failure evidence on this
system.

Versions at the time: epaper_scribe 2.4.3, Home Assistant Core 2026.12.2,
Home Assistant OS 18.4, OpenEPaperLink HA integration 4.0.3, OpenEPaperLink AP
firmware BLE_ONLY_AP build 2.91 (sha 9dc5767).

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
- The OUI cannot be recovered from the OEPL tag ID. The AP builds that ID from
  the real BLE MAC plus two display-type bytes (`ble_filter.cpp`, Gicisky
  branch), but both our IDs carry `FFFF` padding exactly where the leading
  address octets would sit (`404B·FFFF·94200831`), so the vendor bytes are
  absent.

Options, in increasing order of risk:

1. **BLE scan — zero risk.** Read the tag's real 6-byte MAC and look up the
   OUI; Telink and Realtek hold distinct ranges. The HA host has an adapter
   (`hci0`, Realtek `0bda:b85b`), so its Bluetooth diagnostics list discovered
   devices with MACs and manufacturer data. If the host cannot hear the tags
   from where it sits, scan from a phone beside the placard instead.
2. **atc1441's Telink web flasher, connect-only.** It identifies the SoC over
   Bluetooth before writing anything. More decisive, but it opens a connection
   to the tag.
3. **Open the case and read the marking.** Definitive, and genuinely risky:
   community reports say flashing these needs opening and soldering, and would
   destroy the label in most cases.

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
should assert it is on rather than assume.

### 2. Payload inspection, which is the only colour check available

The stored `.raw` is the payload itself, so it can be decoded and compared
against what was rendered. Nothing else in the stack can do this:

- The image entity's preview is **render-side**. `async_image` returns the
  preview "until the tag reports rendering it, which is what makes a dry run
  visible" (`image.py`), so it shows what we drew, not what was sent.
- The per-tag image hash is **not readable**. There is no
  `extra_state_attributes` in `image.py` or `entity.py`; `tag.hash` is internal
  coordinator state. Its *change* is observable, because
  `_handle_coordinator_update` moves `_attr_image_last_updated` when
  `(tag.hash, preview)` changes — but that tuple includes the preview, so the
  timestamp fires twice per delivery and the two edges cannot be told apart
  from the state alone.

This matters specifically because the one unresolved bug on the ATC path,
[issue #327](https://github.com/OpenEPaperLink/Home_Assistant_Integration/issues/327),
is red rendering as black on Gicisky BWR panels, where "a dry run previews red,
but a real run previews black" — colour lost at send, not at layout. A
hash-based delivery check cannot catch that by construction: the hash would
change correctly while the panel showed the wrong colour. Colour needs its own
check, and only the AP's stored payload provides one.

### 3. Failure forensics

Orphaned `.pending` files are a persistent record of deliveries that were never
confirmed. See [Failure evidence](#failure-evidence) below.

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
| Delivery confirmation | `.pending` → `.raw` rename, on transfer-complete | tag-advertised image CRC, pushed in advertisements |
| Loss detection | orphaned `.pending` accumulates | `_async_check_image` fires when the tag blanks |
| Payload inspection (colour) | the stored `.raw` | none — no payload copy exists |
| Failure forensics | countable, per tag, from one HTTP call | none |
| Colour conversion | AP, with 1BPP/2BPP selection | moves to the HA side |
| Known defects | AP hangs, needs reboot; nightly restart | #327 red loss, closed unverified |
| Reversibility | — | flash is irreversible |

Direct Bluetooth genuinely wins on delivery confirmation: the tag itself
advertises an image CRC and the coordinator tracks what it sent, which is a
stronger signal than anything AP-side and needs no polling. The AP wins on
everything else.

**The AP is simultaneously our best instrumentation and a leading failure
source**, which is the real tension — the 14 orphans below are most plausibly
its own restarts. The resolution still favours keeping it: removing the AP
would trade a failure mode we can see and count for one we could not observe
at all, and it would do so on a path whose one open bug is a red bug on our
palette-exact panel. Keep the AP; make the provider own its liveness.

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

What is left is an upload that was queued and then lost without either delivery
or dequeue running. The leading explanation is an AP restart with items still
queued — the nightly 03:56 reboot (new since September, presumably a mitigation
for the old panic loop), plus unplanned ones. The duplicate fits: the same
artwork pushed twice, lost twice.

Not established: the filenames use `millis() % 1000000`, which resets each
reboot, so these cannot be dated and may span one day or many. Whether the boot
path sweeps leftovers has not been checked.

The raw counts are not rates. The art placard takes roughly 30 uploads a day
against the 2.9" panel's ~1, so zero orphans on the latter is weak evidence of
anything. Conversely a single miss on a once-a-day tag leaves a full day of
wrong content on the wall, which is why it is conspicuous to a human and
invisible in a success-only log.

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

- **Keep the AP, and make AP liveness the provider's job.** It is the third
  failure class, which no per-tag retry addresses, and it is the one the
  orphans point at.
- **One HTTP call gives three primitives.** From `/edit?list=/current/`:
  `.pending` present means not yet confirmed (in flight or stranded); `.raw`
  changed means confirmed, with the payload available to inspect; orphans
  accumulating means deliveries lost, countable per tag. None of it needs an
  integration API, which is why it survived the 2.8 → 4.x jump untouched.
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
  retries into it.

## Open questions

1. Does the boot path sweep leftover `.pending` files, or do they accumulate
   indefinitely? Settles whether the orphan count is a daily or lifetime
   figure.
2. Can orphans be dated? The `millis()`-derived names reset each reboot.
3. Is the 4.2"'s radio Telink or Realtek? Gates any flashing, and is cheap to
   answer with a BLE scan.
4. Does #327 still occur on 4.x? Closed as "should be fixed in v4" with no
   commit, no PR and no confirmation from the reporter. The post-upgrade art
   delivery carrying red is a negative result on stock firmware, but the bug is
   specific to ATC-flashed tags, so it stays untested where it matters.
5. Do 1BPP transfers fail systematically? The only duplicated image among the
   orphans is also the only single-plane one. With n=14 that is likely
   coincidence, and 1BPP is legitimate, but it is the signature such a fault
   would leave. One deliberate red-free push to the art placard would settle it.

## Sources

- OpenEPaperLink AP firmware, `ESP32_AP-Flasher/src/`: `newproto.cpp`
  (pending/raw lifecycle, MD5 dedupe, queue cleanup), `contentmanager.cpp`
  (`hasRed`, 1BPP/2BPP selection), `ble_filter.cpp` (Gicisky advertisement
  matching, tag ID construction), `web.cpp`
- OpenEPaperLink HA integration 4.0.3: `config_flow.py`, `update.py`,
  `image.py`, `entity.py`, `services.py`, `atc_coordinator.py`, `sensor.py`
- AP endpoints on this network: `/get_db`, `/tagtypes/<hex>.json`,
  `/edit?list=/current/`, `/edit?download=/current/<name>`, `/sysinfo`
- [Issue #327](https://github.com/OpenEPaperLink/Home_Assistant_Integration/issues/327)
- [4.0.0 release notes](https://github.com/OpenEPaperLink/Home_Assistant_Integration/releases/tag/4.0.0)
  and 4.0.1 (refresh_type default removed)
- [atc1441/ATC_GICISKY_ESL](https://github.com/atc1441/ATC_GICISKY_ESL)
- [Home Assistant community thread on Gicisky BLE ESLs](https://community.home-assistant.io/t/support-for-gicisky-e-ink-ble-esl-labels/778693)
- Measurements on the live system contributed by a parallel session working on
  the art placard: upload-to-confirm timing, post-upgrade entity inventory,
  and the single-plane file sizes.
