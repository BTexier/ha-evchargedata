import pytest

from custom_components.charge_board.model import Session, TariffSlice
from custom_components.charge_board.readiness import (
    efficiency,
    estimate_recharge,
    needs_plug,
    tonight_price,
)

CAP = 27.5


def _s(i, soc_start=40, soc_end=100, kwh=17.37, bands=None, open_=False):
    return Session(
        id=str(i),
        charger_id="c",
        soc_start=soc_start,
        soc_end=soc_end,
        energy_kwh=kwh,
        bands=bands or {},
        open=open_,
    )


def test_efficiency_default_below_three_sessions():
    assert efficiency([_s(1), _s(2)], CAP) == (0.90, "default")


def test_efficiency_measured():
    value, source = efficiency([_s(1), _s(2), _s(3)], CAP)
    assert value == pytest.approx(0.95, abs=0.005)
    assert source == "measured"


def test_efficiency_clamped():
    high = [_s(i, kwh=16.5 / 1.2) for i in range(3)]
    low = [_s(i, kwh=16.5 / 0.5) for i in range(3)]
    assert efficiency(high, CAP) == (1.0, "measured")
    assert efficiency(low, CAP) == (0.7, "measured")


def test_efficiency_ignores_open_and_small():
    sessions = [_s(1), _s(2), _s(3, open_=True), _s(4, kwh=0.5)]
    assert efficiency(sessions, CAP) == (0.90, "default")


def test_price_tempo_band():
    s = [_s(1, bands={"Bleu|hc": TariffSlice(10, 1.30)})]
    assert tonight_price(s, "Bleu", True, None, None) == (pytest.approx(0.13), "Bleu|hc", "history")


def test_price_tempo_new_colour_falls_back():
    s = [_s(1, bands={"Bleu|hc": TariffSlice(10, 1.30), "Bleu|hp": TariffSlice(5, 1.0)})]
    assert tonight_price(s, "Rouge", True, None, None) == (
        pytest.approx(0.13),
        "Rouge|hc",
        "other_day_type",
    )


def test_price_hchp():
    s = [_s(1, bands={"|hc": TariffSlice(5, 0.60)})]
    assert tonight_price(s, None, True, None, None) == (pytest.approx(0.12), "|hc", "history")
    assert tonight_price([], None, True, 0.2, 0.3) == (0.2, "|hc", "fixed")


def test_price_base():
    assert tonight_price([], None, False, None, 0.25) == (0.25, "|", "fixed")


def test_price_band_below_one_kwh_ignored():
    s = [_s(1, bands={"|hc": TariffSlice(0.5, 0.07)})]
    assert tonight_price(s, None, True, 0.2, None) == (0.2, "|hc", "fixed")


def test_price_unknown():
    assert tonight_price([], None, True, None, None) == (None, "|hc", None)


def test_estimate():
    energy, cost = estimate_recharge(63, 100, CAP, 0.95, 0.1356)
    assert energy == pytest.approx(10.71, abs=0.01)
    assert cost == pytest.approx(1.45, abs=0.01)


def test_estimate_above_target():
    assert estimate_recharge(90, 80, CAP, 0.9, 0.13) == (0.0, 0.0)


def test_estimate_unknown():
    assert estimate_recharge(None, 100, CAP, 0.9, 0.13) == (None, None)
    energy, cost = estimate_recharge(50, 100, CAP, 0.9, None)
    assert energy == pytest.approx(15.28, abs=0.01)
    assert cost is None


def test_needs_plug():
    assert needs_plug(24, 25, False) is True
    assert needs_plug(25, 25, False) is False
    assert needs_plug(10, 25, True) is False
    assert needs_plug(None, 25, False) is None
