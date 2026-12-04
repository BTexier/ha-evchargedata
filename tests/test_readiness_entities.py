import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

CHARGER = {
    "name": "Dé",
    "power_entity": "sensor.p",
    "plug_entity": "binary_sensor.plug",
    "plugged_states": [],
    "power_threshold_w": 100,
    "gap_hours": 3,
}
VEHICLE = {
    "name": "Twingo",
    "capacity_kwh": 27.5,
    "soc_entity": "sensor.soc",
    "target_fixed": 100,
    "plug_threshold": 25,
}


@pytest.fixture
async def setup(hass):
    hass.states.async_set("sensor.p", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("binary_sensor.plug", "off")
    hass.states.async_set("sensor.soc", "63")
    entry = MockConfigEntry(
        domain="charge_board",
        options={"off_peak_price": 0.2, "peak_price": 0.2},
        subentries_data=[
            {"data": CHARGER, "subentry_type": "charger", "title": "Dé", "unique_id": None},
            {"data": VEHICLE, "subentry_type": "vehicle", "title": "Twingo", "unique_id": None},
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    vid = next(s.subentry_id for s in entry.subentries.values() if s.subentry_type == "vehicle")
    reg = er.async_get(hass)
    to_plug = reg.async_get_entity_id("binary_sensor", "charge_board", f"{vid}_to_plug")
    cost = reg.async_get_entity_id("sensor", "charge_board", f"{vid}_recharge_cost")
    return to_plug, cost


async def _set(hass, entity_id, state):
    hass.states.async_set(entity_id, state)
    await hass.async_block_till_done()


async def test_entities_created(hass, setup):
    to_plug, cost = setup
    assert to_plug is not None and hass.states.get(to_plug) is not None
    assert cost is not None and hass.states.get(cost) is not None


async def test_to_plug_below_threshold_unplugged(hass, setup):
    to_plug, _ = setup
    await _set(hass, "sensor.soc", "20")
    assert hass.states.get(to_plug).state == "on"
    await _set(hass, "sensor.soc", "30")
    assert hass.states.get(to_plug).state == "off"


async def test_to_plug_false_when_plugged(hass, setup):
    to_plug, _ = setup
    await _set(hass, "sensor.soc", "20")
    await _set(hass, "binary_sensor.plug", "on")
    st = hass.states.get(to_plug)
    assert st.state == "off"
    assert st.attributes["soc"] == 20
    assert st.attributes["threshold"] == 25


async def test_to_plug_unavailable_without_soc(hass, setup):
    to_plug, cost = setup
    await _set(hass, "sensor.soc", "unavailable")
    assert hass.states.get(to_plug).state == "unavailable"
    assert hass.states.get(cost).state == "unknown"


async def test_cost_estimate_fixed_price(hass, setup):
    _, cost = setup
    st = hass.states.get(cost)
    assert float(st.state) == pytest.approx(27.5 * 0.37 / 0.9 * 0.2, abs=0.01)
    assert st.attributes["efficiency_source"] == "default"
    assert st.attributes["price_source"] == "fixed"
    assert st.attributes["energy_kwh"] == pytest.approx(27.5 * 0.37 / 0.9, abs=0.01)


async def test_cost_zero_at_target(hass, setup):
    _, cost = setup
    await _set(hass, "sensor.soc", "100")
    assert float(hass.states.get(cost).state) == 0.0
