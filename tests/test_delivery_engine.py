"""Exercise the delivery engine against a fake Access Point coordinator.

Run it directly; it needs only Pillow, not Home Assistant:

    python3 tests/test_delivery_engine.py

These cases cannot be checked by deploying. Confirming that a mid-transfer
delivery is *not* counted as landed, that a superseded delivery stops pushing,
and that a wedged Access Point is rebooted before a tag is retried all require
driving the Access Point into states it reaches rarely and unpredictably on
real hardware. The fake coordinator below mimics the one real contract the
engine depends on: APCoordinator.data[mac] is a Tag whose hash and pending
fields its WebSocket keeps current.
"""
import asyncio, sys, types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "epaper_scribe"))

# --- stub the Home Assistant modules the engine imports -----------------
# The engine touches HA only for typing and the device registry, so stubbing
# those two keeps the test runnable outside a Home Assistant checkout.
ha = types.ModuleType("homeassistant")
core = types.ModuleType("homeassistant.core")
core.HomeAssistant = object
helpers = types.ModuleType("homeassistant.helpers")
devreg = types.ModuleType("homeassistant.helpers.device_registry")
aiohttp = types.ModuleType("aiohttp")
aiohttp.ClientTimeout = lambda **kw: None
aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
aiohttp_client.async_get_clientsession = lambda hass: None
sys.modules.update({
    "homeassistant": ha, "homeassistant.core": core,
    "homeassistant.helpers": helpers,
    "homeassistant.helpers.device_registry": devreg,
    "homeassistant.helpers.aiohttp_client": aiohttp_client,
    "aiohttp": aiohttp,
})

from delivery import engine as E
from delivery.composition import Composition

E.POLL_INTERVAL = 0.01

DEVICE = "dev1"
MAC = "404BFFFF94200831"


class FakeTag:
    def __init__(self): self.hash, self.pending = "aaaa", 0


class FakeCoordinator:
    """Mimics APCoordinator: .data[mac] is a live Tag kept fresh by its socket."""
    def __init__(self): self.data = {MAC: FakeTag()}


class FakeHass:
    def __init__(self, coordinator):
        self.events, self.calls = [], []
        self._coordinator = coordinator
        self.data = {}
        self.services = types.SimpleNamespace(async_call=self._call)
        self.bus = types.SimpleNamespace(async_fire=lambda ev, d: self.events.append((ev, d)))
        self.config_entries = types.SimpleNamespace(
            async_get_entry=lambda eid: types.SimpleNamespace(runtime_data=coordinator))

    async def _call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service))

    def async_create_background_task(self, coro, name=None):
        return asyncio.get_running_loop().create_task(coro)

    async def async_add_executor_job(self, fn, *a):
        return fn(*a)


def install_registry(hass):
    devreg.async_get = lambda h: types.SimpleNamespace(
        async_get=lambda did: types.SimpleNamespace(
            identifiers={("open_epaper_link", f"01ABC_{MAC}")}) if did == DEVICE else None)


class FakeComposition(Composition):
    kind = "fake"
    def __init__(self, on_push=None): self.on_push, self.pushes = on_push, 0
    async def async_push(self, hass, device_id):
        self.pushes += 1
        if self.on_push: self.on_push()


async def run(name, coordinator, composition, **kw):
    hass = FakeHass(coordinator)
    install_registry(hass)
    mgr = E.DeliveryManager(hass)
    # No tag type from the fake client, so no intended image: the engine must
    # still deliver, verifying arrival without a colour expectation.
    mgr._async_geometry = lambda c, m: asyncio.sleep(0, result=None)
    req = E.DeliveryRequest(device_id=DEVICE, composition=composition,
                            source="test", timeout=kw.pop("timeout", 0.2),
                            max_attempts=kw.pop("max_attempts", 2))
    res = await mgr.async_deliver(req)
    print(f"{name:34s} delivered={res['delivered']!s:5s} reason={res['reason']:24s} "
          f"attempts={res['attempts']} pushes={composition.pushes} "
          f"rebooted={res['ap_rebooted']} calls={hass.calls}")
    return res, hass


async def main():
    ok = True

    # 1. The panel redraws: hash changes and nothing is left pending.
    c = FakeCoordinator()
    def redraw():
        c.data[MAC].hash, c.data[MAC].pending = "bbbb", 0
    res, _ = await run("redraw confirmed", c, FakeComposition(redraw))
    ok &= res["delivered"] and res["reason"] == "hash_changed" and res["attempts"] == 1
    ok &= res["hash_before"] == "aaaa" and res["hash_after"] == "bbbb"

    # 2. Mid-transfer: the hash changes but work is still pending. Must NOT
    #    count as delivered -- this is the case a hash-only check gets wrong.
    c = FakeCoordinator()
    def half():
        c.data[MAC].hash, c.data[MAC].pending = "bbbb", 1
    res, _ = await run("mid-transfer not counted", c, FakeComposition(half))
    ok &= not res["delivered"] and res["reason"] == "no_change_timeout"

    # 3. Nothing happens at all: queued and never sent.
    c = FakeCoordinator()
    c.data[MAC].pending = 1
    res, _ = await run("stuck pending retries", c, FakeComposition())
    ok &= not res["delivered"] and res["attempts"] == 2

    # 4. Dedupe: the AP recognised identical content, so nothing changed and
    #    nothing is pending. Reported distinctly, not as a plain failure.
    c = FakeCoordinator()
    res, _ = await run("dedupe distinguished", c, FakeComposition())
    ok &= res["reason"] == "dedupe_or_never_queued"

    # 5. A wedged AP is rebooted before the tag is retried.
    c = FakeCoordinator()
    c.data[MAC].pending = 1
    hass = FakeHass(c); install_registry(hass)
    mgr = E.DeliveryManager(hass)
    mgr._async_geometry = lambda co, m: asyncio.sleep(0, result=None)
    E.WEDGE_AFTER = 0  # pretend the pending work is already long-stuck
    res = await mgr.async_deliver(E.DeliveryRequest(
        device_id=DEVICE, composition=FakeComposition(), source="test",
        timeout=0.1, max_attempts=2))
    rebooted = ("open_epaper_link", "reboot_ap") in hass.calls
    print(f"{'wedged AP rebooted':34s} rebooted={res['ap_rebooted']} calls={hass.calls}")
    ok &= res["ap_rebooted"] and rebooted

    # 6. Supersession: a second delivery displaces the first, and the first
    #    does not keep pushing afterwards.
    c = FakeCoordinator()
    hass = FakeHass(c); install_registry(hass)
    mgr = E.DeliveryManager(hass)
    mgr._async_geometry = lambda co, m: asyncio.sleep(0, result=None)
    slow, fast = FakeComposition(), FakeComposition()
    first = mgr.async_submit(E.DeliveryRequest(device_id=DEVICE, composition=slow,
                                               source="a", timeout=5, max_attempts=3))
    await asyncio.sleep(0.05)
    second = mgr.async_submit(E.DeliveryRequest(device_id=DEVICE, composition=fast,
                                                source="b", timeout=0.1, max_attempts=1))
    await asyncio.sleep(0.4)
    print(f"{'supersession':34s} first={first['delivery_id']} "
          f"second={second['delivery_id']} superseded={second['superseded']} "
          f"slow_pushes={slow.pushes} fast_pushes={fast.pushes}")
    ok &= second["superseded"] == first["delivery_id"] and slow.pushes == 1

    # 7a. The intent comes from OpenEPaperLink's own preview of what it drew.
    #     This is the path that returned nulls in the first live test: the
    #     engine must read the rendered bitmap rather than re-render it.
    from io import BytesIO
    from PIL import Image

    canvas = Image.new("RGB", (40, 20), "white")
    for x in range(10):            # 10 red pixels, deliberately countable
        canvas.putpixel((x, 0), (255, 0, 0))
    buf = BytesIO(); canvas.save(buf, format="PNG")
    png = buf.getvalue()

    c = FakeCoordinator()
    c.async_get_preview = lambda mac: png
    def redraw2():
        c.data[MAC].hash, c.data[MAC].pending = "cccc", 0
    res, _ = await run("intent read from preview", c, FakeComposition(redraw2))
    ok &= res["delivered"] and res["intended_red"] == 10
    print(f"{'  -> intended_red':34s} {res['intended_red']} (expected 10)")

    # 7b. A missing preview (the tag redrew before we looked) must cost only
    #     the colour check, never the arrival check.
    c = FakeCoordinator()
    c.async_get_preview = lambda mac: None
    def redraw3():
        c.data[MAC].hash, c.data[MAC].pending = "dddd", 0
    res, _ = await run("no preview still delivers", c, FakeComposition(redraw3))
    ok &= res["delivered"] and res["intended_red"] is None

    # 7c. The accessor was renamed after OpenEPaperLink 4.0.3: `preview` there,
    #     `async_get_preview` later. Both must work, or upgrading or pinning
    #     OEPL silently disables the colour check -- which is exactly what
    #     happened on the first two live deliveries.
    c = FakeCoordinator()
    c.preview = lambda mac: png
    def redraw4():
        c.data[MAC].hash, c.data[MAC].pending = "eeee", 0
    res, _ = await run("legacy preview accessor (4.0.3)", c, FakeComposition(redraw4))
    ok &= res["delivered"] and res["intended_red"] == 10

    # 7d. When the intent cannot be read, the result must say why. A silent
    #     skip is indistinguishable from a panel with no red in it.
    c = FakeCoordinator()
    def redraw5():
        c.data[MAC].hash, c.data[MAC].pending = "ffff", 0
    res, _ = await run("skip reason recorded", c, FakeComposition(redraw5))
    ok &= res["detail"].get("intent_skipped") == "no_preview_accessor"
    print(f"{'  -> intent_skipped':34s} {res['detail'].get('intent_skipped')}")

    # 8. Every finished delivery fires exactly one event.
    c = FakeCoordinator()
    _, hass = await run("event fired once", c, FakeComposition(), max_attempts=1)
    ok &= len([e for e in hass.events if e[0] == "epaper_scribe_delivery"]) == 1

    # 9. The delivered-buffer maths, against both real tags' geometry and the
    #    sizes the Access Point actually serves.
    from delivery.composition import TagGeometry

    art = TagGeometry(width=400, height=300, bpp=2, rotatebuffer=0)      # 4.2"
    now = TagGeometry(width=296, height=128, bpp=2, rotatebuffer=1)      # 2.9"
    ok &= art.buffer_size == 30000 and now.buffer_size == 9472
    print(f"{'buffer sizes 4.2\" / 2.9\"':34s} {art.buffer_size} / {now.buffer_size} "
          f"(expected 30000 / 9472)")

    plane = art.buffer_size // 2
    raw = bytes([0xFF] * plane) + bytes([0x0F] * plane)   # 4 red bits per byte
    counted = E._count_red_plane(raw, art)
    ok &= counted == plane * 4
    print(f"{'red counted from second plane':34s} {counted} (expected {plane * 4})")

    # A 1bpp delivery is a single plane: splitting it in half would read the
    # ink plane and call it red. It must report no red, not half the ink.
    mono = TagGeometry(width=400, height=300, bpp=1, rotatebuffer=0)
    ok &= E._count_red_plane(bytes([0xFF] * mono.buffer_size), mono) == 0
    print(f"{'1bpp single plane -> no red':34s} "
          f"{E._count_red_plane(bytes([0xFF] * mono.buffer_size), mono)} (expected 0)")

    # An unexpected length is reported rather than guessed at.
    # The same single plane from a two-plane panel, all ink: still no red.
    single = E._count_red_plane(bytes([0xFF] * 15000), art)
    ok &= single == 0
    print(f"{'2bpp panel, ink plane only':34s} {single} (expected 0)")

    ok &= E._count_red_plane(b"\x00" * 123, art) is None

    print("\nRESULT:", "ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


sys.exit(asyncio.run(main()))
