"""Delivery: the single owner of pushing content to the placards.

Split deliberately in two, because the two halves change for different reasons:

  * ``composition`` — *what* to draw. One subclass per way of describing a
    panel. This is the seam the adaptive reflow layout work lands in.
  * ``engine`` — *how* a delivery is made, confirmed, retried and recovered.
    Knows nothing about any payload format, and should stay that way.
"""
from __future__ import annotations

from .composition import (
    BitmapComposition,
    Composition,
    PayloadComposition,
    TagGeometry,
)
from .engine import (
    EVENT_DELIVERY,
    DeliveryError,
    DeliveryManager,
    DeliveryRequest,
    DeliveryResult,
)

__all__ = [
    "EVENT_DELIVERY",
    "BitmapComposition",
    "Composition",
    "DeliveryError",
    "DeliveryManager",
    "DeliveryRequest",
    "DeliveryResult",
    "PayloadComposition",
    "TagGeometry",
]
