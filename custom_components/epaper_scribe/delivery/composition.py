"""What to draw, decoupled from how it is delivered.

A Composition answers two questions, and the delivery engine asks nothing else
of it:

  * ``async_push`` — get these pixels onto the tag.
  * ``async_intended_image`` — what *should* be on the tag, as a bitmap, so a
    delivery can be checked for colour as well as for arrival.

Keeping those two behind one interface is what lets the adaptive reflow layout
work land later as a new Composition subclass, with no change to retry,
supersession, verification or Access Point recovery. The engine never inspects
a payload, so it never needs to learn a second payload language.

Today there is one implementation, PayloadComposition, which wraps an
OpenEPaperLink ``drawcustom`` element list. ReflowComposition — rendering a
layout spec to a bitmap here and uploading it ourselves — is the planned
second, and the notes on BitmapComposition below record what it will need.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

OEPL_DOMAIN = "open_epaper_link"


@dataclass
class TagGeometry:
    """The panel facts a composition needs to render at native resolution.

    Read from the Access Point's tag type rather than assumed: the 2.9" and
    4.2" differ in ``rotatebuffer``, which decides whether the stored buffer is
    portrait or landscape relative to the rendered image.
    """

    width: int
    height: int
    bpp: int
    rotatebuffer: int

    @property
    def buffer_size(self) -> int:
        """Bytes one full image occupies in the AP's stored .raw file.

        Mirrors py-oepl's decoder: the buffer is rotated when rotatebuffer is
        odd, one plane per bit for bpp <= 2, and packed otherwise. The plane
        count is why a delivered file must never be split on a fixed offset —
        a 1bpp payload is a single plane and half of it is not a red mask.
        """
        width = self.height if self.rotatebuffer % 2 else self.width
        height = self.width if self.rotatebuffer % 2 else self.height
        if self.bpp <= 2:
            per_plane = ((width + 7) // 8) * height
            return per_plane * (2 if self.bpp == 2 else 1)
        bits = 2 if self.bpp == 5 else self.bpp
        return ((width * bits + 7) // 8) * height


class Composition(ABC):
    """Base class for anything that can be put on a tag."""

    kind: str = ""

    @abstractmethod
    async def async_push(self, hass, device_id: str) -> None:
        """Send this composition to the tag. Raises on failure to submit."""

    async def async_intended_image(self, hass, geometry: TagGeometry):
        """Return the bitmap this composition should produce, or None.

        None is a valid answer and means "arrival can be verified, colour
        cannot". The engine degrades to delivery confirmation alone rather
        than refusing to deliver, so a composition that cannot predict its
        own pixels is still a first-class citizen.
        """
        return None

    def describe(self) -> dict[str, Any]:
        """Short, loggable summary. Never the payload itself."""
        return {"kind": self.kind}


@dataclass
class PayloadComposition(Composition):
    """An OpenEPaperLink ``drawcustom`` element list, delivered by OEPL.

    The payload and its drawing options are opaque here and are forwarded
    verbatim. That is deliberate: OEPL can add or rename a drawing option
    without a change on our side, and the producing integration keeps owning
    its own layout.
    """

    payload: list[Any]
    options: dict[str, Any] = field(default_factory=dict)

    kind = "payload"

    async def async_push(self, hass, device_id: str) -> None:
        await hass.services.async_call(
            OEPL_DOMAIN,
            "drawcustom",
            {"device_id": device_id, "payload": self.payload, **self.options},
            blocking=True,
        )

    async def async_intended_image(self, hass, geometry: TagGeometry):
        """No intent up front — OpenEPaperLink itself provides it after the push.

        Re-rendering the payload here to predict the bitmap looks attractive and
        is a trap. OEPL 4.x renders drawcustom in Home Assistant, so the same
        renderer *is* available, but reproducing its result means reproducing
        every input that decides a pixel: the canvas swap when rotate is 90 or
        270, the tag's accent colour, the configured font search directories,
        the source-permission policy, and the dither mode applied afterwards.
        Miss the font directories alone and a red title renders in a fallback
        face, so the red pixel count differs and a healthy delivery looks like a
        colour regression.

        OEPL already keeps the exact bitmap it drew: it hands the "as displayed"
        image to the coordinator as a preview, in the panel's own colours, and
        holds it until the tag reports having redrawn. The engine reads it from
        there after pushing, which is the one place it is guaranteed to be
        identical rather than merely equivalent.

        Returning None is therefore correct here, not a gap: it means "ask the
        Access Point's coordinator, not me". A composition that renders its own
        bitmap — the adaptive reflow work — returns the image instead, and the
        engine prefers whatever the composition gives it.
        """
        return None

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "elements": len(self.payload)}


@dataclass
class BitmapComposition(Composition):
    """A finished bitmap we rendered ourselves.

    This is the seam the adaptive reflow work slots into. The reflow engine
    produces a layout; rendering it to a Pillow image makes it a
    BitmapComposition, and nothing in the delivery engine changes.

    async_push is deliberately unimplemented. Pushing a bitmap means going to
    py-oepl's upload_image directly rather than through OEPL's drawcustom
    service, which brings decisions worth making deliberately rather than
    inheriting: whether we bypass OEPL's own image entity and preview
    bookkeeping, and that the upload is JPEG-encoded for the AP's TJpgDec
    decoder, which cannot read PNG. Until then this class exists to carry an
    intended image, which is already useful on its own.
    """

    image: Any = None

    kind = "bitmap"

    async def async_push(self, hass, device_id: str) -> None:
        raise NotImplementedError(
            "Bitmap delivery is not wired up yet; see the adaptive reflow work."
        )

    async def async_intended_image(self, hass, geometry: TagGeometry):
        return self.image
