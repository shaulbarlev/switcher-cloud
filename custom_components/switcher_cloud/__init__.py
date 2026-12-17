"""Switcher Cloud integration."""
from __future__ import annotations

import logging

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, PLATFORMS
from .coordinator import SwitcherCloudConfigEntry, SwitcherCloudCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> bool:
    coordinator = SwitcherCloudCoordinator(hass, entry)
    # Stop the listener thread on unload and on failed setup. HA runs
    # on_unload callbacks in both cases, so a failed setup can't leak a
    # reconnect loop.
    entry.async_on_unload(coordinator.stop_realtime)

    @callback
    def _on_hass_stop(_: Event) -> None:
        coordinator.stop_realtime()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_hass_stop))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start_realtime()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SwitcherCloudConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow deleting a device from the UI once it is gone from the account."""
    data = entry.runtime_data.data or {}
    # mix panel lines are keyed DID_Ln but share one device under the bare DID
    known = set(data) | {str(st.get("did")) for st in data.values()}
    return not any(
        ident[0] == DOMAIN and ident[1] in known for ident in device.identifiers
    )
