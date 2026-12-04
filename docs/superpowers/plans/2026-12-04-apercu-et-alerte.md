# EVChargeData 0.8.0 — Aperçu « brancher ce soir », alerte « pas de charge » — plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Afficher dans l'Aperçu s'il faut brancher ce soir, l'autonomie et le coût estimé de la recharge (via deux entités par véhicule), alerter quand une charge attendue ne démarre pas, et corriger le panneau sur mobile.

**Architecture:** Calculs purs dans un nouveau module `readiness.py` (testé sans HA), appelés par le hub ; deux entités par véhicule (`binary_sensor`, `sensor`) ; la commande websocket `overview` renvoie ces valeurs, le panneau les affiche sans recalcul. L'alerte est un compteur tenu par le hub à chaque relevé (30 s).

**Tech Stack:** Python (intégration HA, pytest + pytest-homeassistant-custom-component, Ruff), TypeScript/Lit (panneau, vitest, esbuild via `frontend/build.mjs`).

**Spec:** `docs/superpowers/specs/2026-12-04-apercu-et-alerte-design.md`

## Global Constraints

- HA 2026.10+ en production ; CI Python 3.13 / HA 2026.2 ; pas de nouvelle dépendance.
- Domaine technique inchangé : `charge_board`. Version **0.8.0** (`manifest.json`).
- Textes en français et en anglais (`strings.json`, `translations/fr.json`, `translations/en.json`, `frontend/src/i18n.ts`).
- Seuil par défaut **25 %** ; rendement par défaut **0,90**, mesuré seulement avec **≥ 3** sessions, borné **[0,70 ; 1,00]** ; tranche retenue seulement si **≥ 1 kWh** avec coût ; délai d'alerte **10 min** (constante `NOT_CHARGING_S = 600`).
- EVChargeData ne pilote jamais le chargeur pour cette fonctionnalité.
- Le coût s'affiche toujours précédé de « ~ ». Mieux vaut « — » qu'un chiffre sans base.
- Les trois formules de tarif doivent marcher : prix unique (Base), HC/HP, Tempo (types de jour).
- Commits sans ligne `Co-Authored-By`.

## Review Focus

1. **Capteur de batterie indisponible** (voiture endormie, API Renault en panne) : `a_brancher` indisponible, coût inconnu, aucune exception ; le badge disparaît. → test Task 2.
2. **Premier jour blanc ou rouge** (aucune session dans cette couleur) : repli sur la moyenne de toutes les tranches `*|hc`, `price_source = other_day_type`. → test Task 1.
3. **Niveau actuel au-dessus du visé** (visé baissé à 80 % alors que la batterie est à 90 %) : énergie 0, coût 0, pas d'alerte. → tests Task 1 et Task 3.
4. **Coupure de la puissance en pleine nuit** (capteur `unavailable` 15 min puis retour à 0 W) : pas d'alerte pendant l'indisponibilité, le compteur repart de zéro au retour. → test Task 3.
5. **Débranché puis rebranché la même nuit** : nouvelle période de branchement, une nouvelle alerte possible. → test Task 3.

---

### Task 1: Calculs purs — rendement, prix de la nuit, estimation

**Files:**
- Create: `custom_components/charge_board/readiness.py`
- Test: `tests/test_readiness.py`

**Interfaces:**
- Consumes: `model.Session`, `model.TariffSlice`, `model.band_key`, `model.legacy_bands` (pour les sessions sans `bands`).
- Produces:
  - `DEFAULT_EFFICIENCY = 0.90`, `MIN_EFFICIENCY_SESSIONS = 3`
  - `efficiency(sessions: list[Session], capacity_kwh: float) -> tuple[float, str]` → `(valeur, "measured" | "default")`. Sessions retenues : `open` faux, `soc_start` et `soc_end` non nuls, `soc_end > soc_start`, `energy_kwh >= 1`. Valeur = Σ (soc_end − soc_start)/100 × capacité / Σ energy_kwh, bornée [0,70 ; 1,00].
  - `tonight_price(sessions: list[Session], day: str | None, has_off_peak: bool, off_peak_price: float | None, peak_price: float | None) -> tuple[float | None, str | None, str | None]` → `(prix, bande, source)`, source ∈ `"history" | "other_day_type" | "fixed" | None`. Bande = `band_key(day, True if has_off_peak else None)`. Ordre : bande exacte (≥ 1 kWh avec coût) ; si `day` : toutes les bandes finissant par `|hc` ; `off_peak_price` (si `has_off_peak`) ; prix fixe unique (un seul des deux renseigné, ou les deux égaux) ; sinon `(None, bande, None)`.
  - `estimate_recharge(soc: float | None, target: float | None, capacity_kwh: float, eff: float, price: float | None) -> tuple[float | None, float | None]` → `(énergie chargeur kWh, coût)` ; `(None, None)` si `soc` ou `target` inconnu ; énergie 0 et coût 0 si `soc >= target` ; coût None si `price` None.
  - `needs_plug(soc: float | None, threshold: float, plugged: bool) -> bool | None` → None si `soc` None, False si `plugged`, sinon `soc < threshold`.

- [ ] **Step 1: Write the failing tests** in `tests/test_readiness.py` :
  - `test_efficiency_default_below_three_sessions` : 2 sessions valides → `(0.90, "default")`.
  - `test_efficiency_measured` : 3 sessions, chacune 40→100 % sur 27,5 kWh (16,5 kWh batterie) et 17,37 kWh chargeur → valeur `≈ 0.95` (`pytest.approx(0.95, abs=0.005)`), `"measured"`.
  - `test_efficiency_clamped` : sessions donnant 1,2 → 1.00 ; donnant 0,5 → 0.70.
  - `test_efficiency_ignores_open_and_small` : session `open=True` ou `energy_kwh=0.5` non comptée.
  - `test_price_tempo_band` : sessions avec `bands={"Bleu|hc": TariffSlice(10, 1.30)}` → `tonight_price(s, "Bleu", True, None, None) == (0.13, "Bleu|hc", "history")`.
  - `test_price_tempo_new_colour_falls_back` : seulement `Bleu|hc` connue, `day="Rouge"` → `(0.13, "Rouge|hc", "other_day_type")`.
  - `test_price_hchp` : `bands={"|hc": TariffSlice(5, 0.60)}`, `day=None` → `(0.12, "|hc", "history")` ; sans historique et `off_peak_price=0.2` → `(0.2, "|hc", "fixed")`.
  - `test_price_base` : `has_off_peak=False`, `off_peak_price=None`, `peak_price=0.25` → `(0.25, "|", "fixed")`.
  - `test_price_band_below_one_kwh_ignored` : `TariffSlice(0.5, 0.07)` seule → repli.
  - `test_price_unknown` : rien → `(None, "|hc", None)`.
  - `test_estimate` : `estimate_recharge(63, 100, 27.5, 0.95, 0.1356)` → énergie `≈ 10.71`, coût `≈ 1.45` (abs 0.01).
  - `test_estimate_above_target` : `estimate_recharge(90, 80, 27.5, 0.9, 0.13) == (0.0, 0.0)`.
  - `test_estimate_unknown` : soc None → `(None, None)` ; price None → coût None.
  - `test_needs_plug` : `(24, 25, False) → True`, `(25, 25, False) → False`, `(10, 25, True) → False`, `(None, 25, False) → None`.

- [ ] **Step 2: Run** `pytest tests/test_readiness.py -v` — Expected: FAIL (`ModuleNotFoundError: readiness`).
- [ ] **Step 3: Implement** the four functions in `readiness.py` with the signatures above. Pour les sessions sans `bands`, utiliser `legacy_bands(s)`.
- [ ] **Step 4: Run** `pytest tests/test_readiness.py -v && ruff check custom_components tests` — Expected: PASS, aucune erreur Ruff.
- [ ] **Step 5: Commit** `git add custom_components/charge_board/readiness.py tests/test_readiness.py && git commit -m "feat: recharge readiness calculations (efficiency, tonight's price, estimate)"`

---

### Task 2: Option seuil + deux entités par véhicule

**Files:**
- Modify: `custom_components/charge_board/config_flow.py` (`VEHICLE_SCHEMA` : `vol.Optional("plug_threshold", default=25): _number(1, "%", 100)`)
- Modify: `custom_components/charge_board/hub.py` (méthodes ci-dessous)
- Create: `custom_components/charge_board/binary_sensor.py`
- Modify: `custom_components/charge_board/sensor.py` (nouvelle classe)
- Modify: `custom_components/charge_board/__init__.py` (`PLATFORMS` + `Platform.BINARY_SENSOR`)
- Modify: `strings.json`, `translations/fr.json`, `translations/en.json` (champ `plug_threshold`, entités `to_plug` « À brancher » / "To plug in", `recharge_cost` « Coût estimé de la recharge » / "Estimated recharge cost")
- Test: `tests/test_readiness_entities.py`, `tests/test_config_flow.py`

**Interfaces:**
- Consumes: Task 1 (`efficiency`, `tonight_price`, `estimate_recharge`, `needs_plug`).
- Produces (hub) :
  - `Hub.plugged_on(vehicle_id: str) -> str | None` : id du premier chargeur branché (`hub.live(cid)["state"]` dans les états branchés) dont `vehicle_for(cid) == vehicle_id`.
  - `Hub.readiness(vehicle_id: str) -> dict` avec les clés `soc`, `target`, `threshold`, `to_plug`, `plugged_on`, `energy_kwh`, `cost`, `price_per_kwh`, `band`, `price_source`, `efficiency`, `efficiency_source`. Type de jour : `self._day_type()` ; « a une source HC » : option `off_peak_entity` ou `off_peak_windows` renseignée.
  - Entités : `binary_sensor` unique_id `f"{vehicle_id}_to_plug"`, translation_key `to_plug`, attributs `soc`, `threshold` ; `sensor` unique_id `f"{vehicle_id}_recharge_cost"`, translation_key `recharge_cost`, `device_class` MONETARY, unité = devise HA, 2 décimales, attributs `energy_kwh`, `price_per_kwh`, `band`, `efficiency`, `efficiency_source`, `price_source`. Mises à jour sur changement d'état du capteur de batterie et de la cible (même mécanisme que `VehicleConsumptionSensor`), sur `SIGNAL_LIVE` de chaque chargeur et sur `SIGNAL_UPDATED`. `available` faux si `to_plug` vaut None (binary_sensor).

- [ ] **Step 1: Write the failing tests** (fixture comme `tests/test_hub.py::setup` : Twingo 27,5 kWh, `sensor.soc`, options `off_peak_price: 0.2, peak_price: 0.2`) :
  - `test_entities_created` : `binary_sensor.twingo_a_brancher` et `sensor.twingo_cout_estime_de_la_recharge` existent (ids réels obtenus via le registre par unique_id, ne pas coder l'entity_id en dur si la traduction change).
  - `test_to_plug_below_threshold_unplugged` : soc 20, prise `off` → `on` ; soc 30 → `off`.
  - `test_to_plug_false_when_plugged` : soc 20, prise `on` → `off`, attribut `soc == 20`.
  - `test_to_plug_unavailable_without_soc` : `sensor.soc` = `unavailable` → état `unavailable` ; le coût → `unknown`.
  - `test_cost_estimate_fixed_price` : soc 63, cible 100, aucune session → coût `≈ 27.5*0.37/0.9*0.2 = 2.26`, attributs `efficiency_source == "default"`, `price_source == "fixed"`.
  - `test_cost_zero_at_target` : soc 100 → `0.0`.
  - `test_threshold_option_default` (dans `test_config_flow.py`) : sous-formulaire véhicule sans `plug_threshold` → donnée enregistrée `25`.
- [ ] **Step 2: Run** `pytest tests/test_readiness_entities.py tests/test_config_flow.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** l'option, `Hub.plugged_on`, `Hub.readiness`, les deux entités et la plateforme.
- [ ] **Step 4: Run** `pytest -q && ruff check custom_components tests` — Expected: toute la suite PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: per-vehicle 'to plug in' and estimated recharge cost entities"` (fichiers ci-dessus).

---

### Task 3: Alerte « branchée mais pas de charge »

**Files:**
- Modify: `custom_components/charge_board/const.py` (`NOTIFICATIONS` + `"not_charging"` ; `NOT_CHARGING_S = 600`)
- Modify: `custom_components/charge_board/hub.py` (`_feed_all`, `_state_of`, restauration, `_announce`)
- Modify: `custom_components/charge_board/notifications.py` (`not_charging_text`, textes fr/en)
- Modify: `strings.json`, `translations/*.json` (option `notifications` : libellé `not_charging`)
- Test: `tests/test_hub.py`, `tests/test_notifications.py`

**Interfaces:**
- Consumes: `Sample` (`plugged`, `power_w`, `off_peak`), `Hub.target_for`, `Hub._announce`.
- Produces:
  - État par chargeur dans le hub : `self.idle_since: dict[str, float | None]` (mémoire seulement), `self.not_charging: dict[str, bool]` (sauvegardé dans `_state_of` sous la clé `"not_charging"`, restauré comme `"reached"`), `self.hc_charged: dict[str, bool]` (sauvegardé sous `"hc_charged"`).
  - `Hub._not_charging_now(charger_id: str, sample: Sample) -> bool` appelé dans `_feed_all` à côté de `_reached_now` ; en cas de vrai, `self._announce(cid, TrackerEvent("not_charging", sample.t))`.
  - Règles (spec 4.6) : si `sample.plugged` n'est pas vrai → remettre `idle_since`, `not_charging`, `hc_charged` à zéro/faux. « Fenêtre attendue » = `sample.off_peak is True`, ou pas de source HC (`sample.off_peak is None` et aucune option `off_peak_entity`/`off_peak_windows`). Si fenêtre et `power_w >= power_threshold_w` → `hc_charged = True`. Si `power_w is None` ou hors fenêtre ou charge en cours → `idle_since = None`. Sinon `idle_since = idle_since or sample.t`. Alerte si `not not_charging and not hc_charged and sample.t - idle_since >= NOT_CHARGING_S` et (soc inconnu, ou cible inconnue, ou soc < cible) ; puis `not_charging = True`.
  - Événement `charge_board_not_charging` : données communes de `_announce` + `plugged_at` (début de la session/branchement du tracker si connu, sinon None) + `since` (= `idle_since`) + `soc`, `target`.
  - `not_charging_text(lang: str, charger: str, vehicle: str | None, since: float, soc: float | None, target: float | None) -> tuple[str, str]`. Copie fr : titre « {vehicle} branchée sans charger » / sans véhicule « Voiture branchée sans charger » ; corps « Aucune charge depuis {HH:MM} · {charger} · Batterie 63 % → 100 % ». En : "{vehicle} plugged in but not charging" / "Car plugged in but not charging" ; "No charge since {HH:MM} · {charger} · Battery 63 % → 100 %". Heure locale de HA.

- [ ] **Step 1: Write the failing tests** (`freezer` + `_run` de `tests/test_hub.py`, options avec `off_peak_windows: "22:00-06:00"`, puissance `sensor.p`, capture de l'événement avec `async_capture_events(hass, "charge_board_not_charging")`) :
  - `test_not_charging_after_ten_minutes_in_off_peak` : 22:41 prise `on`, `sensor.p` = 0, soc 63 ; après 9 min 30 → 0 événement ; après 10 min → 1 événement, `since` = 22:41.
  - `test_plugged_before_off_peak_counts_from_window_start` : branché 21:00, 0 W → aucun événement à 21:59 ; un à 22:10.
  - `test_no_alert_when_charging_started_in_window` : 22:00–22:05 à 2200 W, puis 0 W pendant 30 min → 0 événement.
  - `test_no_alert_when_full` : soc 100, cible 100 → 0 événement.
  - `test_no_alert_while_power_unknown` : `sensor.p` `unavailable` 15 min → 0 ; retour à 0 W → événement 10 min **après le retour**.
  - `test_once_per_plug_period_and_again_after_replug` : 1 événement, encore 30 min → toujours 1 ; débranché puis rebranché → 2e événement 10 min plus tard.
  - `test_no_alert_twice_after_reload` : alerte émise, rechargement de l'entrée, 20 min de plus → toujours 1.
  - `test_base_tariff_counts_from_plug` : options sans source HC (`off_peak_price`/`peak_price` 0.2 seulement) → événement 10 min après le branchement, à toute heure.
  - `tests/test_notifications.py::test_not_charging_text` : fr avec véhicule, fr sans véhicule, en → titres et corps exacts ci-dessus.
- [ ] **Step 2: Run** `pytest tests/test_hub.py tests/test_notifications.py -v -k "not_charging or plug or base_tariff"` — Expected: FAIL.
- [ ] **Step 3: Implement** selon l'interface ci-dessus.
- [ ] **Step 4: Run** `pytest -q && ruff check custom_components tests` — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: notify when a plugged-in car does not charge in the expected window"`

---

### Task 4: Websocket — véhicules dans l'Aperçu

**Files:**
- Modify: `custom_components/charge_board/websocket_api.py` (`overview`, factoriser l'autonomie de `vehicle`)
- Test: `tests/test_websocket.py`

**Interfaces:**
- Consumes: `Hub.readiness` (Task 2).
- Produces: `async def _autonomy(hub: Hub, vid: str, now: float) -> float | None` (code actuel de `vehicle`, réutilisé par les deux commandes). La réponse `overview` remplace `"vehicles": [{id, name}]` par une liste d'objets `{id, name, soc, target, threshold, to_plug, plugged_on, autonomy_km, energy_kwh, cost, band, price_source}` ; les autres clés restent (le filtre véhicule du panneau lit `id`/`name`, inchangés).

- [ ] **Step 1: Write the failing test** `test_overview_includes_vehicle_readiness` : soc 20, débranché → `vehicles[0]["to_plug"] is True`, `"cost"` non nul, `"autonomy_km"` présent (None sans compteur). Et `test_vehicle_tab_autonomy_unchanged` : la commande `vehicle` renvoie la même `autonomy_km` qu'avant (valeur du test existant).
- [ ] **Step 2: Run** `pytest tests/test_websocket.py -v` — Expected: FAIL sur le nouveau test.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `pytest -q` — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "feat: overview returns each vehicle's readiness and autonomy"`

---

### Task 5: Panneau — Aperçu pleine largeur, cartes véhicule, correctifs mobiles

**Files:**
- Modify: `frontend/src/api.ts` (type `OverviewVehicle` reprenant les clés de Task 4)
- Modify: `frontend/src/overview.ts` (cartes véhicule en tête, grille en une colonne pleine largeur, bord de carte)
- Modify: `frontend/src/format.ts` (`readinessBadge`, `formatBand`)
- Modify: `frontend/src/i18n.ts` (clés `plug_tonight` « Brancher ce soir » / "Plug in tonight", `no_need` « Pas besoin » / "No need", `plugged_badge` « Branchée » / "Plugged in", `charging_badge` « En charge » / "Charging", `recharge_to` « Recharge jusqu'à {target} : ~{energy} · ~{cost} » / "Charge to {target}: ~{energy} · ~{cost}", `battery_full` « Batterie pleine » / "Battery full", `hc` « HC » / "off-peak")
- Modify: `frontend/src/panel.ts` (en-tête, onglets)
- Modify: les 6 `customElements.define` (`overview.ts`, `panel.ts`, `sessions.ts`, `session-detail.ts`, `stats.ts`, `vehicles.ts`)
- Rebuild: `custom_components/charge_board/frontend/charge-board-panel.js` via `cd frontend && npm run build`
- Test: `frontend/test/format.test.ts`

**Interfaces:**
- Consumes: réponse `overview` de Task 4.
- Produces:
  - `readinessBadge(v: OverviewVehicle, chargerState?: string): "plug_tonight" | "no_need" | "plugged_badge" | "charging_badge" | null` : `plugged_on` non nul → `"charging_badge"` si l'état du chargeur est `charging`, sinon `"plugged_badge"` ; `to_plug === true` → `"plug_tonight"` ; `false` → `"no_need"` ; `null` → `null`.
  - `formatBand(band: string | null, label: (day: string) => string): string | null` : `"Bleu|hc"` → « HC Bleu » (libellé du jour tel que l'onglet Statistiques l'affiche) ; `"|hc"` → « HC » ; `"|"` ou null → null.
  - Mise en page : sketch de la spec 4.5 ; ligne coût masquée si `cost` null ; « Batterie pleine » si `energy_kwh === 0`.
  - `customElements.get(name) || customElements.define(name, Class)` pour les 6 éléments.
  - En-tête : **d'abord vérifier** dans le frontend HA (`home-assistant/frontend`, `src/layouts/hass-tabs-subpage.ts` ou équivalent de la version 2026.10) si `env(safe-area-inset-top)` est appliqué par le conteneur ; aligner `panel.ts` sur ce que fait HA (probablement : retirer le `padding-top` du `header`). Noter la source vérifiée dans le message de commit.
  - Onglets : sous 600 px de large, `padding` horizontal réduit et police 13 px pour que les 4 tiennent sur 375 px ; garder `overflow-x: auto`.
  - Carte : bord d'état gauche `border-left: 3px solid var(--state)` avec `border-radius` de la carte inchangé ailleurs, sans arrondi épais visible (remplacer la technique actuelle si c'est un pseudo-élément arrondi).

- [ ] **Step 1: Write the failing tests** dans `frontend/test/format.test.ts` : `readinessBadge` (4 cas + `null`) ; `formatBand("Bleu|hc", d => d) === "HC Bleu"`, `formatBand("|hc", …) === "HC"`, `formatBand("|", …) === null`.
- [ ] **Step 2: Run** `cd frontend && npx vitest run` — Expected: FAIL.
- [ ] **Step 3: Implement** fonctions, rendu, i18n, correctifs.
- [ ] **Step 4: Run** `cd frontend && npx vitest run && npx tsc --noEmit && npm run build` — Expected: tests PASS, aucune erreur de type, bundle régénéré.
- [ ] **Step 5: Commit** `git commit -m "feat: overview vehicle cards (plug in tonight, autonomy, estimated cost); mobile header, tabs and card fixes"` (sources + bundle).

---

### Task 6: Version 0.8.0 et documentation

**Files:**
- Modify: `custom_components/charge_board/manifest.json` (`"version": "0.8.0"`)
- Modify: `README.md` (section entités : les deux nouvelles ; notifications : `not_charging`, à cocher dans les options ; option véhicule `plug_threshold`)

- [ ] **Step 1: Run** la suite complète : `pytest -q && ruff check . && (cd frontend && npx vitest run)` — Expected: PASS.
- [ ] **Step 2: Commit** `git commit -m "chore: release 0.8.0"`. Pas de push ni de release sans accord de Baptiste.
