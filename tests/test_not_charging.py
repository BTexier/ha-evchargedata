"""Alert when a plugged-in car does not charge in the window a charge is expected."""

from datetime import datetime

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

CHARGER = {
    "name": "Dé",
    "power_entity": "sensor.p",
    "plug_entity": "binary_sensor.plug",
    "plugged_states": [],
    "power_threshold_w": 100,
    "gap_hours": 3,
}
VEHICLE = {"name": "Twingo", "capacity_kwh": 27.5, "soc_entity": "sensor.soc", "target_fixed": 100}
HC = {"off_peak_price": 0.13, "peak_price": 0.17, "off_peak_windows": "22:00-06:00"}
BASE = {"off_peak_price": 0.2, "peak_price": 0.2}


def _at(hour, minute):
    return dt_util.as_utc(
        datetime(2026, 12, 3, hour, minute, tzinfo=dt_util.get_default_time_zone())
    )


async def _start(hass, freezer, options, hour, minute, plugged="on", power="0", soc="63"):
    freezer.move_to(_at(hour, minute))
    hass.states.async_set("sensor.p", power, {"unit_of_measurement": "W"})
    hass.states.async_set("binary_sensor.plug", plugged)
    hass.states.async_set("sensor.soc", soc)
    entry = MockConfigEntry(
        domain="charge_board",
        options=options,
        subentries_data=[
            {"data": CHARGER, "subentry_type": "charger", "title": "Dé", "unique_id": None},
            {"data": VEHICLE, "subentry_type": "vehicle", "title": "Twingo", "unique_id": None},
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, async_capture_events(hass, "charge_board_not_charging")


async def _run(hass, freezer, seconds):
    for _ in range(seconds // 30):
        freezer.tick(30)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def _set(hass, entity_id, state, attrs=None):
    hass.states.async_set(entity_id, state, attrs or {})
    await hass.async_block_till_done()


async def test_not_charging_after_ten_minutes_in_off_peak(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 41)
    await _run(hass, freezer, 570)
    assert events == []
    await _run(hass, freezer, 60)
    assert len(events) == 1
    assert events[0].data["since"] == pytest.approx(_at(22, 41).timestamp(), abs=31)
    assert events[0].data["soc"] == 63
    assert events[0].data["target"] == 100


async def test_plugged_before_off_peak_counts_from_window_start(hass, freezer):
    _, events = await _start(hass, freezer, HC, 21, 0)
    await _run(hass, freezer, 59 * 60)
    assert events == []
    await _run(hass, freezer, 11 * 60)
    assert len(events) == 1


async def test_no_alert_when_charging_started_in_window(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 0, power="2200")
    await _run(hass, freezer, 300)
    await _set(hass, "sensor.p", "0", {"unit_of_measurement": "W"})
    await _run(hass, freezer, 30 * 60)
    assert events == []


async def test_no_alert_when_full(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 41, soc="100")
    await _run(hass, freezer, 20 * 60)
    assert events == []


async def test_no_alert_while_power_unknown(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 41, power="unavailable")
    await _run(hass, freezer, 15 * 60)
    assert events == []
    await _set(hass, "sensor.p", "0", {"unit_of_measurement": "W"})
    await _run(hass, freezer, 9 * 60)
    assert events == []
    await _run(hass, freezer, 90)
    assert len(events) == 1


async def test_once_per_plug_period_and_again_after_replug(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 41)
    await _run(hass, freezer, 40 * 60)
    assert len(events) == 1
    await _set(hass, "binary_sensor.plug", "off")
    await _run(hass, freezer, 60)
    await _set(hass, "binary_sensor.plug", "on")
    await _run(hass, freezer, 11 * 60)
    assert len(events) == 2


async def test_no_alert_twice_after_reload(hass, freezer):
    entry, events = await _start(hass, freezer, HC, 22, 41)
    await _run(hass, freezer, 11 * 60)
    assert len(events) == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _run(hass, freezer, 20 * 60)
    assert len(events) == 1


async def test_base_tariff_counts_from_plug(hass, freezer):
    _, events = await _start(hass, freezer, BASE, 15, 0)
    await _run(hass, freezer, 9 * 60)
    assert events == []
    await _run(hass, freezer, 90)
    assert len(events) == 1


async def test_plug_sensor_blip_keeps_the_plug_period(hass, freezer):
    _, events = await _start(hass, freezer, HC, 22, 41)
    await _run(hass, freezer, 11 * 60)
    assert len(events) == 1
    await _set(hass, "binary_sensor.plug", "unavailable")
    await _run(hass, freezer, 60)
    await _set(hass, "binary_sensor.plug", "on")
    await _run(hass, freezer, 20 * 60)
    assert len(events) == 1
