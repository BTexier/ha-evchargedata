"""Should the car be plugged in tonight, and what would the recharge cost (pure functions)."""

from __future__ import annotations

from .model import Session, band_key, legacy_bands

DEFAULT_EFFICIENCY = 0.90
MIN_EFFICIENCY_SESSIONS = 3
EFFICIENCY_RANGE = (0.70, 1.00)
# A band's average price is trusted from this much energy with a known cost.
MIN_BAND_KWH = 1.0


def efficiency(sessions: list[Session], capacity_kwh: float) -> tuple[float, str]:
    """Battery energy over charger energy on finished sessions with both levels."""
    usable = [
        s
        for s in sessions
        if not s.open
        and s.soc_start is not None
        and s.soc_end is not None
        and s.soc_end > s.soc_start
        and s.energy_kwh >= 1
    ]
    if len(usable) < MIN_EFFICIENCY_SESSIONS:
        return DEFAULT_EFFICIENCY, "default"
    battery = sum((s.soc_end - s.soc_start) / 100 * capacity_kwh for s in usable)
    charger = sum(s.energy_kwh for s in usable)
    low, high = EFFICIENCY_RANGE
    return min(high, max(low, battery / charger)), "measured"


def _average(sessions: list[Session], match) -> float | None:
    kwh = cost = 0.0
    for s in sessions:
        for key, part in (s.bands or legacy_bands(s)).items():
            if match(key) and part.cost is not None:
                kwh += part.kwh
                cost += part.cost
    return cost / kwh if kwh >= MIN_BAND_KWH else None


def tonight_price(
    sessions: list[Session],
    day: str | None,
    has_off_peak: bool,
    off_peak_price: float | None,
    peak_price: float | None,
) -> tuple[float | None, str | None, str | None]:
    """Price per kWh for a charge tonight: (price, band, source)."""
    band = band_key(day, True if has_off_peak else None)
    price = _average(sessions, lambda k: k == band)
    if price is not None:
        return price, band, "history"
    if day:
        price = _average(sessions, lambda k: k.endswith("|hc"))
        if price is not None:
            return price, band, "other_day_type"
    if has_off_peak and off_peak_price is not None:
        return off_peak_price, band, "fixed"
    known = {p for p in (off_peak_price, peak_price) if p is not None}
    if len(known) == 1:
        return known.pop(), band, "fixed"
    return None, band, None


def estimate_recharge(
    soc: float | None,
    target: float | None,
    capacity_kwh: float,
    eff: float,
    price: float | None,
) -> tuple[float | None, float | None]:
    """Charger energy (kWh) and cost to go from soc to target."""
    if soc is None or target is None:
        return None, None
    energy = max(0.0, target - soc) / 100 * capacity_kwh / eff
    return energy, (energy * price if price is not None else None)


def needs_plug(soc: float | None, threshold: float, plugged: bool) -> bool | None:
    if soc is None:
        return None
    return False if plugged else soc < threshold
