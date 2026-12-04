# EVChargeData 0.8.0 — Aperçu « brancher ce soir », alerte « pas de charge », correctifs mobiles

Date : 2026-12-04. Statut : relu, à valider par Baptiste.

## 1. Intention

- **Aperçu** : aujourd'hui l'onglet ne montre qu'une carte chargeur « Libre · dernière session » hors
  charge, c'est-à-dire presque tout le temps. Baptiste veut y lire d'un coup d'œil **s'il doit brancher
  ce soir**, **l'autonomie**, et **combien coûtera la recharge**. Les cartes prennent toute la largeur.
- **Alerte « branchée mais pas de charge »** : le 03/12, la Twingo branchée à 22:41 en heures creuses n'a
  pas chargé (bug de l'intégration du chargeur, voir la fiche Chargeur VE). Rien ne l'a signalé. EVChargeData
  doit prévenir, quel que soit le matériel.
- **Mobile** : espace vide en haut de la page dans l'app Home Assistant (iPhone), onglets coupés
  (« STATISTIQUES » dépasse sans indice de défilement), bord gauche épais et arrondi de la carte.
- **Erreur après mise à jour** : « charge-board-overview has already been used » si un onglet était
  ouvert sur l'ancien panneau.

## 2. Objectifs, non-objectifs, anti-objectifs

Objectifs :
- deux entités par véhicule, utilisables hors du panneau (dashboards, automatisations) ;
- un Aperçu utile hors charge, inchangé dans son contenu pendant une charge ;
- une notification quand une charge attendue ne démarre pas.

Non-objectifs :
- piloter le chargeur (pas de relance automatique de la charge : EVChargeData lit, il ne pilote pas) ;
- prévoir les trajets du lendemain ; la règle est un seuil de batterie ;
- notification de rappel « branche ce soir » : faisable par une automatisation HA sur le nouveau
  `binary_sensor`, pas dans l'intégration.

Anti-objectifs :
- une alerte qui sonne pour une voiture pleine ou en dehors des heures où la charge est attendue ;
- un coût estimé affiché sans base fiable (mieux vaut « — » qu'un chiffre inventé).

## 3. Approches considérées

- **A. Calculs dans le panneau** : plus petit, mais l'information reste enfermée dans le panneau.
- **B. Calculs dans l'intégration, exposés en entités** (choisie par Baptiste) : réutilisable dans HA,
  testée en Python comme le reste ; le panneau affiche.

## 4. Conception

### 4.1 Nouvelle option véhicule

- `plug_threshold` (%, 1–100), défaut **25**, dans le sous-formulaire véhicule (`VEHICLE_SCHEMA`).
  Traductions fr/en.

### 4.2 `binary_sensor.<véhicule>_a_brancher` (« À brancher »)

- **Vrai** si niveau de batterie < `plug_threshold` **et** le véhicule n'est branché sur aucun chargeur
  (chargeur dont le véhicule sélectionné est celui-ci et qui est branché).
- **Faux** sinon. **Indisponible** si le véhicule n'a pas de capteur de batterie ou s'il ne lit pas un nombre.
- Attributs : `soc`, `threshold`.
- Plusieurs chargeurs : « branché » si au moins un chargeur branché a ce véhicule sélectionné ;
  `plugged_on` = le premier trouvé (décision de Claude).
- Nouvelle plateforme `binary_sensor` ; mis à jour sur changement d'état du capteur de batterie et sur
  `SIGNAL_LIVE` (branchement).

### 4.3 `sensor.<véhicule>_cout_recharge_estime` (« Coût estimé de la recharge »)

Coût pour aller du niveau actuel au niveau visé, la nuit qui vient, en heures creuses.
- **Énergie batterie** = max(0, visé − actuel) / 100 × `capacity_kwh` (visé = `hub.target_for`).
- **Rendement** du véhicule = Σ énergie batterie / Σ énergie chargeur sur ses sessions terminées ayant
  `soc_start`, `soc_end` et `energy_kwh` ≥ 1 kWh, si au moins **3** sessions ; borné à [0,70 ; 1,00].
  Sinon **0,90** (décision de Claude), signalé par l'attribut `efficiency_source` = `default` (sinon `measured`) ;
  le panneau affiche toujours le coût précédé de « ~ ».
- **Énergie chargeur** = énergie batterie / rendement.
- **Prix du kWh** (dans l'ordre) :
  1. prix moyen payé dans la **tranche de ce soir** : coût / kWh cumulés de la tranche dans
     `Session.bands` de toutes les sessions, tranche = (type de jour actuel, `hc`) ; sans source de type
     de jour, `"|hc"` ; sans source heures creuses, `"|"`. Seulement si la tranche cumule ≥ 1 kWh avec coût ;
  2. sinon l'option `off_peak_price` ; s'il n'y a qu'un prix fixe, ce prix ;
  3. sinon pas de prix → état « inconnu ». Le prix instantané de `price_entity` n'est pas utilisé : en journée
     il donne le prix heures pleines, faux pour la nuit (décision de Claude).
  Le type de jour Tempo actuel vaut jusqu'à 6 h : à 22 h il désigne bien les heures creuses de la nuit.
- **Les trois formules de tarif doivent marcher** (Baptiste est en Tempo, d'autres non) :
  - **Prix unique (Base)** : pas de source heures creuses. Tranche `"|"`, ou le prix fixe unique. Pas de
    mention de tranche à l'écran. L'alerte compte dès le branchement (la charge est attendue tout de suite).
  - **Heures creuses / pleines** : source heures creuses, pas de type de jour. Tranche `"|hc"`, ou l'option
    `off_peak_price`. Écran : « (HC) ».
  - **Tempo (ou tout tarif à types de jour)** : tranche `"<couleur du jour>|hc"`, par exemple « (HC Bleu) ».
    Sans historique pour cette couleur (premier jour blanc ou rouge), repli sur la moyenne de **toutes** les
    tranches `*|hc`, marquée `price_source` = `other_day_type` ; puis `off_peak_price`.
  - Avec `price_entity` seul (prix variable) et aucun historique : coût inconnu jusqu'à la première session
    en heures creuses, puis l'historique prend le relais.
  - Tests : un cas par formule.
- État : coût en devise de HA, 2 décimales ; 0 si actuel ≥ visé. Inconnu sans niveau actuel ou sans prix.
- Attributs : `energy_kwh` (chargeur), `price_per_kwh`, `band`, `efficiency`, `price_source`
  (`history` / `fixed`).
- Mis à jour comme 4.2, plus à la fin de chaque session (`SIGNAL_UPDATED`).

### 4.4 Websocket

La réponse de l'Aperçu inclut, par véhicule configuré : nom, `soc`, `target`, `threshold`, `to_plug`,
`autonomy_km` (même calcul que l'onglet Véhicules, factorisé), `estimated_cost`, `estimated_energy_kwh`,
`band`, `plugged_on` (id du chargeur ou null). Le panneau ne recalcule rien.

### 4.5 Onglet Aperçu

Pleine largeur (cartes en colonne, `width: 100%`), ordinateur et téléphone.

1. **Une carte par véhicule**, en tête :
   ```
   Twingo                              🔌 Brancher ce soir   (ou « ✓ Pas besoin » / « En charge »)
   ████████████░░░░░░░  63 %  ·  ~150 km
   Recharge jusqu'à 100 % : ~10,7 kWh · ~1,45 € (HC Bleu)
   ```
   - Badge : « Brancher ce soir » (couleur d'alerte) si `to_plug`, « En charge » / « Branchée » si
     `plugged_on`, sinon « Pas besoin ». Pas de badge si `to_plug` est indisponible.
   - Ligne coût masquée si coût inconnu ; « Batterie pleine » si énergie = 0.
   - Le nom de tranche affiché suit les libellés de l'onglet Statistiques.
2. **Une carte par chargeur** ensuite, contenu actuel inchangé (libre : dernière session ; branché/en charge :
   détail), en pleine largeur. Le style compact reste une option.

### 4.6 Alerte « branchée mais pas de charge »

- Nouveau type `not_charging` dans `NOTIFICATIONS`, événement `charge_board_not_charging`
  (`charger`, `vehicle` ou null, `plugged_at`, `since` = début du compteur) toujours émis.
- **Mesure (décision de Claude)** : le hub compte, à chaque relevé (30 s), la durée continue pendant laquelle le
  chargeur est **branché**, en **heures creuses** (ou sans source heures creuses), et **ne charge pas**
  (puissance connue et < `power_threshold_w`). Le compteur repart à zéro dès qu'une de ces conditions tombe.
  Pas besoin de connaître le début exact des heures creuses : branché à 21:00 → compte à partir de 22:00 ;
  branché à 22:41 → compte à partir de 22:41. Le compteur vit en mémoire : après un redémarrage de HA il
  repart de zéro (l'alerte peut arriver jusqu'à 10 min plus tard, acceptable).
- Alerte quand le compteur atteint **10 min** et que le niveau actuel < visé (ou niveau inconnu).
- Une charge en heures pleines plus tôt dans la soirée ne compte pas : seule la fenêtre heures creuses importe.
  Une charge démarrée en heures creuses puis arrêtée (voiture pleine, délestage) ne déclenche pas d'alerte :
  dès qu'une charge a été vue en heures creuses dans la période de branchement, plus d'alerte pour celle-ci.
- **Puissance inconnue** (capteur indisponible) : pas d'alerte (on ne sait pas).
- **Sans véhicule** associé au chargeur : alerte quand même, texte sans nom de véhicule (comme `plugged_anon`),
  sans condition de niveau.
- Vérification au niveau du hub (pas un nouvel événement du tracker) ; l'état « annoncé pour cette période de
  branchement » est sauvegardé avec les autres états de suivi du hub (`trackers_state`), sans changer le format
  des sessions.
- **Une fois** par période de branchement ; l'état « annoncé » est sauvegardé comme les autres annonces
  (pas de doublon après redémarrage). Si une charge démarre ensuite, rien de plus (la notification
  « démarrée » existante suffit).
- Texte : « Twingo branchée sans charger » / « Branchée depuis 22:41 en heures creuses, aucune charge
  après 10 min. Batterie 63 % → 100 %. »
- Comme pour « Objectif atteint », la nouvelle notification n'est pas cochée d'office pour une
  configuration existante (liste enregistrée dans les options) : à cocher par Baptiste.
- Délai 10 min fixe en constante (décision de Claude : laisse au chargeur le temps de répondre ; le dé
  met jusqu'à ~2 min 30 à publier certains DP).

### 4.7 Correctifs panneau

- `customElements.define` ne s'exécute que si l'élément n'est pas déjà défini, pour les 6 éléments.
- En-tête : supprimer la marge d'encoche ajoutée en double sur l'app iPhone. À **vérifier d'abord** :
  reproduire (app compagnon) et confirmer que HA applique déjà `safe-area-inset-top` au conteneur du panneau ;
  la correction suit ce que fait le frontend HA pour ses propres panneaux.
- Onglets : défilement horizontal conservé, avec onglets plus compacts sur petit écran pour que les 4
  tiennent sur un iPhone (≥ 375 px) ; sinon un dégradé de bord indique la suite.
- Carte : bord d'état gauche fin et droit (pas d'arrondi épais).

## 5. Contraintes

- HA 2026.10+ en production ; CI Python 3.13 / HA 2026.2 ; tests Python + panneau (vitest), Ruff.
- Pas de nouvelle dépendance. Domaine technique inchangé (`charge_board`).
- Version **0.8.0**, release GitHub, installation HACS chez Baptiste après validation.

## 6. Laissé au développeur

- Découpage du code (module dédié pour l'estimation, factorisation de l'autonomie).
- Libellés exacts en anglais.
- Détails visuels (couleurs du badge reprises des couleurs d'état existantes).

## 7. Validation

- Tests : seuil (sous/au seuil/au-dessus, branché, sans capteur), rendement (moins de 3 sessions, bornes),
  prix (tranche, repli prix fixe, inconnu), alerte (branché avant 22 h puis rien à 22:10, branché à 22:41
  puis rien à 22:51, voiture pleine, charge démarrée à 22:05, redémarrage sans doublon).
- Sur HA chez Baptiste : rendu ordinateur et iPhone, entités créées, coût cohérent avec les dernières nuits.
