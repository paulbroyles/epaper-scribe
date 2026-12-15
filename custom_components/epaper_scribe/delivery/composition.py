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

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

_LOGGER = logging.getLogger(__name__)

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
        """Render the same payload with the same renderer OEPL will use.

        OEPL 4.x renders drawcustom in Home Assistant, via odl-renderer, and
        uploads a finished bitmap; the Access Point only maps each pixel to
        the nearest ink. So calling generate_image here on the same payload
        yields the bitmap OEPL is about to draw — not an approximation of it.
        Because both sides import the same installed module, intent and actual
        cannot drift apart as odl-renderer is upgraded.

        Returns None rather than raising if odl-renderer is unavailable or its
        signature has moved: colour checking is an enhancement to delivery
        verification, never a precondition for it.
        """
        try:
            from odl_renderer import generate_image
        except ImportError:
            _LOGGER.debug(
                "odl-renderer is unavailable; delivering without a colour "
                "expectation. Arrival is still verified."
            )
            return None

        try:
            return await hass.async_add_executor_job(
                _render_payload, generate_image, self.payload, self.options, geometry
            )
        except Exception as err:  # noqa: BLE001 - never fail a delivery over this
            _LOGGER.debug("Could not render an intended image: %s", err)
            return None

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "elements": len(self.payload)}


def _render_payload(generate_image, payload, options, geometry: TagGeometry):
    """Call odl-renderer in an executor; Pillow work is not async-safe."""
    return generate_image(
        payload,
        width=geometry.width,
        height=geometry.height,
        background=options.get("background", "white"),
        rotate=options.get("rotate", 0),
    )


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
