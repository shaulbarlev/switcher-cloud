"""Sensor behaviour that needs Home Assistant itself: the power/current registry migration and the power value.

Needs `pytest-homeassistant-custom-component`; the plain protocol suite does not,
so this file skips itself when the harness is absent.
"""
from __future__ import annotations

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.sensor import _migrate_power_sensors

DID = "0123456789ab"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    pass


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="test")
    entry.add_to_hass(hass)
    return entry


def _add(hass, entry, unique: str, suggested: str, device_class) -> er.RegistryEntry:
    return er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, unique, config_entry=entry,
        suggested_object_id=suggested, original_device_class=device_class)


async def test_old_install_gets_power_back(hass: HomeAssistant) -> None:
    """Born before 1.0.1: `sensor.boiler_power` had become the amps sensor."""
    entry = _entry(hass)
    amps = _add(hass, entry, f"switcher_cloud_{DID}_power", "boiler_power", SensorDeviceClass.CURRENT)
    watts = _add(hass, entry, f"switcher_cloud_{DID}_power_w", "boiler_power_2", SensorDeviceClass.POWER)
    assert amps.entity_id == "sensor.boiler_power" and watts.entity_id == "sensor.boiler_power_2"

    _migrate_power_sensors(hass, entry)

    reg = er.async_get(hass)
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_power") == "sensor.boiler_power"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_current") == "sensor.boiler_current"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_power_w") is None
    assert reg.async_get("sensor.boiler_power_2") is None


async def test_fresh_install_keeps_entity_ids(hass: HomeAssistant) -> None:
    """Installed on 1.0.1/1.0.2: ids were right, only the unique ids were odd."""
    entry = _entry(hass)
    _add(hass, entry, f"switcher_cloud_{DID}_power", "boiler_current", SensorDeviceClass.CURRENT)
    _add(hass, entry, f"switcher_cloud_{DID}_power_w", "boiler_power", SensorDeviceClass.POWER)

    _migrate_power_sensors(hass, entry)

    reg = er.async_get(hass)
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_current") == "sensor.boiler_current"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_power") == "sensor.boiler_power"


async def test_already_migrated_is_a_no_op(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _add(hass, entry, f"switcher_cloud_{DID}_current", "boiler_current", SensorDeviceClass.CURRENT)
    _add(hass, entry, f"switcher_cloud_{DID}_power", "boiler_power", SensorDeviceClass.POWER)

    _migrate_power_sensors(hass, entry)

    reg = er.async_get(hass)
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_current") == "sensor.boiler_current"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_power") == "sensor.boiler_power"


async def test_renamed_by_user_is_left_alone(hass: HomeAssistant) -> None:
    """A user who renamed the amps sensor keeps that id; only the unique ids move."""
    entry = _entry(hass)
    _add(hass, entry, f"switcher_cloud_{DID}_power", "dud_amps", SensorDeviceClass.CURRENT)
    _add(hass, entry, f"switcher_cloud_{DID}_power_w", "dud_watts", SensorDeviceClass.POWER)

    _migrate_power_sensors(hass, entry)

    reg = er.async_get(hass)
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_current") == "sensor.dud_amps"
    assert reg.async_get_entity_id("sensor", DOMAIN, f"switcher_cloud_{DID}_power") == "sensor.dud_watts"


def test_power_is_zero_while_off() -> None:
    """The off snapshot keeps the last running figure; the sensor must not."""
    from custom_components.switcher_cloud.sensor import watts

    assert watts({"on": False, "power_raw": 2693}) == 0
    assert watts({"on": True, "power_raw": 2693}) == 2693
    assert watts({"on": True, "power_raw": 0}) == 0          # thermostat open: real
    assert watts({"on": None, "power_raw": 2693}) == 2693    # unknown state: pass it on
    assert watts({"on": False}) is None                      # family without the field


async def _coordinator(hass: HomeAssistant, on: bool):
    from custom_components.switcher_cloud.const import CONF_ACCOUNT, CONF_PASSWORD
    from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ACCOUNT: "a@b.c", CONF_PASSWORD: "x"})
    entry.add_to_hass(hass)
    coord = SwitcherCloudCoordinator(hass, entry)
    coord.async_set_updated_data({DID: {"family": "on_wall", "on": on, "did_int": 1,
                                        "device_pwd": "p", "power_raw": 0}})
    return coord


async def test_switch_is_optimistic_until_the_device_answers(hass: HomeAssistant) -> None:
    """The commanded state shows before the cloud confirms; readings do not move."""
    coord = await _coordinator(hass, on=False)
    seen: list[tuple] = []
    coord.async_add_listener(lambda: seen.append(
        (coord.pending.get((DID, 0)), coord.data[DID]["on"])))

    async def fake_set(did, on, gang, run_seconds):
        assert coord.pending[(DID, 0)] is True          # shown while the command is in flight
        assert coord.data[DID]["on"] is False           # ...while the device data is untouched
        coord.async_set_updated_data({DID: {**coord.data[DID], "on": True, "power_raw": 2600}})

    coord._set_switch = fake_set
    await coord.async_set_switch(DID, True)
    assert (DID, 0) not in coord.pending
    assert seen[0] == (True, False)                     # first update: optimistic, data still off
    assert coord.data[DID]["on"] is True


async def test_failed_command_drops_the_optimistic_state(hass: HomeAssistant) -> None:
    from homeassistant.exceptions import HomeAssistantError

    coord = await _coordinator(hass, on=False)

    async def fail(did, on, gang, run_seconds):
        raise HomeAssistantError("cloud said no")

    coord._set_switch = fail
    with pytest.raises(HomeAssistantError):
        await coord.async_set_switch(DID, True)
    assert (DID, 0) not in coord.pending                # back to the device's own state
    assert coord.data[DID]["on"] is False


async def _confirm_run(hass, monkeypatch, readings):
    """Drive _send_and_confirm against a fake cloud that answers `readings` in turn."""
    import custom_components.switcher_cloud.coordinator as c

    monkeypatch.setattr(c, "CONFIRM_INTERVAL", 0.01)
    monkeypatch.setattr(c, "POWER_WAIT", 0.3)
    coord = await _coordinator(hass, on=False)
    polls = iter(readings)
    calls = []

    class Fake:
        def send_control(self, body):
            pass

        def poll(self):
            on, w = next(polls, readings[-1])
            calls.append((on, w))
            return {DID: {**coord.data[DID], "on": on, "power_raw": w}}

    coord.client = Fake()
    await coord._send_and_confirm(DID, b"", lambda s: s.get("on") is True)
    return coord, calls


async def test_confirm_waits_for_the_first_power_reading(hass, monkeypatch) -> None:
    coord, calls = await _confirm_run(
        hass, monkeypatch, [(False, 0), (True, 0), (True, 0), (True, 2600), (True, 2600)])
    assert calls == [(False, 0), (True, 0), (True, 0), (True, 2600)]   # stops at the reading
    assert coord.data[DID]["power_raw"] == 2600


async def test_confirm_gives_up_on_a_real_zero(hass, monkeypatch) -> None:
    """Thermostat open: 0 W is the truth; the wait is bounded."""
    import time
    t = time.monotonic()
    coord, calls = await _confirm_run(hass, monkeypatch, [(True, 0)])
    assert time.monotonic() - t < 2
    assert coord.data[DID]["on"] is True and coord.data[DID]["power_raw"] == 0


async def test_refused_login_raises_a_repair_and_no_reset(hass) -> None:
    import time

    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.switcher_cloud.api import SwitcherApiError

    coord = await _coordinator(hass, on=False)
    resets = []

    class Refused:
        login_rejected = (12, time.time() - 600)

        def poll(self):
            raise SwitcherApiError("timeout waiting for 0x1343")

        def reset(self):
            resets.append(1)

    coord.client = Refused()
    for _ in range(4):                                   # past RESET_AFTER_FAILURES
        with pytest.raises(UpdateFailed, match="errcode 12"):
            await coord._async_update_data()
    assert resets == []
    issue_id = f"login_rejected_{coord.config_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders["errcode"] == "12"

    class Back:
        login_rejected = None

        def poll(self):
            return {DID: {**coord.data[DID]}}

    coord.client = Back()
    await coord._async_update_data()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


class _Coord:
    run_hint: dict = {}


def _restart(clock, direction, now, shift_mono, shift_wall):
    """Save the clock, 'restart' (monotonic restarts from elsewhere), restore."""
    from custom_components.switcher_cloud.entity import LocalClock
    saved = clock.dump()
    now["mono"] += shift_mono
    now["wall"] += shift_wall
    fresh = LocalClock(direction, _Coord(), DID)
    fresh.restore(saved)
    return fresh


@pytest.mark.parametrize(("direction", "first", "expect"), [
    (-1, 1290, 1290 - 960),     # Remaining time: 21:30 at switch-on, 16 min later
    (+1, 1, 1 + 960),           # Time on: 1 s at switch-on, 16 min later
])
def test_restart_ignores_the_stale_switch_on_snapshot(monkeypatch, direction, first, expect) -> None:
    """2026-10-14: after a restart the first poll returned the switch-on
    snapshot again and the countdown jumped from 5:31 back to 21:30."""
    from custom_components.switcher_cloud import entity
    now = {"mono": 1000.0, "wall": 1_800_000_000.0}
    monkeypatch.setattr(entity.time, "monotonic", lambda: now["mono"])
    monkeypatch.setattr(entity.time, "time", lambda: now["wall"])
    st = {"on": True}
    clock = entity.LocalClock(direction, _Coord(), DID)
    clock.resync(st, first)
    now["mono"] += 950
    now["wall"] += 950
    clock.resync(st, first)                     # cloud repeats the stale copy
    clock = _restart(clock, direction, now, shift_mono=-5000, shift_wall=10)
    clock.resync(st, first)                     # first poll after the restart
    assert clock.value() == expect


def test_restart_takes_a_genuinely_new_value(monkeypatch) -> None:
    from custom_components.switcher_cloud import entity
    now = {"mono": 1000.0, "wall": 1_800_000_000.0}
    monkeypatch.setattr(entity.time, "monotonic", lambda: now["mono"])
    monkeypatch.setattr(entity.time, "time", lambda: now["wall"])
    clock = entity.LocalClock(-1, _Coord(), DID)
    clock.resync({"on": True}, 1290)
    clock = _restart(clock, -1, now, shift_mono=-5000, shift_wall=600)
    clock.resync({"on": True}, 300)             # a new run started meanwhile
    assert clock.value() == 300
    clock2 = _restart(clock, -1, now, shift_mono=0, shift_wall=30)
    clock2.resync({"on": False}, 0)             # turned off while HA was down
    assert clock2.value() == 0


async def test_failing_polls_on_a_live_session_drop_it(hass) -> None:
    """F1: the server answers every poll with an errcode; only a new login helps."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.switcher_cloud.api import SwitcherApiError

    coord = await _coordinator(hass, on=False)
    calls = []

    class Kicked:
        login_rejected = None

        def poll(self):
            raise SwitcherApiError("device list errcode=6")

        def ensure_listener(self):
            calls.append("ensure")

        def drop_session(self):
            calls.append("drop")

    coord.client = Kicked()
    for n in range(3):                                   # RESET_AFTER_FAILURES
        assert calls == []
        with pytest.raises(UpdateFailed, match="errcode=6"):
            await coord._async_update_data()
    assert calls == ["ensure", "drop"]


async def test_queued_second_command_keeps_its_optimistic_state(hass: HomeAssistant) -> None:
    """F4: ON then OFF before ON confirmed: ON finishing must not show ON again."""
    import asyncio

    coord = await _coordinator(hass, on=False)
    gates = {True: asyncio.Event(), False: asyncio.Event()}

    async def fake_set(did, on, gang, run_seconds):
        await gates[on].wait()

    coord._set_switch = fake_set
    turn_on = hass.async_create_task(coord.async_set_switch(DID, True))
    await asyncio.sleep(0)
    turn_off = hass.async_create_task(coord.async_set_switch(DID, False))
    await asyncio.sleep(0)
    gates[True].set()
    await turn_on
    assert coord.pending.get((DID, 0)) is False         # OFF is still on its way
    gates[False].set()
    await turn_off
    assert (DID, 0) not in coord.pending


async def test_water_heater_reports_celsius(hass: HomeAssistant) -> None:
    """F7: the base class needs a unit, under the old name or the native_ one."""
    from homeassistant.components.water_heater import WaterHeaterEntity
    from homeassistant.const import UnitOfTemperature

    from custom_components.switcher_cloud.water_heater import SwitcherCloudWaterHeater

    heater = SwitcherCloudWaterHeater(await _coordinator(hass, on=False), DID)
    heater.hass = hass
    native = hasattr(WaterHeaterEntity, "native_temperature_unit")
    unit = heater.native_temperature_unit if native else heater.temperature_unit
    assert unit == UnitOfTemperature.CELSIUS
    assert heater._attr_native_temperature_unit == UnitOfTemperature.CELSIUS
    assert heater.capability_attributes["min_temp"] == 43.3   # HA's 110 °F default, in °C


async def test_mix_panel_device_cannot_be_removed_while_in_the_account() -> None:
    """F5: the lines are keyed DID_Ln, the device is identified by the bare DID."""
    from types import SimpleNamespace

    from custom_components.switcher_cloud import async_remove_config_entry_device

    entry = SimpleNamespace(runtime_data=SimpleNamespace(data={
        f"{DID}_L1": {"did": DID}, f"{DID}_L2": {"did": DID}, "ffff": {"did": "ffff"}}))

    def removable(ident):
        return async_remove_config_entry_device(
            None, entry, SimpleNamespace(identifiers={(DOMAIN, ident)}))

    assert await removable(DID) is False
    assert await removable("ffff") is False
    assert await removable("gone") is True
