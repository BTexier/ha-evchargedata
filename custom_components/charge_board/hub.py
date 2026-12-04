"""Home Assistant side: reads the configured entities, feeds one tracker per charger."""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime, time, timedelta
from uuid import uuid4

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    DEFAULT_GAP_HOURS,
    DEFAULT_PLUG_THRESHOLD,
    DEFAULT_POWER_THRESHOLD_W,
    DOMAIN,
    EVENT_PREFIX,
    NOT_CHARGING_S,
    NOTIFICATIONS,
    SIGNAL_LIVE,
    SIGNAL_UPDATED,
    SUBENTRY_CHARGER,
    SUBENTRY_VEHICLE,
    TICK_SECONDS,
)
from .model import Session
from .notifications import (
    not_charging_text,
    plugged_text,
    reached_text,
    started_text,
    summary_text,
)
from .panel import URL_PATH
from .readiness import efficiency, estimate_recharge, needs_plug, tonight_price
from .rebuild import apply_default_day, assign_day_types, enrich, merge_rebuilt
from .store import SessionStore
from .target import should_cut
from .tracker import Sample, SessionTracker, TrackerEvent, TrackerSettings

LOGGER = logging.getLogger(__name__)

# Reads an entity's state: the live one (hass.states.get) or one from the history.
StateGetter = Callable[[str], State | None]

POWER_UNITS = {"W": 1.0, "kW": 1000.0}
ENERGY_UNITS = {"Wh": 0.001, "kWh": 1.0}


def parse_windows(text: str) -> list[tuple[time, time]] | None:
    """`"22:00-06:00, 12:00-14:00"` -> [(start, end), ...]; "" -> []; invalid -> None."""
    windows = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        try:
            start, end = part.split("-")
            windows.append((time.fromisoformat(start.strip()), time.fromisoformat(end.strip())))
        except ValueError:
            return None
    return windows


def in_windows(t: time, windows: list[tuple[time, time]]) -> bool:
    return any(a <= t < b if a <= b else (t >= a or t < b) for a, b in windows)


def _new_id() -> str:
    return uuid4().hex


class Hub:
    """One SessionTracker per charger subentry (charger_id = subentry_id).

    Feeds every tracker on any state change of a configured entity and every TICK_SECONDS.
    Finished sessions go to the store (which announces SIGNAL_UPDATED); after every feed,
    SIGNAL_LIVE.format(charger_id) is sent for that charger's entities.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.options = dict(entry.options)
        self.store = SessionStore(hass, entry.entry_id)
        subs = entry.subentries.values()
        self.chargers = {
            s.subentry_id: dict(s.data) for s in subs if s.subentry_type == SUBENTRY_CHARGER
        }
        self.vehicles = {
            s.subentry_id: dict(s.data) for s in subs if s.subentry_type == SUBENTRY_VEHICLE
        }
        first = next(iter(self.vehicles), None)
        self.selected: dict[str, str | None] = dict.fromkeys(self.chargers, first)
        self.trackers: dict[str, SessionTracker] = {}
        # EVChargeData turned the charger's switch off at a home objective (until unplug).
        self.cut: dict[str, bool] = {}
        self.reached: dict[str, bool] = {}  # target level announced for the open session
        # Not-charging alert, per charger: start of the current idle stretch in the expected
        # window (memory only), announced / a charge seen in the window (this plug period).
        self.idle_since: dict[str, float | None] = {}
        # Overview: 30-day consumption per vehicle -> (computed at, sessions count, value).
        self.consumption_cache: dict[str, tuple[float, int, float | None]] = {}
        self.not_charging: dict[str, bool] = {}
        self.hc_charged: dict[str, bool] = {}
        o = self.options
        self.priced = bool(o.get("price_entity")) or any(
            o.get(k) is not None for k in ("off_peak_price", "peak_price")
        )
        self._windows = parse_windows(o.get("off_peak_windows") or "") or []
        self._unsubs: list = []

    async def async_start(self) -> None:
        """Load the store and restore the trackers (no listening yet)."""
        await self.store.async_load()
        for cid, c in self.chargers.items():
            settings = TrackerSettings(
                power_threshold_w=c.get("power_threshold_w", DEFAULT_POWER_THRESHOLD_W),
                gap_hours=c.get("gap_hours", DEFAULT_GAP_HOURS),
                priced=self.priced,
            )
            saved = self.store.trackers_state.get(cid)
            self.trackers[cid] = (
                SessionTracker.from_dict(saved, settings, _new_id)
                if saved
                else SessionTracker(cid, settings, _new_id)
            )
            self.cut[cid] = bool((saved or {}).get("cut"))
            self.reached[cid] = bool((saved or {}).get("reached"))
            self.idle_since[cid] = None
            self.not_charging[cid] = bool((saved or {}).get("not_charging"))
            self.hc_charged[cid] = bool((saved or {}).get("hc_charged"))
            # ponytail: flags of a plug period that ended while HA was down are kept, which
            # can hide one alert; compare plug times if that ever matters.
        # Also drops the states of removed chargers.
        self.store.trackers_state = {cid: self._state_of(cid) for cid in self.trackers}

    @callback
    def async_start_feeding(self) -> None:
        """Subscribe and feed; called once the entities are set up, so the first feed already
        uses the restored vehicle selection (not the default one)."""
        self._unsubs = [
            async_track_state_change_event(
                self.hass, sorted(self._watched_entities()), self._on_change
            ),
            async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=TICK_SECONDS)),
        ]
        self._feed_all()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        await self.store.async_flush_trackers()

    @callback
    def _on_change(self, event: Event) -> None:
        self._feed_all()

    @callback
    def _on_tick(self, now: datetime) -> None:
        self._feed_all()

    @callback
    def _feed_all(self) -> None:
        announced = False
        for cid, tracker in self.trackers.items():
            sample = self.sample_for(cid)
            finished = tracker.feed(sample, self.vehicle_for(cid))
            if finished is not None:
                finished.fuel_price = self.fuel_price()
                finished.fuel_l100 = (self.vehicles.get(finished.vehicle_id) or {}).get("fuel_l100")
                self.entry.async_create_task(self.hass, self.store.async_add(finished))
            announced |= self._apply_target(cid, sample)
            self.store.trackers_state[cid] = self._state_of(cid)
            for event in tracker.pop_events():
                announced = True
                self._announce(cid, event)
            if self._reached_now(cid):
                announced = True
                self._announce(cid, TrackerEvent("reached", sample.t))
            if self._not_charging_now(cid, sample):
                announced = True
                self._announce(cid, TrackerEvent("not_charging", sample.t))
            async_dispatcher_send(self.hass, SIGNAL_LIVE.format(cid))
        if announced:
            # Written now, not within the save delay: a crash must not announce it twice.
            self.entry.async_create_task(self.hass, self.store.async_flush_trackers())
        else:
            self.store.async_save_trackers()

    def _state_of(self, charger_id: str) -> dict:
        return {
            **self.trackers[charger_id].to_dict(),
            "cut": self.cut.get(charger_id, False),
            "reached": self.reached.get(charger_id, False),
            "not_charging": self.not_charging.get(charger_id, False),
            "hc_charged": self.hc_charged.get(charger_id, False),
        }

    @callback
    def _reached_now(self, charger_id: str) -> bool:
        """True once per session, when a level read since the charge began meets the target.

        The car's level arrives minutes late: the value already there at plug-in belongs to
        the previous charge, hence a reading changed after the charge start.
        ponytail: a HA restart resets last_changed, so a stale level at or above the target
        just after a restart counts as fresh; keep the level's own timestamp if that shows up.
        """
        sess = self.trackers[charger_id].current
        if sess is None:
            self.reached[charger_id] = False
            return False
        if self.reached[charger_id]:
            return False
        v = self.vehicles.get(sess.vehicle_id) or {}
        st = self._state(v.get("soc_entity"))
        soc = self._number(v.get("soc_entity"))
        target = self.target_for(sess.vehicle_id)
        if None in (st, soc, target) or st.last_changed.timestamp() < sess.charge_start:
            return False
        if soc < target:
            return False
        self.reached[charger_id] = True
        return True

    @callback
    def _not_charging_now(self, charger_id: str, sample: Sample) -> bool:
        """True once per plug period, after NOT_CHARGING_S without a charge where one is expected.

        Expected: in the off-peak window, or at any time without an off-peak source. A charge
        seen in the window ends the watch for this plug period (stops after that are normal:
        full car, load shedding). An unknown power is no evidence: the stretch starts over.
        """
        if sample.plugged is None:
            # Plug sensor blip: no evidence either way, the plug period goes on.
            self.idle_since[charger_id] = None
            return False
        if not sample.plugged:
            self.idle_since[charger_id] = None
            self.not_charging[charger_id] = self.hc_charged[charger_id] = False
            return False
        if sample.off_peak is not True and self.has_off_peak_source:
            self.idle_since[charger_id] = None
            return False
        threshold = self.trackers[charger_id].settings.power_threshold_w
        if sample.power_w is not None and sample.power_w >= threshold:
            self.hc_charged[charger_id] = True
        if sample.power_w is None or self.hc_charged[charger_id]:
            self.idle_since[charger_id] = None
            return False
        since = self.idle_since[charger_id]
        if since is None:
            self.idle_since[charger_id] = sample.t
            return False
        if self.not_charging[charger_id] or sample.t - since < NOT_CHARGING_S:
            return False
        target = self.target_for(self.vehicle_for(charger_id))
        if sample.soc is not None and target is not None and sample.soc >= target:
            return False
        self.not_charging[charger_id] = True
        return True

    @callback
    def _apply_target(self, charger_id: str, sample: Sample) -> bool:
        """Cut at a home objective, switch back on at unplug; True when the state changed.

        A switch turned back on by hand stays on: no new cut before the unplug.
        """
        c = self.chargers[charger_id]
        switch = c.get("switch_entity")
        vid = self.vehicle_for(charger_id)
        target = self.target_for(vid)
        if self.cut[charger_id]:
            unplugged = sample.plugged is False
            # The car's level arrives minutes late: a cut at plug-in on the level of the
            # previous charge is undone when the real (lower) level reports.
            stale = sample.plugged and None not in (sample.soc, target) and sample.soc < target
            if not (unplugged or stale):
                return False
            if switch and self._state(switch) is None:
                return False  # unavailable (charger reconnecting): retry on the next sample
            self.cut[charger_id] = False
            if switch:
                self._switch(switch, "turn_on")
            return True
        if not should_cut(
            source=self.target_source(vid) if vid in self.vehicles else "vehicle",
            has_plug=bool(c.get("plug_entity")),
            has_switch=bool(switch),
            plugged=sample.plugged,
            soc=sample.soc,
            target=target,
            already_cut=self.cut[charger_id],
        ):
            return False
        self.cut[charger_id] = True
        LOGGER.info("EVChargeData stops %s at the home target %s %%", c["name"], target)
        self._switch(switch, "turn_off")
        self.hass.bus.async_fire(
            f"{EVENT_PREFIX}target_reached",
            {"charger_id": charger_id, "vehicle_id": vid, "soc": sample.soc, "target": target},
        )
        return True

    @callback
    def _switch(self, entity_id: str, service: str) -> None:
        async def call() -> None:
            try:
                await self.hass.services.async_call(
                    "switch", service, {"entity_id": entity_id}, blocking=True
                )
            except Exception as err:  # noqa: BLE001 - must never break recording
                LOGGER.warning("EVChargeData could not %s %s: %s", service, entity_id, err)

        self.entry.async_create_background_task(self.hass, call(), f"{DOMAIN} {service}")

    @callback
    def _announce(self, charger_id: str, event: TrackerEvent) -> None:
        """Fire charge_board_<kind> and, if enabled, notify the chosen phone."""
        charger = self.chargers[charger_id]["name"]
        vehicle_id = self.vehicle_for(charger_id)
        vehicle = self.vehicles.get(vehicle_id) or {}
        name = vehicle.get("name")
        soc = self._number(vehicle.get("soc_entity"))
        data = {
            "charger_id": charger_id,
            "charger_name": charger,
            "vehicle_id": vehicle_id if vehicle else None,
            "vehicle_name": name,
        }
        lang = "fr" if (self.hass.config.language or "").startswith("fr") else "en"
        if event.kind == "plugged":
            target = self.target_for(vehicle_id)
            data |= {"soc": soc, "target": target}
            text = lambda: plugged_text(lang, charger, name, soc, target)
        elif event.kind == "reached":
            sess = self.trackers[charger_id].current
            data |= {"soc": soc, "target": self.target_for(vehicle_id)}
            currency = self.hass.config.currency
            text = lambda: reached_text(lang, name, soc, sess, currency)
        elif event.kind == "not_charging":
            since = self.idle_since[charger_id]
            target = self.target_for(vehicle_id)
            sess = self.trackers[charger_id].current
            data |= {
                "plugged_at": sess.plugged_at if sess else None,
                "since": since,
                "soc": soc,
                "target": target,
            }
            hhmm = dt_util.as_local(dt_util.utc_from_timestamp(since)).strftime("%H:%M")
            text = lambda: not_charging_text(lang, charger, name, hhmm, soc, target)
        elif event.kind == "started":
            sess = self.trackers[charger_id].current
            data |= {"charge_start": sess.charge_start if sess else None, "soc": soc}
            text = lambda: started_text(lang, charger, name, soc)
        else:
            data["session"] = event.session.to_dict()
            currency = self.hass.config.currency
            text = lambda: summary_text(lang, charger, name, event.session, currency)
        self.hass.bus.async_fire(f"{EVENT_PREFIX}{event.kind}", data)
        service = self.options.get("notify_service")
        if service and event.kind in self.options.get("notifications", NOTIFICATIONS):
            self.entry.async_create_background_task(
                self.hass, self._async_notify(service, text), f"{DOMAIN} notify"
            )

    async def _async_notify(self, service: str, text: Callable[[], tuple[str, str]]) -> None:
        """Build the text and send it; never raises (the event is already fired)."""
        url = f"/{URL_PATH}"
        try:
            title, message = text()
            await self.hass.services.async_call(
                "notify",
                service,
                {"title": title, "message": message, "data": {"url": url, "clickAction": url}},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 - a notification must never break recording
            LOGGER.warning("EVChargeData could not notify %s: %s", service, err)

    async def async_rebuild_history(
        self, start: datetime | None = None, default_day_type: str | None = None
    ) -> dict[str, int]:
        """Replay the recorder's history through fresh trackers and keep the sessions found.

        Defaults to everything the recorder still has (its purge_keep_days). See
        rebuild.merge_rebuilt for what is added or replaced. Recorded sessions (edited ones
        too: only a label is added) get their day types from the history, then
        `default_day_type` when they still have none.
        """
        now = dt_util.utcnow()
        recorder = get_instance(self.hass)
        start = start or now - timedelta(days=recorder.keep_days)
        entities = sorted(self._watched_entities())
        found = await recorder.async_add_executor_job(
            lambda: history.get_significant_states(
                self.hass,
                # The recorder leaves out a state written exactly at the start time.
                start - timedelta(seconds=1),
                now,
                entities,
                include_start_time_state=True,
                significant_changes_only=False,
            )
        )
        states = {e: sorted(found.get(e, []), key=lambda st: st.last_updated) for e in entities}
        times = {e: [st.last_updated.timestamp() for st in sts] for e, sts in states.items()}

        def at(t: float) -> StateGetter:
            def get(entity_id: str) -> State | None:
                i = bisect_right(times.get(entity_id, []), t)
                return states[entity_id][i - 1] if i else None

            return get

        removed: list[str] = []
        added: list[Session] = []
        completed: set[str] = set()
        fuel_l100 = {vid: v.get("fuel_l100") for vid, v in self.vehicles.items()}
        for cid, live in self.trackers.items():
            tracker = SessionTracker(cid, live.settings, _new_id)
            vehicle_id = self.vehicle_for(cid)
            rebuilt = []
            t = start.timestamp()
            while t <= now.timestamp():
                when = dt_util.utc_from_timestamp(t)
                finished = tracker.feed(self.sample_for(cid, when, at(t)), vehicle_id)
                if finished is not None:
                    rebuilt.append(finished)
                t += TICK_SECONDS
            busy = live.current.charge_start if live.current else None
            recorded = [s for s in self.store.sessions if s.charger_id == cid]
            gone, new = merge_rebuilt(recorded, rebuilt, busy)
            removed += gone
            added += new
            kept = [s for s in recorded if s.id not in gone and not s.edited]
            completed |= {s.id for s in enrich(kept, rebuilt, self.fuel_price(), fuel_l100)}
            enrich(new, rebuilt, self.fuel_price(), fuel_l100)
            for s in [s for s in recorded if s.id not in gone]:
                if assign_day_types(s, lambda t: self._day_type(at(t))):
                    completed.add(s.id)
                if default_day_type and apply_default_day(s, default_day_type):
                    completed.add(s.id)
        if removed or added or completed:
            await self.store.async_replace(removed, added)
        return {"added": len(added), "replaced": len(removed), "completed": len(completed)}

    def _watched_entities(self) -> set[str]:
        keys = ("power_entity", "energy_entity", "plug_entity", "soc_entity", "odometer_entity")
        entities = {
            d[k]
            for d in (*self.chargers.values(), *self.vehicles.values())
            for k in keys
            if d.get(k)
        }
        return entities | {
            self.options[k]
            for k in ("price_entity", "off_peak_entity", "day_type_entity")
            if self.options.get(k)
        }

    async def async_km_by_month(
        self, vehicle_id: str | None, months: list[str]
    ) -> tuple[dict[str, float | None], set[str]]:
        """Distance driven per local month, from the odometer's long-term statistics, and the
        months only partly covered (the first month of the statistics: km since they began).

        ponytail: a sensor whose statistics start exactly at a month's first hour still gets
        that month marked partial.
        """
        result: dict[str, float | None] = dict.fromkeys(months)
        partial: set[str] = set()
        entity = (self.vehicles.get(vehicle_id) or {}).get("odometer_entity")
        if not entity or not months or "recorder" not in self.hass.config.components:
            return result, partial
        tz = dt_util.get_default_time_zone()
        first = datetime.strptime(months[0], "%Y-%m").replace(tzinfo=tz)
        start = (first - timedelta(days=1)).replace(day=1)  # previous month
        last = datetime.strptime(months[-1], "%Y-%m").replace(tzinfo=tz)
        end = (last + timedelta(days=32)).replace(day=1)
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            end,
            {entity},
            "month",
            None,
            {"change"},
        )
        rows = {
            datetime.fromtimestamp(r["start"], tz).strftime("%Y-%m"): r.get("change")
            for r in stats.get(entity, [])
        }
        for month in months:
            prev = (datetime.strptime(month, "%Y-%m") - timedelta(days=1)).strftime("%Y-%m")
            if month in rows:
                result[month] = rows[month]
                if prev not in rows:
                    partial.add(month)
        return result, partial

    async def async_km_between(
        self, vehicle_id: str | None, start: float, end: float
    ) -> tuple[float | None, float]:
        """Distance driven between two times, from the odometer's hourly statistics, and the
        time it really covers from: the first statistic when they began after `start`."""
        entity = (self.vehicles.get(vehicle_id) or {}).get("odometer_entity")
        if not entity or "recorder" not in self.hass.config.components:
            return None, start
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(start),
            dt_util.utc_from_timestamp(end),
            {entity},
            "hour",
            None,
            {"change"},
        )
        rows = stats.get(entity, [])
        if not rows:
            return None, start
        return sum(r.get("change") or 0.0 for r in rows), max(start, rows[0]["start"])

    def last_session_of(self, vehicle_id: str | None) -> Session | None:
        """The vehicle's most recent finished session (sessions are kept newest first)."""
        return next((s for s in self.store.sessions if s.vehicle_id == vehicle_id), None)

    def plugged_on(self, vehicle_id: str) -> str | None:
        """First plugged-in charger with this vehicle selected."""
        for cid in self.chargers:
            if self.vehicle_for(cid) == vehicle_id and self.live(cid)["state"] != "free":
                return cid
        return None

    @property
    def has_off_peak_source(self) -> bool:
        return bool(self.options.get("off_peak_entity") or self._windows)

    def readiness(self, vehicle_id: str) -> dict:
        """Plug in tonight? and the estimated cost of charging to the target tonight."""
        v = self.vehicles[vehicle_id]
        soc = self._number(v.get("soc_entity"))
        target = self.target_for(vehicle_id)
        threshold = v.get("plug_threshold", DEFAULT_PLUG_THRESHOLD)
        plugged_on = self.plugged_on(vehicle_id)
        mine = [s for s in self.store.sessions if s.vehicle_id == vehicle_id]
        capacity = v["capacity_kwh"]
        eff, eff_source = efficiency(mine, capacity)
        price, band, price_source = tonight_price(
            self.store.sessions,
            self._day_type(),
            self.has_off_peak_source,
            self.options.get("off_peak_price"),
            self.options.get("peak_price"),
        )
        energy, cost = estimate_recharge(soc, target, capacity, eff, price)
        return {
            "soc": soc,
            "target": target,
            "threshold": threshold,
            "to_plug": needs_plug(soc, threshold, plugged_on is not None),
            "plugged_on": plugged_on,
            "energy_kwh": energy,
            "cost": cost,
            "price_per_kwh": price,
            "band": band,
            "price_source": price_source,
            "efficiency": eff,
            "efficiency_source": eff_source,
        }

    def target_source(self, vehicle_id: str | None) -> str:
        """ "vehicle" (the car stops by itself) or "home" (EVChargeData cuts the charge).

        Vehicles saved before the setting: an objective entity means the car's own.
        """
        v = self.vehicles.get(vehicle_id) or {}
        return v.get("target_source") or ("vehicle" if v.get("target_entity") else "home")

    def fuel_price(self) -> float | None:
        """Price per litre: the station entity when it reads a number, else the fixed one."""
        price = self._number(self.options.get("fuel_price_entity"))
        return self.options.get("fuel_price") if price is None else price

    def target_for(self, vehicle_id: str | None) -> float | None:
        """Target level: the target entity when it reads a number, else the fixed target."""
        v = self.vehicles.get(vehicle_id) or {}
        target = self._number(v.get("target_entity"))
        return v.get("target_fixed") if target is None else target

    def vehicle_for(self, charger_id: str) -> str | None:
        return self.selected.get(charger_id)

    @callback
    def select_vehicle(self, charger_id: str, vehicle_id: str | None) -> None:
        """User choice: the remembered level belonged to the previous vehicle, forget it."""
        if vehicle_id != self.selected.get(charger_id):
            self.trackers[charger_id].reset_soc()
        self.selected[charger_id] = vehicle_id
        async_dispatcher_send(self.hass, SIGNAL_LIVE.format(charger_id))

    def sample_for(
        self, charger_id: str, now: datetime | None = None, get: StateGetter | None = None
    ) -> Sample:
        """The charger's reading now, or at `now` with `get` reading the states of that time."""
        c = self.chargers[charger_id]
        now = now or dt_util.utcnow()
        off_peak = self._off_peak(now, get)
        vehicle = self.vehicles.get(self.vehicle_for(charger_id)) or {}
        return Sample(
            t=now.timestamp(),
            power_w=self._number(c.get("power_entity"), POWER_UNITS, get),
            energy_kwh=self._number(c.get("energy_entity"), ENERGY_UNITS, get),
            plugged=self._plugged(c, get),
            price=self._price(off_peak, get),
            off_peak=off_peak,
            day_type=self._day_type(get),
            soc=self._number(vehicle.get("soc_entity"), get=get),
            odometer=self._number(vehicle.get("odometer_entity"), get=get),
        )

    def live(self, charger_id: str) -> dict:
        tracker = self.trackers[charger_id]
        sess = tracker.current
        sample = self.sample_for(charger_id)
        if sample.power_w is not None and sample.power_w > tracker.settings.power_threshold_w:
            state = "charging"
        elif sample.plugged or (sample.plugged is None and sess is not None):
            state = "plugged"
        else:
            state = "free"
        return {
            "state": state,
            "power_w": sample.power_w,
            "vehicle_id": self.vehicle_for(charger_id),
            "energy_kwh": sess.energy_kwh if sess else 0.0,
            "cost": None if not self.priced else (sess.cost if sess else 0.0),
            "session": sess.to_dict() if sess else None,
        }

    def _state(self, entity_id: str | None, get: StateGetter | None = None):
        st = (get or self.hass.states.get)(entity_id) if entity_id else None
        return None if st is None or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) else st

    def _number(
        self,
        entity_id: str | None,
        units: dict[str, float] | None = None,
        get: StateGetter | None = None,
    ) -> float | None:
        st = self._state(entity_id, get)
        if st is None:
            return None
        try:
            value = float(st.state)
        except ValueError:
            return None
        # Unknown or missing unit: assume the base unit (W, kWh).
        return value * (units or {}).get(st.attributes.get(ATTR_UNIT_OF_MEASUREMENT), 1.0)

    def _plugged(self, charger: dict, get: StateGetter | None = None) -> bool | None:
        st = self._state(charger.get("plug_entity"), get)
        if st is None:
            return None
        states = charger.get("plugged_states") or []
        return st.state in states if states else st.state == "on"

    def _off_peak(self, now: datetime, get: StateGetter | None = None) -> bool | None:
        if self.options.get("off_peak_entity"):
            st = self._state(self.options["off_peak_entity"], get)
            return None if st is None else st.state == "on"
        if self._windows:
            return in_windows(dt_util.as_local(now).time(), self._windows)
        return None

    def _day_type(self, get: StateGetter | None = None) -> str | None:
        """The contract's day type now (e.g. the Tempo colour), None when unknown."""
        st = self._state(self.options.get("day_type_entity"), get)
        return None if st is None else st.state

    def _price(self, off_peak: bool | None, get: StateGetter | None = None) -> float | None:
        o = self.options
        if o.get("price_entity"):
            return self._number(o["price_entity"], get=get)
        off, peak = o.get("off_peak_price"), o.get("peak_price")
        if off_peak is None or off is None or peak is None:
            # Without an off-peak source (or with one price only) a single price still applies.
            known = {p for p in (off, peak) if p is not None}
            return known.pop() if len(known) == 1 else None
        return off if off_peak else peak


class ChargerEntity(Entity):
    """Entity attached to a charger device; refreshed on SIGNAL_LIVE for its charger."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: Hub, charger_id: str, key: str, object_suffix: str) -> None:
        self.hub = hub
        self.charger_id = charger_id
        name = hub.chargers[charger_id]["name"]
        self._attr_translation_key = key
        self._attr_unique_id = f"{charger_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, charger_id)}, name=name)
        # French object ids as specified (select.<charger>_vehicule, ...), whatever the language.
        self.entity_id = f"{self.platform_domain}.{slugify(name)}_{object_suffix}"

    platform_domain: str

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_LIVE.format(self.charger_id), self.async_write_ha_state
            )
        )


class VehicleEntity(Entity):
    """Entity attached to a vehicle device; refreshed when its level, its target, any
    charger or the stored sessions change."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: Hub, vehicle_id: str, key: str, object_suffix: str) -> None:
        self.hub = hub
        self.vehicle_id = vehicle_id
        name = hub.vehicles[vehicle_id]["name"]
        self._attr_unique_id = f"{vehicle_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, vehicle_id)}, name=name)
        # French object ids, as for the charger entities.
        self.entity_id = f"{self.platform_domain}.{slugify(name)}_{object_suffix}"

    platform_domain: str

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        v = self.hub.vehicles[self.vehicle_id]
        watched = [e for e in (v.get("soc_entity"), v.get("target_entity")) if e]
        if watched:
            self.async_on_remove(
                async_track_state_change_event(self.hass, watched, self._on_change)
            )
        for signal in (SIGNAL_UPDATED, *(SIGNAL_LIVE.format(c) for c in self.hub.chargers)):
            self.async_on_remove(
                async_dispatcher_connect(self.hass, signal, self.async_write_ha_state)
            )

    @callback
    def _on_change(self, event: Event) -> None:
        self.async_write_ha_state()
