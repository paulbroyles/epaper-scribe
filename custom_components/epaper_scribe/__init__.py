"""E-Paper Scribe — content provider integration for e-ink displays.

Architecture: content providers, plus one owner for delivery.

Content providers expose services that generate dithered images and metadata
on demand. Layout stays with whoever produces the content — this integration's
own panels, or another integration's drawcustom payload.

Delivery is different, and is deliberately centralised in delivery/. Anything
that pushes to a placard goes through epaper_scribe.deliver, which confirms the
panel actually redrew, retries when it did not, and checks the Access Point's
liveness before retrying a tag. That is a job no content provider can do for
itself, and one that every producer was previously doing by assumption.

Each config entry = one provider instance. Multiple entries supported.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

# Make the vendored romcal package importable as 'romcal'.
# python-romcal is bundled in this directory rather than installed via pip
# because HAOS does not provide git inside the HA container, making git+
# URL requirements uninstallable.
_COMPONENT_DIR = Path(__file__).parent
if str(_COMPONENT_DIR) not in sys.path:
    sys.path.insert(0, str(_COMPONENT_DIR))

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .const import (
    CONF_PROVIDER_TYPE,
    DOMAIN,
    PROVIDER_NOW_PLAYING,
    PROVIDER_SAINTS_DAY,
    PROVIDER_TODAY_IN_HISTORY,
    PROVIDER_WORD_OF_DAY,
)
from .delivery import DeliveryManager, DeliveryRequest, PayloadComposition
from .providers.now_playing import NowPlayingProvider
from .providers.saints_day import SaintsDayProvider
from .providers.today_in_history import TodayInHistoryProvider
from .providers.word_of_day import WordOfDayProvider

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["image", "sensor"]

#: The delivery manager lives beside hass.data[DOMAIN], not inside it: that
#: dict is iterated as entry_id -> entry_data by every render service, and a
#: non-entry key in it would break them.
DATA_DELIVERY = f"{DOMAIN}_delivery"

PROVIDER_REGISTRY = {
    PROVIDER_NOW_PLAYING: NowPlayingProvider,
    PROVIDER_SAINTS_DAY: SaintsDayProvider,
    PROVIDER_WORD_OF_DAY: WordOfDayProvider,
    PROVIDER_TODAY_IN_HISTORY: TodayInHistoryProvider,
}


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register services at domain load, before any config entries exist."""
    hass.data.setdefault(DOMAIN, {})
    _register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a provider config entry."""
    hass.data.setdefault(DOMAIN, {})

    provider_type = entry.data.get(CONF_PROVIDER_TYPE)
    provider_class = PROVIDER_REGISTRY.get(provider_type)
    if provider_class is None:
        _LOGGER.error("Unknown provider type: %s", provider_type)
        return False

    config = {**entry.data, **entry.options}
    provider = provider_class(hass, config)
    try:
        await provider.async_initialize()
    except Exception as exc:
        _LOGGER.error("Provider initialization failed for %s: %s", provider_type, exc)

    hass.data[DOMAIN][entry.entry_id] = {
        "provider": provider,
        "entities": [],
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload the entry whenever the user saves new options, so the provider
    # picks up the updated config (font paths, calendar type, size, etc.).
    entry.async_on_unload(
        entry.add_update_listener(
            lambda hass, entry: hass.config_entries.async_reload(entry.entry_id)
        )
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            manager = hass.data.pop(DATA_DELIVERY, None)
            if manager is not None:
                await manager.async_shutdown()
    return unload_ok


def _register_services(hass: HomeAssistant) -> None:
    """Register domain services. Safe to call multiple times — only registers once."""
    if hass.services.has_service(DOMAIN, "render_now_playing"):
        return

    async def handle_render_now_playing(call: ServiceCall) -> dict[str, Any]:
        entry_id = call.data.get("entry_id")
        kwargs = {k: v for k, v in call.data.items() if k != "entry_id"}

        for eid, entry_data in hass.data[DOMAIN].items():
            if not isinstance(entry_data["provider"], NowPlayingProvider):
                continue
            if entry_id is not None and eid != entry_id:
                continue
            result = await entry_data["provider"].async_render(**kwargs)
            _push_entity_updates(entry_data["entities"])
            return result

        _LOGGER.warning("render_now_playing: no matching Now Playing entry found")
        return {}

    async def handle_render_saints_day(call: ServiceCall) -> dict[str, Any]:
        entry_id = call.data.get("entry_id")
        kwargs = {k: v for k, v in call.data.items() if k != "entry_id"}

        for eid, entry_data in hass.data[DOMAIN].items():
            if not isinstance(entry_data["provider"], SaintsDayProvider):
                continue
            if entry_id is not None and eid != entry_id:
                continue
            result = await entry_data["provider"].async_render(**kwargs)
            _push_entity_updates(entry_data["entities"])
            return result

        _LOGGER.warning("render_saints_day: no matching Liturgical Calendar entry found")
        return {}

    async def handle_render_word_of_day(call: ServiceCall) -> dict[str, Any]:
        entry_id = call.data.get("entry_id")
        kwargs = {k: v for k, v in call.data.items() if k != "entry_id"}

        for eid, entry_data in hass.data[DOMAIN].items():
            if not isinstance(entry_data["provider"], WordOfDayProvider):
                continue
            if entry_id is not None and eid != entry_id:
                continue
            result = await entry_data["provider"].async_render(**kwargs)
            _push_entity_updates(entry_data["entities"])
            return result

        _LOGGER.warning("render_word_of_day: no matching Word of the Day entry found")
        return {}

    async def handle_render_today_in_history(call: ServiceCall) -> dict[str, Any]:
        entry_id = call.data.get("entry_id")
        kwargs = {k: v for k, v in call.data.items() if k != "entry_id"}

        for eid, entry_data in hass.data[DOMAIN].items():
            if not isinstance(entry_data["provider"], TodayInHistoryProvider):
                continue
            if entry_id is not None and eid != entry_id:
                continue
            result = await entry_data["provider"].async_render(**kwargs)
            _push_entity_updates(entry_data["entities"])
            return result

        _LOGGER.warning("render_today_in_history: no matching Today in History entry found")
        return {}

    DELIVER_SCHEMA = vol.Schema(
        {
            vol.Required("device_id"): cv.string,
            vol.Required("payload"): list,
            vol.Optional("options", default=dict): dict,
            vol.Optional("source", default="unknown"): cv.string,
            vol.Optional("verify", default=True): cv.boolean,
            vol.Optional("timeout", default=120): vol.All(
                vol.Coerce(float), vol.Range(min=10, max=900)
            ),
            vol.Optional("max_attempts", default=3): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=10)
            ),
            vol.Optional("wait", default=False): cv.boolean,
        }
    )

    async def handle_deliver(call: ServiceCall) -> dict[str, Any]:
        """Push a payload to a tag and see that it landed.

        Returns as soon as the delivery is accepted, not when it completes:
        the retry loop belongs to the manager, so that an automation using
        mode: restart cannot cancel it part-way through. Pass wait: true to
        block for the real outcome, which is what Developer Tools wants.
        """
        data = DELIVER_SCHEMA(dict(call.data))
        manager = _async_delivery_manager(hass)
        request = DeliveryRequest(
            device_id=data["device_id"],
            composition=PayloadComposition(
                payload=data["payload"], options=data["options"]
            ),
            source=data["source"],
            verify=data["verify"],
            timeout=data["timeout"],
            max_attempts=data["max_attempts"],
        )

        if data["wait"]:
            return await manager.async_deliver(request)
        return manager.async_submit(request)

    hass.services.async_register(
        DOMAIN,
        "deliver",
        handle_deliver,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "render_now_playing",
        handle_render_now_playing,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "render_saints_day",
        handle_render_saints_day,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "render_word_of_day",
        handle_render_word_of_day,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        "render_today_in_history",
        handle_render_today_in_history,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _async_delivery_manager(hass: HomeAssistant) -> DeliveryManager:
    """The one delivery manager for this Home Assistant instance."""
    manager = hass.data.get(DATA_DELIVERY)
    if manager is None:
        manager = DeliveryManager(hass)
        hass.data[DATA_DELIVERY] = manager
    return manager


def _push_entity_updates(entities: list) -> None:
    """Push updated state to all entities for a given entry."""
    for entity in entities:
        entity.async_write_ha_state()
