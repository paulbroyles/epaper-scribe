"""Delivery engine: one owner for pushing to the placards.

Responsibilities, in the order they matter:

  1. Deliver a Composition to a tag.
  2. Confirm it actually landed, rather than assume the service call succeeding
     means the panel changed.
  3. Retry when it did not, within a budget.
  4. Check the Access Point's liveness *before* retrying a tag, because a
     wedged AP fails every tag and no amount of per-tag retrying fixes it.
  5. Where the composition can say what it should look like, check the colours
     that actually landed, not just that something did.

The confirmation signature is a changed image hash **and** ``pending == 0``,
which is what py-oepl's own ``upload_image(wait=True)`` waits for: a changed
hash on its own can still be mid-transfer. We read both from the
OpenEPaperLink coordinator's live tag data, which its WebSocket keeps current,
so verification costs no HTTP request to the AP and needs no host or
credentials of ours.

Deliveries are owned by this engine, not by the automation that asked for one.
An automation using ``mode: restart`` cancels its own running actions, which
would otherwise cancel an awaited retry loop part-way through — between a
baseline read and its verification, or during an AP reboot. Instead, each
delivery runs as a background task and a newer delivery for the same tag
supersedes the older one at a safe point. Latest content wins, and two pushes
never race for one panel.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from aiohttp import ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .composition import OEPL_DOMAIN, Composition, TagGeometry

_LOGGER = logging.getLogger(__name__)

EVENT_DELIVERY = "epaper_scribe_delivery"

#: How often to look at the coordinator's tag state while waiting. The data is
#: already in memory and push-updated, so this is a cheap in-process read.
POLL_INTERVAL = 2.0

#: How long a tag may sit with work pending before we treat the AP's BLE task
#: as wedged. Deliberately longer than the firmware's own 10-minute self-reboot
#: (AP 2.96+), so we let the AP recover itself first and only step in when it
#: has not.
WEDGE_AFTER = 12 * 60

#: Fraction by which the delivered red-pixel count may differ from the intended
#: one before it is reported as a colour mismatch. The upload is JPEG-encoded
#: for the AP's decoder, so hard colour edges jitter by a little; a regression
#: of the kind where red renders as black does not jitter, it collapses.
COLOUR_TOLERANCE = 0.25


class DeliveryError(Exception):
    """Raised when a delivery cannot even be submitted."""


@dataclass
class DeliveryRequest:
    """One request to put a composition on a tag."""

    device_id: str
    composition: Composition
    source: str = "unknown"
    verify: bool = True
    timeout: float = 120.0
    max_attempts: int = 3


@dataclass
class DeliveryResult:
    """What happened. Fired as an event and kept as the tag's last result."""

    delivery_id: str
    device_id: str
    source: str
    delivered: bool = False
    attempts: int = 0
    reason: str = "pending"
    hash_before: str | None = None
    hash_after: str | None = None
    elapsed: float = 0.0
    ap_rebooted: bool = False
    colour_ok: bool | None = None
    intended_red: int | None = None
    delivered_red: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class DeliveryManager:
    """Owns every in-flight delivery, one at a time per tag."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._tasks: dict[str, asyncio.Task] = {}
        self._in_flight: dict[str, str] = {}
        self._results: dict[str, DeliveryResult] = {}
        self._ap_reboot_lock = asyncio.Lock()
        self._counter = 0

    # ---- public API -------------------------------------------------

    @property
    def results(self) -> dict[str, DeliveryResult]:
        """Last delivery result per device_id, for sensors and diagnostics."""
        return self._results

    def async_submit(self, request: DeliveryRequest) -> dict[str, Any]:
        """Start a delivery, superseding any in flight for the same tag."""
        superseded = None
        prior = self._tasks.get(request.device_id)
        if prior is not None and not prior.done():
            superseded = self._in_flight.get(request.device_id)
            prior.cancel()

        self._counter += 1
        delivery_id = f"{request.source}-{self._counter}"
        self._in_flight[request.device_id] = delivery_id

        self._tasks[request.device_id] = self.hass.async_create_background_task(
            self._async_run(request, delivery_id),
            name=f"epaper_scribe deliver {request.device_id}",
        )
        if superseded:
            _LOGGER.debug("Delivery %s supersedes %s", delivery_id, superseded)
        return {
            "accepted": True,
            "delivery_id": delivery_id,
            "superseded": superseded,
        }

    async def async_deliver(self, request: DeliveryRequest) -> dict[str, Any]:
        """Submit and wait for the real outcome.

        For callers that genuinely want the answer rather than the handoff —
        Developer Tools, and tests. The task is still owned by the manager and
        shielded, so awaiting it here and being cancelled does not abandon a
        delivery half-done; it only stops this caller waiting for it.
        """
        submitted = self.async_submit(request)
        task = self._tasks.get(request.device_id)
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise

        result = self._results.get(request.device_id)
        if result is not None and result.delivery_id == submitted["delivery_id"]:
            return result.as_dict()
        return {**submitted, "reason": "superseded"}

    async def async_shutdown(self) -> None:
        """Cancel everything in flight; called when the integration unloads."""
        for task in self._tasks.values():
            if not task.done():
                task.cancel()
        self._tasks.clear()

    # ---- the delivery itself ----------------------------------------

    async def _async_run(self, request: DeliveryRequest, delivery_id: str) -> None:
        started = time.monotonic()
        result = DeliveryResult(
            delivery_id=delivery_id,
            device_id=request.device_id,
            source=request.source,
        )
        try:
            coordinator, mac = self._resolve(request.device_id)
            geometry = await self._async_geometry(coordinator, mac)
            intended = (
                await request.composition.async_intended_image(self.hass, geometry)
                if geometry is not None
                else None
            )
            result.intended_red = _count_red(intended)

            for attempt in range(1, request.max_attempts + 1):
                result.attempts = attempt
                try:
                    # Shielded so that a superseding delivery cancels us
                    # between attempts, never part-way through one.
                    landed, intended = await asyncio.shield(
                        self._async_attempt(
                            request, coordinator, mac, result, intended
                        )
                    )
                except asyncio.CancelledError:
                    result.reason = "superseded"
                    raise

                if landed:
                    result.delivered = True
                    if intended is not None:
                        await self._async_check_colour(
                            coordinator, mac, geometry, intended, result
                        )
                    break

                # "Nothing changed and nothing is queued" is either the AP
                # skipping content identical to what the tag already shows, or
                # a push that never reached the queue at all. The hash cannot
                # tell those apart -- but an intended image can: if what the
                # tag holds already matches what we meant to draw, the tag is
                # correct and the delivery succeeded by doing nothing.
                if (
                    result.reason == "dedupe_or_never_queued"
                    and intended is not None
                ):
                    await self._async_check_colour(
                        coordinator, mac, geometry, intended, result
                    )
                    if result.colour_ok:
                        result.delivered = True
                        result.reason = "dedupe_confirmed"
                        break

                if attempt < request.max_attempts:
                    await self._async_consider_ap_recovery(coordinator, mac, result)
            else:
                result.reason = result.reason or "no_change_timeout"

        except asyncio.CancelledError:
            result.elapsed = round(time.monotonic() - started, 1)
            self._finish(result)
            raise
        except DeliveryError as err:
            result.reason = "unresolvable_target"
            result.detail["error"] = str(err)
        except Exception as err:  # noqa: BLE001 - a delivery must not kill the task
            result.reason = "error"
            result.detail["error"] = str(err)
            _LOGGER.exception("Delivery %s failed", delivery_id)

        result.elapsed = round(time.monotonic() - started, 1)
        self._finish(result)

    async def _async_attempt(
        self,
        request: DeliveryRequest,
        coordinator: Any,
        mac: str,
        result: DeliveryResult,
        intended: Any = None,
    ) -> tuple[bool, Any]:
        """Push once and wait for the tag to report that it redrew.

        Returns whether it landed, and the intended image — which for a
        drawcustom payload only becomes available once OpenEPaperLink has
        rendered it, i.e. after the push.
        """
        before = self._tag_state(coordinator, mac)
        if result.hash_before is None:
            result.hash_before = before[0]

        await request.composition.async_push(self.hass, request.device_id)

        if intended is None:
            intended = await self._async_capture_intent(coordinator, mac, result)
            if intended is not None and result.intended_red is None:
                result.intended_red = _count_red(intended)

        if not request.verify:
            result.reason = "unverified"
            return True, intended

        landed = await self._async_await_redraw(
            coordinator, mac, before[0], request.timeout, result
        )
        return landed, intended

    async def _async_capture_intent(
        self, coordinator: Any, mac: str, result: DeliveryResult
    ) -> Any:
        """Take the bitmap OpenEPaperLink just rendered, from its preview.

        This is the image OEPL itself drew and is about to send, in the
        colours the panel will show, so it needs no reconstruction on our
        part. It is deliberately short-lived: the coordinator drops a preview
        as soon as the tag reports a changed hash, which is why it is read
        here, immediately after the push, rather than at verification time.

        None costs only the colour check, never the arrival check — but it
        always records *why* in the result's detail. A silent skip here looks
        exactly like a tag with no red in it, and the first two attempts at
        this check both failed invisibly for that reason.
        """
        # The accessor was renamed after 4.0.3: `preview` there,
        # `async_get_preview` in later versions. Both are supported so that
        # upgrading or pinning OpenEPaperLink does not silently disable the
        # colour check.
        getter = next(
            (
                g
                for name in ("async_get_preview", "preview")
                if callable(g := getattr(coordinator, name, None))
            ),
            None,
        )
        if getter is None:
            result.detail["intent_skipped"] = "no_preview_accessor"
            return None

        try:
            png = getter(mac)
        except Exception as err:  # noqa: BLE001
            result.detail["intent_skipped"] = f"preview_read_failed: {err}"
            return None

        if not png:
            # The usual benign cause: the tag redrew before we looked, so the
            # coordinator had already dropped the preview.
            result.detail["intent_skipped"] = "preview_empty"
            return None

        try:
            from io import BytesIO

            from PIL import Image

            return await self.hass.async_add_executor_job(
                lambda: Image.open(BytesIO(png)).convert("RGB")
            )
        except Exception as err:  # noqa: BLE001
            result.detail["intent_skipped"] = f"preview_decode_failed: {err}"
            return None

    async def _async_await_redraw(
        self,
        coordinator: Any,
        mac: str,
        baseline_hash: str | None,
        timeout: float,
        result: DeliveryResult,
    ) -> bool:
        """Wait for a changed hash *and* pending == 0.

        A changed hash alone can still be mid-transfer, which is why both are
        required. An unchanged hash with no work pending is the Access Point
        recognising identical content and skipping the push — a correct
        outcome that looks like silence, so it is reported as its own reason
        rather than as a failure.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            current_hash, pending = self._tag_state(coordinator, mac)

            if current_hash and current_hash != baseline_hash and pending == 0:
                result.hash_after = current_hash
                result.reason = "hash_changed"
                result.detail.pop("idle_unchanged", None)
                return True

            if current_hash == baseline_hash and pending == 0:
                # Nothing queued and nothing changed: either a dedupe, or the
                # push never reached the queue. Keep looking until the
                # deadline, then let the caller decide; recorded so the
                # distinction survives into the result.
                result.detail["idle_unchanged"] = True

        if result.detail.get("idle_unchanged") and self._tag_state(coordinator, mac)[1] == 0:
            result.reason = "dedupe_or_never_queued"
        else:
            result.reason = "no_change_timeout"
        return False

    # ---- Access Point recovery --------------------------------------

    async def _async_consider_ap_recovery(
        self, coordinator: Any, mac: str, result: DeliveryResult
    ) -> None:
        """Reboot a wedged AP before retrying this tag.

        A wedged BLE task fails every tag, so retrying one tag harder cannot
        fix it. At most one reboot per delivery, and serialised, so two
        deliveries for different tags cannot both reboot the AP.
        """
        if result.ap_rebooted:
            return

        _, pending = self._tag_state(coordinator, mac)
        if pending == 0:
            return

        stuck_since = result.detail.setdefault("pending_since", time.monotonic())
        if time.monotonic() - stuck_since < WEDGE_AFTER:
            return

        async with self._ap_reboot_lock:
            if result.ap_rebooted:
                return
            _LOGGER.warning(
                "Tag %s has had work pending for over %d minutes; rebooting the "
                "Access Point before retrying",
                mac,
                WEDGE_AFTER // 60,
            )
            try:
                await self.hass.services.async_call(
                    OEPL_DOMAIN, "reboot_ap", {}, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                result.detail["reboot_error"] = str(err)
                return
            result.ap_rebooted = True
            result.reason = "ap_wedged_rebooted"

    # ---- colour verification ----------------------------------------

    async def _async_check_colour(
        self,
        coordinator: Any,
        mac: str,
        geometry: TagGeometry | None,
        intended: Any,
        result: DeliveryResult,
    ) -> None:
        """Compare the red actually stored on the tag against the intent.

        A changed hash proves bytes moved, not that they were the right bytes:
        a panel that drew its red elements in black would report a perfectly
        healthy delivery. This is the check that would have caught that.

        The delivered image is read from the Access Point's ``/current``
        buffer, which holds the rendered planes the panel is showing. The
        obvious alternative, py-oepl's ``get_image_data``, reads ``/getdata``
        instead — the *source* file the image was uploaded from — and the AP
        is told to delete that on delivery (``delete: 1`` in the tag's content
        config), so it 404s for exactly the deliveries we care about: the
        successful ones. ``/current`` is also the better source on its own
        terms, being what the panel shows rather than what was sent.
        """
        if geometry is None:
            result.detail["colour_skipped"] = "unknown_geometry"
            return

        host = getattr(coordinator, "host", None)
        if not host:
            result.detail["colour_skipped"] = "unknown_ap_host"
            return

        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"http://{host}/current/{mac.upper()}.raw", timeout=ClientTimeout(total=20)
            ) as response:
                if response.status != 200:
                    result.detail["colour_skipped"] = f"raw_http_{response.status}"
                    return
                raw = await response.read()
        except Exception as err:  # noqa: BLE001 - never fail a landed delivery
            result.detail["colour_skipped"] = f"raw_read_failed: {err}"
            return

        delivered_red = _count_red_plane(raw, geometry)
        if delivered_red is None:
            result.detail["colour_skipped"] = (
                f"unexpected_raw_size: {len(raw)} for {geometry.buffer_size}"
            )
            return

        result.delivered_red = delivered_red
        intended_red = result.intended_red
        if intended_red is None:
            result.detail["colour_skipped"] = "no_intent_to_compare"
            return

        if intended_red == 0:
            result.colour_ok = delivered_red == 0
        else:
            drift = abs(delivered_red - intended_red) / intended_red
            result.colour_ok = drift <= COLOUR_TOLERANCE

        if not result.colour_ok:
            _LOGGER.warning(
                "Tag %s drew %d red pixels where %d were intended; the colour "
                "plane may not have survived the trip",
                mac,
                delivered_red,
                intended_red,
            )

    # ---- plumbing ----------------------------------------------------

    def _resolve(self, device_id: str) -> tuple[Any, str]:
        """Map an HA device_id to its OpenEPaperLink coordinator and MAC.

        OEPL identifies a tag as ``{entry_id}_{mac}``; entry ids are ULIDs, so
        the first underscore is the separator.
        """
        device = dr.async_get(self.hass).async_get(device_id)
        if device is None:
            raise DeliveryError(f"No such device: {device_id}")

        for domain, value in device.identifiers:
            if domain != OEPL_DOMAIN:
                continue
            entry_id, _, suffix = value.partition("_")
            if suffix == "ap":
                raise DeliveryError(
                    f"Device {device_id} is the Access Point, not a tag"
                )
            entry = self.hass.config_entries.async_get_entry(entry_id)
            coordinator = getattr(entry, "runtime_data", None) if entry else None
            if coordinator is None or not hasattr(coordinator, "data"):
                raise DeliveryError(
                    f"The OpenEPaperLink entry for {device_id} is not loaded"
                )
            return coordinator, suffix.upper()

        raise DeliveryError(f"Device {device_id} is not an OpenEPaperLink tag")

    def _tag_state(self, coordinator: Any, mac: str) -> tuple[str | None, int]:
        """Current (hash, pending) from the coordinator's live tag data."""
        tag = coordinator.data.get(mac)
        if tag is None:
            return None, 0
        return getattr(tag, "hash", None), getattr(tag, "pending", 0)

    async def _async_geometry(self, coordinator: Any, mac: str) -> TagGeometry | None:
        """Panel geometry as the AP declares it, never assumed.

        The 2.9" and 4.2" differ in rotatebuffer, so the stored buffer's
        orientation is a per-tag fact that has to be read, not guessed. None
        means we could not read it, and the caller then delivers without a
        colour expectation rather than rendering against the wrong size.
        """
        try:
            tag_type = await coordinator.async_tag_type(mac)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not read the tag type for %s: %s", mac, err)
            return None
        if tag_type is None:
            return None
        return TagGeometry(
            width=tag_type.width,
            height=tag_type.height,
            bpp=getattr(tag_type, "bpp", 2),
            rotatebuffer=getattr(tag_type, "rotatebuffer", 0),
        )

    def _finish(self, result: DeliveryResult) -> None:
        self._results[result.device_id] = result
        self._in_flight.pop(result.device_id, None)
        self.hass.bus.async_fire(EVENT_DELIVERY, result.as_dict())

        # A delivery that worked is not news. It goes to debug, and the
        # event carries the full result for anything that wants it. Only a
        # failure logs at WARNING, so a line in the log keeps meaning that
        # something needs attention. (An earlier version logged every success
        # at INFO, which was really a workaround for this session not being
        # able to read the recorder -- a tooling problem, solved at the
        # user's expense.)
        parts = [
            f"{'delivered' if result.delivered else 'FAILED'}",
            f"{result.source} -> {result.device_id}",
            f"reason={result.reason}",
            f"attempts={result.attempts}",
            f"elapsed={result.elapsed}s",
        ]
        if result.hash_before or result.hash_after:
            parts.append(f"hash={result.hash_before}->{result.hash_after}")
        if result.intended_red is not None or result.delivered_red is not None:
            parts.append(
                f"red intended={result.intended_red} "
                f"delivered={result.delivered_red} ok={result.colour_ok}"
            )
        for key in ("intent_skipped", "colour_skipped"):
            if key in result.detail:
                parts.append(f"{key}={result.detail[key]}")
        if result.ap_rebooted:
            parts.append("ap_rebooted=True")

        log = _LOGGER.debug if result.delivered else _LOGGER.warning
        log("Delivery %s: %s", result.delivery_id, "  ".join(parts))


def _count_red_plane(raw: bytes, geometry: TagGeometry) -> int | None:
    """Red pixels in a delivered buffer, counted from its second plane.

    The format is the one py-oepl's own decoder uses and that was confirmed
    byte-for-byte against a local render: one bit per pixel, MSB first, the
    first plane ink and the second plane red.

    The length is checked rather than assumed. A 1bpp payload — which the
    Access Point produces whenever an image has no red in it — is a *single*
    plane, so splitting on a fixed offset would read half the ink plane and
    call it red. That is not hypothetical: it is what an earlier version of
    this code did, and it reported a plausible-looking number.

    So a two-plane panel legitimately yields either length: both planes, or
    the ink plane alone, which means no red was delivered.
    """
    expected = geometry.buffer_size
    plane = expected // 2
    if geometry.bpp == 2 and len(raw) == plane:
        return 0
    if len(raw) != expected:
        return None
    if geometry.bpp != 2:
        # No red plane exists, so no red was delivered.
        return 0
    return sum(bin(byte).count("1") for byte in raw[plane : plane * 2])


def _count_red(image: Any) -> int | None:
    """Red pixels in a rendered or decoded image, or None if there is none.

    Counted rather than masked: a count travels with any payload, whereas a
    mask only means something against a known layout. Portraits change the
    count enormously between days, so a fixed per-panel expectation does not
    work — only a comparison against this delivery's own intent does.
    """
    if image is None:
        return None
    try:
        rgb = image.convert("RGB")
        return sum(
            count
            for count, colour in rgb.getcolors(maxcolors=1 << 24) or []
            if colour[0] > 128 and colour[1] < 100 and colour[2] < 100
        )
    except Exception:  # noqa: BLE001
        return None
