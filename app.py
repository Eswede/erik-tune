#!/usr/bin/env python3
"""
Erik Tune: en egen "Ngenic Tune-ersättare" i EN Python-fil.

- Prenumererar på MQTT (konfigurerbart per roll, via webgränssnittet):
  ute-temp, T1/T2, fjv-flöde, fjv-effekt, tappvattenflöde (m3/h), ev. inomhustemp
- Pollar väder-API (Open-Meteo, ingen nyckel) med prognos; räknar ut
  vindavkylning (EC-formeln; Open-Meteos vind har defaultenhet km/h - INGEN x3,6!)
- Räknar ut "Inject": den fejkade utetemperatur som skickas till reglercentralen
  (skall drivas av ESP32+digipot, se separat projekt), samt "Influence":
  Inject minus verklig utetemp (vår "Påverkan").
- Publicerar Inject + Influence + väder till MQTT med HA auto-discovery.
- Loggar allt till SQLite (/data/samples.db) - underlaget till marsregressionen.
- Webgränssnitt (svenska) port 8080: dashboard, MQTT-koppling, topics, tuning.

MQTT-kontrakt:
  erik-tune/inject/temp_c     retain, QoS1   fejkad utetemp (ESP32/digipoten prenumerar)
  erik-tune/influence/c       retain, QoS1   Inject - verklig utetemp
  erik-tune/mode              retain         shadow | active
  erik-tune/heartbeat         retain + LWT   "online"/"offline"
  erik-tune/koldfaktor/c      retain         köldfaktorn just nu (beräknas: ingen API har den)
  erik-tune/forecast/koldfaktor_c retain     köldfaktorn på prognoshorisonten
  erik-tune/weather/now       retain, JSON   aktuellt väder + koldfaktorserien + prognos

Säkerhet: "shadow" är default. Mode "active" är bara en markering för
ESP32-sidan; själva watchdog-logiken (heartbeat-timeout -> digipot till fast
0C-värde) sitter i ESP32:n - se projektanteckningarna.

Kör: all konfiguration via /setup i webgränssnittet; sparas i /data/config.json.

v0.18 (efter extern kodgranskning 24/11 2026):
- TECKENKORRIGERING i regulatorn: positiv "corr" betyder numera ÖKA
  värmebehovet, dvs Inject MINSKAS med corr i control_loop (tidigare
  adderades den, vilket gav positiv återkoppling:
  för kallt hus -> fejk varmare -> ännu kallare).
- Regulatorns fältfilter (30-min-medel) byggs på RÅ rumstemp (indoor_temp_c)
  ur databasen - inte det redan filtrerade ar_c-värdet (rekursivt filter borta).
- influence räknas som Inject - ute EFTER klippning (stämmer vid tak/golv).
- /setup: ändrade topic-kopplingar omprenumereras direkt (inte vid omstart).
- Tidszon: prognosindex väljs med ZoneInfo(config-tz), inte containerns TZ;
  ort-sökningen sparar även tidszonen som hör till valt ställe.
- save_config körs bara när regulatorn faktiskt lärt något (dirty-flagga),
  inte var 60:e minut (SD-kort på Pi).
- DHW-gate (beslut 24/11): balansinlärning och effekt-innerslingan hoppas
  över vid tappstopp (effekt > power_skip_kw ELLER flöde > flow_skip_lh).
- SQLite: trådlås kring all access + WAL-journal (läsare i web-trådar).
- Enkel rensning: samples.db gallras dagligen (logging.retention_days).
- Webb: jinja2 autoescape=True; betrodd intern HTML wrappas i Markup().
- compute_inject/auto_regulate är rena funktioner (testdata som arg) =>
  testbar utan MQTT/FastAPI (se tests/test_regulator.py).

v0.19 (27/11 2026, efter tre dygn skarp drift i kylan):
- DHW-GATE BYTER INDIKATOR: primär tappindikator är wmbus-tappvattenflödet
  (tapwater_flow_m3h > tapflow_skip_m3h, radiatordrift = 0); fjv-effekt >
  power_skip_kw är backup. Primärflödestestet (flow_skip_lh) PENSIONERAS:
  i djupkyla 26/11 körde ren radiatorlast 300-340 l/h vilket gav 57 min
  falska tappstopp (10:08-11:05) med fruset p_bal och logspam.
- RIKTNINGSSÄKRAD INNERSLINGA: corr_p fär inte motarbeta rumsfelet
  (26/11 06:50: corr_p ca -0,85 upphävde bias+P ca +0,72 medan huset låg
  0,5 C under börvärdet). err > dödband => corr_p >= 0,
  err < -dödband => corr_p <= 0. Innerslingan behåller sin roll i dödbandet.
- LUTNINGSVAKT (vädring/kamin): |lutning| på RÅ rumstemp över
  learn_slope_max_c_h pausar bias- och balansinlärning tills fältet lugnat
  sig: husets tidskonstant ~48 h, så snabba lutningar är vädring (fallande)
  eller kamin/ugn (stigande), inte radiatorreglering. Lär bara i
  kvasi-jämvikt. P-ledet körs vidare under händelsen (det ska det).
- NÄTFELSVAKT: sjunker T1 mer än netfault_drop_c under senaste timmens
  median (Borlänge-nätfel 26/11 kl 05: 74 -> 66,5 C, "effekt 1,3 kW" i
  loggen) pausas inlärningen: felet är nätets, inte husets.

v0.20 (28/11 2026, webbgränssnitt i Ngenic Tune-stil efter Eriks skärmbildar):
- MOBILFÖRST-UI: mörkt tema (#121212/#2d2d2d, guldaccent), rundade kort,
  fix bottennavigering (Hem/Styrning/Topics/Inställningar) som app-balk,
  hero med bakgrundsbild och INNEGIVARE/UTOMHUS i stora tal (som Ngenic),
  börvärdes-snabbknappar 22,5/23,0/23,5 + fri inmatning, större tryckytor,
  16-px-inputs (inget zoom-hopp), safe-area-täckmarginal.
- PWA: /static/manifest.webmanifest + ikoner 192/512 (maskable),
  service worker (nätverk först, offline-cache), theme-color, apple-meta.
  OBS: Chrome/Android visar "Installera app"-prompten bara över HTTPS;
  på HTTP i LAN blir det en genväg. iOS "Lägg till hemskärmen" fungerar
  direkt över HTTP. Cert-guide i README.
- LIVE-UPPDATERING: /api/state (JSON) + app.js pollar var 15:e sekund och
  uppdaterar hero/chips på plats; 30-s-meta-refresh borta (ingen blink).
- Static delivereras av /static/{namn} (path-traversal-skyddad, vitlistade
  filändelser). Fortfarande: ingen inloggning, LAN-internt, aldrig portforw.

v0.22 (1/12 2026, efter 12°-testet: shadow-artefakt + två falska vakter):
- BIAS-LÄRANDE FRYSES I SHADOW (learn_in_shadow, default "off"): i shadow
  kan ET aldrig stänga rumsfelet (Ngenic styr) - bias tickade +0,02/15 min
  monotont när rummet låg under mål (natten 1/12: +0,12 -> +0,34, band -15
  nått +1,04 tidigare). p_bal lär vidare: balanseffekten per band är en
  husegenskap, oberoende av vem som styr.
- SETTLE-FRYS EFTER BÖRVÄRDESBYTE (settle_s, default 2 h): felet efter ett
  målbyte är en transient (återhämtning), inte bias-brist (1/12 11:50:
  fel +0,40 -> bias +0,02 mitt i återhämtningen 12 -> 23). Gäller även
  HA-lägespaketets natt-/jobbbyten: bias lär bara i kvasi-jämvikt.
- NÄTFELSVAKTEN KRÄVER FLÖDE (netfault_flow_lh, 20 l/h): med EGEN ventil
  stängd kyler stagnerande vatten vid T1-givaren och T1 kollapsar (1/12
  10:46: 67,4 -> 38,2 C klassades felaktigt som fjv-nätfel). Borlänge-
  felet 26/11 (74 -> 66,5 vid normalt flöde) triggar vidare.
- TAPPSTOPP-BACKUP DELAD (power_backup_kw, 12 kW): färsk tappmätare som
  säger 0.0 + effekt under 12 kW = radiatorlast, inte tapp (1/12
  12:00-12:09: återhämtning 8,3-10 kW / 219-237 l/h loggades som tio
  "tappstopp"-rader). power_skip_kw (8 kW) gäller bara när tappflödet
  är okänt (mätare borta). Värmare-laddning (1/12 07:30: 14,5 kW / 483
  l/h vid mätare 0.0) gaterar fortfarande.

v0.23 (1/12 2026, eco-läge: schema i ET, optimal start, felsäker fallback):
- CMD/NEXT_TARGET - HA SKICKAR AVSIKT, INTE UTFÖRANDE: vid schemalagda
  byten sänder HA BÅDE cmd/setpoint (aktuellt mål) OCH cmd/next_target:
  JSON {"target_c": 23.0, "at": "05:30"} = dagligen återkommande, eller
  {"target_c": 23.0, "deadline": "2026-12-24T05:30"} = engång. Enbart
  cmd/setpoint (manuell slider, "borta") RENSAR schemat: manuellt vinner
  tills nästa schemalagda byte. Ingen minuts-push från HA längre.
- OPTIMAL START: ET räknar själv ut när återhämtningen ska börja:
  eta = max(0, nästa mål - rum) / k_upp[band] + prewarm_margin_s. När
  nu + eta >= deadline byter ET setpointet internt (settle-klockan från
  v0.22 slår, reglercentralen + P-led gör jobbet). Ingen puls från HA
  krävs: återgången från natt-/jobb-eco ÖVERLEVER att HA ligger nere.
- FELSAKER FALLBACK: engångs-deadline som passerat med mer än
  fallback_grace_s (2 h) utan nytt mål => schemat släpps och setpointen
  sätts till fallback_target_c (23 C) + VARM rad i loggen: ett fel ska
  ge ett varmt hus, aldrig ett kallt. Dagliga "at"-tidslag kan aldrig
  passera permanent => "borta"/semester utan schema påverkas inte.
- K_UPP (K/h per köldfaktorband): frö ur 12°-testet 1/12 (0,7 K/h vid
  köldfaktor +5, avtagande till 0,3 K/h vid -20: överskottseffekten
  kryper i kyla). Interpoleras mellan band. Lärs inte ännu (v0.24-
  kandidat) - justera i config när rumsdata finns.
- MQTT: erik-tune/next_target/json (retain): target_c, at/deadline,
  eta_s, deadline_iso + discovery-sensor "Erik Tune Nästa mål".
- KRAV: v0.22 (settle-frysen) - alla schemabyten fryser bias-lärandet
  i 2 h, så ingen transient matar band-minnet.

v0.24 (5/12 2026, efter kodgranskning inför ESP32-injektorn):
- ESP32-KONTRAKT: nytt topic erik-tune/inject/json (retain, QoS1) varje
  cykel: {"temp_c", "influence_c", "mode", "ts", "seq", "valid_s"}.
  Tidsstämpel + löpnummer gör att ESP32:n kan avgöra om värdet är FÄRSKT
  (även efter omstart, då retained-värdet kan vara gammalt). Saknas ute-
  temp eller är publicering av, skickas temp_c = null => ESP32 släpper
  reläet direkt. heartbeat "online" publiceras nu varje cykel (inte bara
  vid connect), så den följer att control_loop faktiskt lever.
- KÖLDFAKTORTERMEN: vindtillägget räknas som Open-Meteos köldfaktor minus
  Open-Meteos EGEN temperatur och läggs på den lokala ute-tempen. Tidigare
  jämfördes OM-köldfaktorn med lokal givare: 2 C lokalt mot -1 C i OM-
  cellen gav -1,5 C influence helt utan vind (gain 0,5).
- ENGÅNGSSCHEMA: släpps vid "switch" även när setpointen redan är målet.
  Tidigare låg det kvar och gav en falsk FELSAKER FALLBACK 2 h efter
  deadline (t.ex. nattmål 19 C höjt till 23 C).
- _next_deadline_ts använder sin now-parameter även för dagliga tider
  (ren funktion, testbar oberoende av klockan).
- KONFIG: lås (_cfg_lock) kring mutation och skrivning, fsync + config.bak.
  En oläsbar config.json (strömavbrott på SD-kort) faller tillbaka på .bak
  i stället för att krascha vid start.
- OPEN-METEO-FALLBACK: ute-temp interpoleras linjärt mellan timvärdena i
  stället för timmens startvärde (inga trappsteg på ~1 C vid timskiftet).
- SÄKERHET: CSRF-vakt - POST och GET /geo/set från en annan webbplats
  (Origin/Referer mot Host) avvisas med 403. MQTT-lösenordet skrivs inte
  längre ut i /setup-sidans HTML (tomt fält = oförändrat).
- SQLite: en commit per cykel (executemany) i stället för en per rad.

v0.25 (efter kodgranskning, punkt 1):
- ÅLDERSGRÄNS PÅ VÄDERDATA: ny config weather.max_age_s (default
  2 x poll_interval_s = 3600 s). Är _state["weather"] äldre skickas en
  tom dict till compute_inject => köldfaktor-, sol- och prognostermer
  blir 0 (Inject = ute + offset) och gammal köldfaktor används INTE som
  bandindex i regulatorn. Loggas en gång via log_change("weather_stale")
  och visas som varning på dashboarden + i /api/state (weather_stale).
- HÅRDVARANS OMRÅDE (granskningens punkt 4): nya injector.hw_min_c/hw_max_c
  (-35/+20, ESP32+digipot). clip_inject klipper nu till SKÄRNINGEN av
  mjukvaru- och hårdvaruintervall, influence räknas efter klippningen,
  och /tuning har fält för hw-gränserna. inject/json får nya fält
  hw_min_c/hw_max_c (befintliga fält oförändrade).
"""

import html
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import paho.mqtt.client as mqtt
from fastapi import FastAPI, Request
from fastapi.responses import (HTMLResponse, RedirectResponse, JSONResponse,
                               FileResponse)
import uvicorn
from jinja2 import Environment
from markupsafe import Markup

# --------------------------------------------------------------------------
# Konfiguration och beständighet
# --------------------------------------------------------------------------

DATA = Path(os.environ.get("ERIK_DATA", "/data"))
CONFIG_PATH = DATA / "config.json"
DB_PATH = DATA / "samples.db"
HEARTBEAT_FILE = DATA / "heartbeat"
DATA.mkdir(parents=True, exist_ok=True)

WEB_PORT = int(os.environ.get("ERIK_PORT", "8080"))
CYCLE_S = 60  # injektionsberäkning/publicering/logging

# ---- logg rakt till stdout: `docker logs erik-tune` -----------------------------
_log_states: dict = {}    # nyckel -> senaste meddelandet (endast ändringar loggas)
_log_first: set = set()  # roller som redan loggats första gången
_log_lock = threading.Lock()  # _log_states/_log_first nås från flera trådar


def log(msg: str) -> None:
    """Tidsstämplad rad till stdout (python -u, docker logs)."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def log_change(key: str, msg: str) -> None:
    """Logga bara om tillståndet ändrats sedan förra raden för nyckeln."""
    with _log_lock:
        if _log_states.get(key) != msg:
            _log_states[key] = msg
            log(msg)

ROLES = {
    "ute_temp_c":        "Utetemperatur (verklig; kan med fördel hämtas från väder-APIt om topic saknas)",
    "indoor_temp_c":     "Rumstemperatur (valfri, för framtida komfortreglering)",
    "t1_c":              "Framledningstemperatur T1",
    "t2_c":              "Returledningstemperatur T2",
    "fjv_flow_lh":       "Fjärrvärme-flöde (l/h)",
    "fjv_power_kw":      "Fjärrvärme-effekt (kW)",
    "tapwater_flow_m3h": "Tappvatten-flöde (m3/h)",
    "fjv_energy_mwh":    "Fjärrvärme-energi, ACKUMULERAD räknare i MWh (Kamstrup 'energy', format 123.456 = 1 kWh upplösning. Bind som 'fjv/kamstrup/values|energy'; tim-delta loggas som kWh)",
    "fjv_volume_m3":     "Fjärrvärme-volym, ACKUMULERAD räknare (m3; Kamstrup 'volume')",
    "fjv_tempdiff_k":    "Kamstrup tempDiff (mätarens egna delta-T, K)",
    "kamin_on":          "Kamin på/av (1/0) - valfri händellogg, filtrerar marsregressionen",
}

DEFAULT_CONFIG = {
    "mqtt": {"host": "", "port": 1883, "user": "", "pass": "",
             "client_id": "erik-tune", "explorer": "on"},
    "location": {"lat": 60.4858, "lon": 15.4342, "tz": "Europe/Stockholm",
                 "place": "Borlänge (default)"},
    "topics": {role: "" for role in ROLES},
    "injector": {
        "mode": "shadow",        # shadow = publicera men styrning är avstängd
        "offset_c": 0.0,         # konstant Påverkan (positiv = energibesparing)
        "pre_gain": 0.0,         # grader Inject per grads prognostiserad ändring
        "pre_hours": 6,          # prognoshorisont
        "koldfaktor_gain": 0.0,  # andel vindavkylning som fejkad kyla (0..1)
        "solar_gain": 0.0,       # grader fejkad värme per 100 W/m2
        "min_inject_c": -30.0, "max_inject_c": 30.0,
        "hw_min_c": -35.0, "hw_max_c": 20.0,   # v0.25: ESP32/digipotens omrade (QAC31)
    },
    "weather": {"poll_interval_s": 1800, "max_age_s": 3600},
    "logging": {"retention_days": 400},   # gallring av samples.db (0 = av)
    "publish": {"inject": "on", "discovery": "on"},
    "auto": {
        "enabled": "off",        # självlärande rumsreglering (är/bör)
        "setpoint_c": 21.0,      # Bör-värde: mål-rumstemperatur
        "k_p": 0.5,              # grader korrigering per grad fel (P-ledet)
        "learn_rate": 0.05,      # band-minnets steg per lärtillfälle (I-ledet)
        "learn_interval_s": 900, # lär max var 15 min: huset svarar i timmar
        "deadband_c": 0.3,       # fält inom dödbandet: inget nytt lärande
        "avg_window_s": 1800,    # fältfilter: medel av RÅ rumstemp senaste 30 min
        "band_size": 5,          # köldfaktorbandens bredd, °C
        "power_gain": 0.5,       # grader inject per kW effectgap (snabb innerslinga)
        "power_max_age_s": 900,  # effectvandet far vara max 15 min gammalt
        # DHW-gate v0.19: primär indikator är wmbus-tappvattenflödet
        # (tapwater_flow_m3h: radiatordrift = 0, dusch = 0,3-1,1 m3/h).
        # Backup: fjv-effekt > power_skip_kw. Primärflödestestet PENSIONERAS:
        # djukkyla 26/11 körde ren radiatorlast (5,5-8,2 kW) med 300-340 l/h
        # => 57 min falska tappstopp. Nya nycklar backfills automatiskt av
        # load_config till gamla config.json.
        "tapflow_skip_m3h": 0.05,  # m3/h tappvatten: över = tappstopp
        "power_skip_kw": 8.0,    # kW fjv-effekt: över = backup-tappstopp
        "flow_skip_lh": 300.0,   # PENSIONERAD i v0.19 (läses inte längre)
        # Händelsevakter v0.19: regulatorn lär bara i kvasi-jämvikt
        "slope_window_s": 2700,     # lutningsfönster på RÅ rumstemp (45 min)
        "learn_slope_max_c_h": 0.3, # |lutning| över => vädring/kamin pausar lärandet
        "netfault_drop_c": 5.0,     # T1-dipp under timmedian => nätfel pausar lärandet
        # v0.22 (efter 12°-testet 1/12): bias-frys i shadow + settle-frys,
        # flödesgaterad nätfelsvakt, delad tapp-backup (se changelog ovan).
        "learn_in_shadow": "off",   # "off" = bias lär inte i shadow (felet kan inte stängas)
        "settle_s": 7200,           # bias lär inte inom 2 h efter setpoint-byte
        "netfault_flow_lh": 20.0,    # T1-dipp = nätfel bara vid flöde över detta (stagnation annars)
        "power_backup_kw": 12.0,     # effekt-backup när tappmätaren är färsk och säger 0.0
        # v0.23 (eco-läge): schema i ET, optimal start, felsäker fallback
        "next_target": None,       # {"target_c", "at": "HH:MM"} dagligen | {"target_c", "deadline": ISO} engång
        "fallback_target_c": 23.0, # passerad engångs-deadline utan nytt mål => detta mål (varmt hus)
        "fallback_grace_s": 7200,  # ...med högst 2 h försening
        "prewarm_margin_s": 900,   # 15 min säkerhetsmarginal på eta vid optimal start
        "k_upp": {"5": 0.7, "0": 0.6, "-5": 0.5, "-10": 0.4, "-15": 0.35,
                  "-20": 0.3},     # K/h per köldfaktorband (frö ur 12°-testet; lärs i v0.24)
        # Frön från årsdata (5 552 h dec25-nov26, Tin ~21,4 C): matad effekt
        # per köldfaktorband, justerat ~+2,5 C (kold är vindkylt vs ute),
        # inkl varmvatten ~1,2 kW som golv. EMA (0.9/0.1) rätar fröna mot
        # det verkliga värdet inom några dagar; band utan frö lär från nuet.
        "p_bal": {"25": 1.2, "20": 1.2, "15": 1.1, "10": 1.3, "5": 1.6,
                  "0": 2.2, "-5": 3.3, "-10": 4.6, "-15": 5.5, "-20": 5.9,
                  "-25": 7.0},   # band -> balanserad effekt (kW)
        "max_correction_c": 3.0,
        "sample_max_age_s": 1800,
        "bands": {},             # minnet: band -> inlärd korrigering (POSITIVT = mer värmebehov)
    },
}


# v0.24: ett lås för all mutation och skrivning av CONFIG. MQTT-tråden
# (handle_cmd), webbtrådarna och control_loop ändrar alla i konfigurationen;
# utan lås kan json.dumps krocka med en samtidig ändring och två trådar
# skriva samma .tmp-fil. RLock: save_config får anropas med låset taget.
_cfg_lock = threading.RLock()
CONFIG_BAK = CONFIG_PATH.with_suffix(".bak")


def load_config() -> dict:
    """Läs config.json; är den oläsbar (t.ex. tom efter strömavbrott på
    SD-kort) används config.bak, annars standardvärdena."""
    cfg = None
    for path in (CONFIG_PATH, CONFIG_BAK):
        if not path.exists():
            continue
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ValueError("inte ett JSON-objekt")
            if path != CONFIG_PATH:
                log(f"VARNING: {CONFIG_PATH.name} oläsbar - använder {path.name}")
            break
        except (ValueError, OSError) as exc:
            log(f"VARNING: kunde inte läsa {path.name}: {exc}")
            cfg = None
    if cfg is None:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    # fyll saknade nycklar (framåtkompatibelt)
    def merge(dst, src):
        for k, v in src.items():
            if k not in dst:
                dst[k] = json.loads(json.dumps(v))
            elif isinstance(v, dict) and isinstance(dst[k], dict):
                merge(dst[k], v)
    merge(cfg, DEFAULT_CONFIG)
    return cfg


def save_config(cfg) -> None:
    """Atomisk, strömavbrottssäker skrivning: tmp + fsync, föregående
    version sparas som config.bak, sedan byts filen. Under _cfg_lock."""
    with _cfg_lock:
        text = None
        for _ in range(5):   # en tråd som muterar utan lås kan störa dumps
            try:
                text = json.dumps(cfg, indent=2, ensure_ascii=False)
                break
            except RuntimeError:
                time.sleep(0.01)
        if text is None:
            log("VARNING: config kunde inte serialiseras - inte sparad")
            return
        tmp = CONFIG_PATH.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if CONFIG_PATH.exists():
            os.replace(CONFIG_PATH, CONFIG_BAK)
        os.replace(tmp, CONFIG_PATH)


CONFIG = load_config()

# --------------------------------------------------------------------------
# Körningstillstånd
# --------------------------------------------------------------------------

_lock = threading.Lock()
_state = {
    "samples": {},        # roll -> {"ts", "value", "topic"}
    "weather": {},        # se poll_weather
    "mqtt_connected": False,
    "mqtt_error": "",
    "inject_c": None,
    "influence_c": None,
    "last_calc": 0,
    "last_weather_ok": 0,
    "weather_stale": False,
    "esp32": {},          # v0.26: senast mottagna erik-tune/esp32/status (+lwt, ts)
    "injector_stale": False,  # v0.26: ESP32 svarar inte / offline -> frys inlärning
    "last_learn": 0,      # regulatorn: senaste lärtillfället (bands-minnet)
    "last_reg": None,     # senaste reglersvar (dashboarden)
    "last_prune": 0,      # senaste gallringen av samples.db
    "boot_ts": time.time(),
}

# --------------------------------------------------------------------------
# SQLite: underlaget för marsregressionen I = c + d*T_ute
# --------------------------------------------------------------------------

# Anslutningen delas av flera trådar (control_loop skriver, webtrådar läser
# i dashboarden) => ett lås krävs: check_same_thread=False stänger bara av
# pysqlites trådkontroll, den skyddar inte mot samtidig access.
_db_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False)
with _db_lock:
    _db.execute("CREATE TABLE IF NOT EXISTS samples ("
                " ts INTEGER NOT NULL, key TEXT NOT NULL, value REAL NOT NULL,"
                " PRIMARY KEY (ts, key))")
    _db.execute("CREATE INDEX IF NOT EXISTS idx_samples_key ON samples(key, ts)")
    try:
        _db.execute("PRAGMA journal_mode=WAL")  # låser mindre vid läs/skriv samtidigt
    except sqlite3.Error:
        pass   # journal-läget är en optimering, inte ett krav
    _db.commit()


def log_sample(key: str, value: float) -> None:
    with _db_lock:
        _db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?)",
                    (int(time.time()), key, float(value)))
        _db.commit()


def log_samples(values: dict) -> None:
    """v0.24: hela cykelns mätvärden i EN transaktion (en commit per minut
    i stället för ~12): färre fsync mot Pi:ns SD-kort."""
    if not values:
        return
    ts = int(time.time())
    rows = [(ts, k, float(v)) for k, v in values.items() if v is not None]
    with _db_lock:
        _db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?)", rows)
        _db.commit()


def read_series(key: str, seconds: int):
    since = int(time.time() - seconds)
    with _db_lock:
        return _db.execute(
            "SELECT ts, value FROM samples WHERE key=? AND ts>=? ORDER BY ts",
            (key, since)).fetchall()


def prune_samples(retention_days: int) -> int:
    """Gallra gamla rader ur samples.db (körs ~dagligen från control_loop).
    ~10 rader/min utan rensning = flera miljoner rader per år."""
    if retention_days and int(retention_days) > 0:
        cutoff = int(time.time() - int(retention_days) * 86400)
        with _db_lock:
            cur = _db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            _db.commit()
            return cur.rowcount
    return 0


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------

_topic_to_role: dict = {}    # base-topic -> lista av roller (en topic kan mata flera)
_role_json_key: dict = {}   # roll -> JSON-nyckel (t.ex. 'temp1'), "" = hela payload
_seen: dict = {}  # topic -> {"payload","ts","fields"}: topicutforskaren
_NOISE_KEYS = {"rssi", "linkquality", "lqi", "battery", "voltage",
               "last_seen", "elapsed", "strength"}  # husgerad, inte mätvärden


def record_seen(msg) -> None:
    """Minnestabell över allt som publicerats (topicutforskaren i webb-UI:t).
    JSON-objekt med numeriska värden bryts ut per nyckel i 'fields'.
    Eget/styrtopic (erik-tune/) loggas inte: det ar bokföring av egna
    utmatningar, inte ingangar."""
    if msg.topic.startswith("erik-tune/"):
        return
    try:
        payload = msg.payload.decode("utf-8", "replace")[:80]
    except Exception:
        payload = ""
    fields = {}
    try:
        obj = json.loads(msg.payload)
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, (int, float)):
                    fields[k] = v
                elif isinstance(v, str):
                    try:
                        fields[k] = float(v)  # siffror som strängar
                    except ValueError:
                        pass
    except (TypeError, ValueError):
        pass
    with _lock:
        _seen[msg.topic] = {"payload": payload, "ts": time.time(),
                            "fields": fields}
        if len(_seen) > 3000:  # kapa: släpp de äldsta
            for t in sorted(_seen, key=lambda k: _seen[k]["ts"])[:1000]:
                del _seen[t]


def parse_value(payload: bytes, key: str = None):
    """Tal, tal-i-JSON eller strängsiffra -> float, annars None.
    key: hämta en viss nyckel ur ett JSON-objekt (t.ex. 'temp1')."""
    try:
        return float(payload)
    except (TypeError, ValueError):
        pass
    try:
        obj = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if isinstance(obj, dict):
        if key:
            v = obj.get(key)
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str):
                try:
                    return float(v)   # "72.18" som sträng i JSON
                except ValueError:
                    return None
            return None
        for k in ("state", "value", "temperature"):
            if k in obj and isinstance(obj[k], (int, float)):
                return float(obj[k])
        for k, v in obj.items():
            if k not in _NOISE_KEYS and isinstance(v, (int, float)):
                return float(v)  # rätt mätvärde, inte rssi/battery/linkquality
    if isinstance(obj, (int, float)):
        return float(obj)
    return None


def discovery_cfg(unique_id, name, state_topic, uom, device_class=None):
    cfg = {
        "name": name, "unique_id": unique_id, "state_topic": state_topic,
        "unit_of_measurement": uom, "state_class": "measurement",
        "device": {"identifiers": ["erik-tune"], "name": "Erik Tune",
                   "model": "Egen Tune-kopia", "manufacturer": "Erik Olsson"},
    }
    if device_class:
        cfg["device_class"] = device_class
    return json.dumps(cfg)


def publish_discovery(client):
    if CONFIG["publish"].get("discovery") != "on":
        return
    ph = max(1, int(CONFIG["injector"].get("pre_hours", 6)))
    pre = "homeassistant/sensor"
    items = [
        ("erik_tune_inject_temp_c", "Erik Tune Injected Outdoor",
         "erik-tune/inject/temp_c", "°C", "temperature"),
        ("erik_tune_influence_c", "Erik Tune Influence",
         "erik-tune/influence/c", "°C", "temperature"),
        ("erik_tune_koldfaktor_c", "Erik Tune Köldfaktor",
         "erik-tune/koldfaktor/c", "°C", "temperature"),
        ("erik_tune_solar_wm2", "Erik Tune Solinstrålning",
         "erik-tune/solar/wm2", "W/m²", "irradiance"),
        ("erik_tune_forecast_solar_wm2",
         f"Erik Tune Solinstrålningprognos ({ph} h)",
         "erik-tune/forecast/solar_wm2", "W/m²", "irradiance"),
        ("erik_tune_forecast_temp_c",
         f"Erik Tune Prognostemp ({ph} h)",
         "erik-tune/forecast/temp_c", "°C", "temperature"),
        ("erik_tune_forecast_drop_c",
         f"Erik Tune Prognosändring ({ph} h)",
         "erik-tune/forecast/drop_c", "°C", None),
        ("erik_tune_forecast_koldfaktor_c",
         f"Erik Tune Köldfaktorprognos ({ph} h)",
         "erik-tune/forecast/koldfaktor_c", "°C", "temperature"),
        ("erik_tune_mode", "Erik Tune Mode",
         "erik-tune/mode", None, None),
        ("erik_tune_ute_temp_c", "Erik Tune Utetemperatur",
         "erik-tune/ute/temp_c", "°C", "temperature"),
        ("erik_tune_room_temp_c", "Erik Tune Rumstemperatur",
         "erik-tune/room/temp_c", "°C", "temperature"),
        ("erik_tune_room_ar_c", "Erik Tune Rumstemp filtrerad",
         "erik-tune/room/ar_c", "°C", "temperature"),
        ("erik_tune_room_bor_c", "Erik Tune Börvärde",
         "erik-tune/room/bor_c", "°C", "temperature"),
        ("erik_tune_next_target_c", "Erik Tune Nästa mål",
         "erik-tune/next_target/json", "°C", None),
    ]
    for uid, name, topic, uom, dc in items:
        cfg = json.loads(discovery_cfg(uid, name, topic, uom, dc))
        if uid == "erik_tune_next_target_c":
            # v0.23: payloaden är JSON => plocka målet + allt som attribut
            cfg["value_template"] = "{{ value_json.target_c }}"
            cfg["json_attributes_topic"] = topic
        if uom is None:  # mode: bara en etikett, ingen enhet
            cfg.pop("unit_of_measurement")
            cfg.pop("state_class", None)
            cfg.pop("device_class", None)
        client.publish(f"{pre}/{uid}/config", json.dumps(cfg),
                       retain=True, qos=1)
    # Number-entitet: HA-slider som sätter offset (Påverkan) via MQTT
    num = {
        "name": "Erik Tune Påverkan", "unique_id": "erik_tune_offset",
        "state_topic": "erik-tune/offset/c",
        "command_topic": "erik-tune/cmd/offset",
        "min": -10.0, "max": 10.0, "step": 0.1, "mode": "slider",
        "unit_of_measurement": "°C",
        "device": {"identifiers": ["erik-tune"], "name": "Erik Tune",
                   "model": "Egen Tune-kopia", "manufacturer": "Erik Olsson"},
    }
    client.publish("homeassistant/number/erik_tune_offset/config",
                   json.dumps(num), retain=True, qos=1)
    # Number-entitet: Bör-värdet (mål-rumstemperatur), styrbar från HA
    num2 = dict(num)
    num2.update({"name": "Erik Tune Börvärde",
                 "unique_id": "erik_tune_borvarde",
                 "device_class": "temperature",
                 "min": 10.0, "max": 30.0, "step": 0.5,
                 "state_topic": "erik-tune/setpoint/c",
                 "command_topic": "erik-tune/cmd/setpoint"})
    client.publish("homeassistant/number/erik_tune_borvarde/config",
                   json.dumps(num2), retain=True, qos=1)


def handle_cmd(client, msg) -> None:
    """MQTT-kommandon (t.ex. från HA): cmd/offset <- tal, cmd/mode <- shadow|active."""
    payload = msg.payload.decode("utf-8", "replace").strip()
    sub = msg.topic[len("erik-tune/cmd/"):]
    with _cfg_lock:          # v0.24: MQTT-tråden muterar CONFIG under lås
        changed = _apply_cmd(sub, payload)
        if changed:
            save_config(CONFIG)
    if changed:
        publish_state(client)
        log(f"MQTT-kommando: {sub} = {payload}")


def _apply_cmd(sub: str, payload: str) -> bool:
    """Tillämpa ett cmd/-kommando på CONFIG. True om något ändrades.
    Anropas med _cfg_lock taget."""
    changed = False
    if sub == "offset":
        try:
            CONFIG["injector"]["offset_c"] = round(float(payload), 2)
            changed = True
        except ValueError:
            pass
    elif sub == "mode" and payload in ("shadow", "active"):
        CONFIG["injector"]["mode"] = payload
        changed = True
    elif sub == "setpoint":
        try:
            v = round(float(payload), 1)
            if 5 <= v <= 30:
                old = CONFIG["auto"]["setpoint_c"]
                CONFIG["auto"]["setpoint_c"] = v
                if v != old:      # v0.22: settle-klocka för bias-frysen
                    CONFIG["auto"]["setpoint_ts"] = int(time.time())
                # v0.23: setpoint UTANföljande next_target = manuellt val
                # (slider, "borta") => schemat rensas. Schemalagda byten
                # sänder BÅDE cmd/setpoint och cmd/next_target (i den
                # ordningen), så dagsschemat överlever.
                if v != old and CONFIG["auto"].get("next_target"):
                    CONFIG["auto"]["next_target"] = None
                    log("MQTT-kommando: setpoint utan next_target -> "
                        "schemat rensat (manuellt läge vinner)")
                changed = True
        except ValueError:
            pass
    elif sub == "next_target":
        # v0.23: avsikt från HA - mål + klockslag. Ogiltig payload => inget
        # ändras (föregående schema består).
        spec = _parse_next_target(payload)
        if spec is None:
            log(f"MQTT-kommando: ogiltig next_target ignorerad: "
                f"{payload[:80]!r}")
        else:
            CONFIG["auto"]["next_target"] = spec
            log(f"MQTT-kommando: next_target {spec}")
            changed = True
    return changed


def publish_state(client=None) -> None:
    """Offset + mode som retained state, så HA-slidern dashboarden hänger med."""
    if client is None:
        client = globals().get("client")
    if client is None:
        return
    client.publish("erik-tune/offset/c", CONFIG["injector"]["offset_c"],
                   retain=True, qos=1)
    client.publish("erik-tune/mode", CONFIG["injector"]["mode"],
                   retain=True, qos=1)
    client.publish("erik-tune/setpoint/c", CONFIG["auto"]["setpoint_c"],
                   retain=True, qos=1)


def on_connect(client, userdata, flags, reason_code, properties):
    if not getattr(reason_code, "is_failure", True):
        client.publish("erik-tune/heartbeat", "online", retain=True, qos=1)
        with _lock:
            _state["mqtt_connected"] = True
            _state["mqtt_error"] = ""
        client.subscribe("erik-tune/cmd/#", qos=1)
        if CONFIG["mqtt"].get("explorer", "on") == "on":
            client.subscribe("#", qos=0)  # topicutforskaren: se allt på busen
        for role, spec in CONFIG["topics"].items():
            if spec:
                base, _, key = spec.partition("|")  # topic|json-nyckel
                client.subscribe(base, qos=1)
                with _lock:
                    lst = _topic_to_role.setdefault(base, [])
                    if role not in lst:      # samma topic kan mata flera roller
                        lst.append(role)
                    _role_json_key[role] = key or ""
        publish_discovery(client)
        n = sum(1 for s in CONFIG["topics"].values() if s)
        log(f"MQTT ansluten {CONFIG['mqtt']['host']}:{CONFIG['mqtt']['port']}"
            f" ({n} rollkopplingar, utforskare "
            f"{'på' if CONFIG['mqtt'].get('explorer', 'on') == 'on' else 'av'})")
    else:
        with _lock:
            _state["mqtt_error"] = f"connect misslyckades: {reason_code}"
        log_change("conn", f"MQTT connect misslyckades: {reason_code}")


def on_disconnect(client, userdata, flags, reason_code, properties):
    with _lock:
        _state["mqtt_connected"] = False
        _state["mqtt_error"] = f"frånkopplad: {reason_code}"
    log_change("disc", f"MQTT frånkopplad: {reason_code}")


def on_message(client, userdata, msg):
    if msg.topic.startswith("erik-tune/cmd/"):
        handle_cmd(client, msg)  # kommandon från HA (setpoint, mode)
        return
    # v0.26: ESP32-injektorns status/LWT konsumeras direkt (inte som roll):
    # granskningspunkt #5 - hjärnan ska veta vad injectorn gör.
    if msg.topic == "erik-tune/esp32/status":
        data = parse_esp32_status(msg.payload)
        if data is not None:
            with _lock:
                data["ts"] = time.time()
                prev = _state["esp32"]
                if "lwt" in prev:
                    data["lwt"] = prev["lwt"]
                _state["esp32"] = data
        return
    if msg.topic == "erik-tune/esp32/lwt":
        txt = msg.payload.decode("utf-8", "replace").strip()
        with _lock:
            esp = dict(_state["esp32"])
            esp["lwt"] = txt
            _state["esp32"] = esp
        return
    record_seen(msg)          # minnestabellen: ALLA topics, aven rollkopplade
    with _lock:               # mqtt_manager kan tömma maparna parallellt
        roles = list(_topic_to_role.get(msg.topic) or [])
        jkeys = {r: _role_json_key.get(r) for r in roles}
    if not roles:
        return
    for role in roles:  # en topic kan mata flera roller (t1_c + t2_c)
        val = parse_value(msg.payload, jkeys.get(role) or None)
        if val is None:
            continue
        with _lock:
            _state["samples"][role] = {"ts": time.time(), "value": val,
                                       "topic": msg.topic}
            first = role not in _log_first
            _log_first.add(role)
        if first:
            log(f"roll {role} = {val} ({msg.topic})   [första värdet]")


def build_client():
    c = CONFIG["mqtt"]
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=c["client_id"])
    client.will_set("erik-tune/heartbeat", "offline", qos=1, retain=True)
    if c["user"]:
        client.username_pw_set(c["user"], c["pass"])
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    return client


client = build_client()
_loop_started = False
_mqtt_rebuild = threading.Event()


def mqtt_manager():
    """Håller kopplingen vid liv; bygger om klienten vid konfigurationsändring.
    connect_async + loop_start återansluter automatiskt vid driftstörningar."""
    global client, _loop_started
    while True:
        if _mqtt_rebuild.is_set():
            _mqtt_rebuild.clear()
            log("MQTT-klient byggs om (ny konfiguration)")
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:
                pass
            with _lock:
                _topic_to_role.clear()
                _role_json_key.clear()
            client = build_client()
            _loop_started = False
        host, port = CONFIG["mqtt"]["host"], int(CONFIG["mqtt"]["port"])
        if host and not _loop_started:
            try:
                client.connect_async(host, port, keepalive=60)
                client.loop_start()
                _loop_started = True
            except Exception as exc:
                with _lock:
                    _state["mqtt_error"] = f"connect-fel: {exc}"
                log_change("conn", f"MQTT connect-fel: {exc}")
        time.sleep(5)


# --------------------------------------------------------------------------
# Väder: Open-Meteo (ingen API-nyckel) + EC-köldfaktor
# --------------------------------------------------------------------------

def ec_koldfaktor(t_c, v_kmh):
    """Environment Canada-vindavkylning. OBS: vind i km/h."""
    if t_c is None:
        return None
    if t_c <= 10 and v_kmh is not None and v_kmh > 4.8:
        x = v_kmh ** 0.16
        return round(13.12 + 0.6215 * t_c - 11.37 * x + 0.3965 * t_c * x, 1)
    return t_c


OM_URL = ("https://api.open-meteo.com/v1/forecast"
          "?latitude={lat}&longitude={lon}"
          "&hourly=temperature_2m,wind_speed_10m,shortwave_radiation,cloud_cover"
          "&forecast_days=3&timezone={tz}")


def _now_label(tz_name: str) -> str:
    """'YYYY-MM-DDTHH:00' i konfigurerad tidszon (ZoneInfo ur standardbiblioteket).
    Oberoende av containerns TZ-miljövariabel: körs containern i UTC blir
    inte index längre fel mot Open-Meteos lokala tidsstämplar. Ogiltig
    tidszon faller tillbaka på UTC i stället för att krascha väderloopen."""
    try:
        now = datetime.now(ZoneInfo(tz_name or "Europe/Stockholm"))
    except Exception:
        now = datetime.now(ZoneInfo("UTC"))
    return now.strftime("%Y-%m-%dT%H:00")


def poll_weather():
    cfg = CONFIG["location"]
    url = OM_URL.format(lat=cfg["lat"], lon=cfg["lon"], tz=cfg["tz"])
    r = requests.get(url, timeout=40)
    r.raise_for_status()
    h = r.json()["hourly"]
    times, temps = h["time"], h["temperature_2m"]
    local_now = _now_label(cfg.get("tz"))   # Open-Meteos tider är i samma tz
    idx = 0
    for i, t in enumerate(times):
        if t <= local_now:
            idx = i
        else:
            break
    wind = h["wind_speed_10m"][idx]        # km/h (Open-Meteos defaultenhet)
    rad = h["shortwave_radiation"][idx]    # W/m2
    cc = h["cloud_cover"][idx]
    temp = temps[idx]
    kold = ec_koldfaktor(temp, wind)
    # Ingen API (SMHI eller Open-Meteo) levererar köldfaktor som prognos -
    # men vi har temperatur + vind per prognostimme, sa vi raknar ut serien sjalva:
    kold_series = [ec_koldfaktor(t, w)
                   for t, w in zip(temps, h["wind_speed_10m"])]
    horizon = max(1, int(CONFIG["injector"]["pre_hours"]))
    h_i = min(idx + horizon, len(temps) - 1)
    t_h = temps[h_i]
    drop = round(t_h - temp, 1)
    kold_h = kold_series[h_i]
    kold_drop = round(kold_h - kold, 1)
    rad_h = h["shortwave_radiation"][h_i]    # sol pa samma horisont
    # v0.24: tidpunkter (epoch) för nu-timmen och de två närmaste, så att
    # current_ute kan interpolera i stället för att hoppa vid timskiftet.
    temp_points = []
    try:
        tzinfo = ZoneInfo(cfg.get("tz") or "Europe/Stockholm")
    except Exception:
        tzinfo = ZoneInfo("UTC")
    for i in range(idx, min(idx + 3, len(times))):
        try:
            t_ep = datetime.fromisoformat(times[i]).replace(
                tzinfo=tzinfo).timestamp()
            temp_points.append((t_ep, temps[i]))
        except (TypeError, ValueError):
            break

    with _lock:
        _state["last_weather_ok"] = time.time()
        _state["weather"] = {
            "ts": time.time(), "temp_c": temp, "wind_kmh": wind,
            "temp_points": temp_points,
            "koldfaktor_c": kold, "solar_wm2": rad, "cloud_cover": cc,
            "forecast_temp_c": t_h, "forecast_drop_c": drop,
            "forecast_koldfaktor_c": kold_h, "forecast_solar_wm2": rad_h,
            "koldfaktor_drop_c": kold_drop,
            "series": list(zip(times[idx:idx + 13], temps[idx:idx + 13])),
            "koldfaktor_series": list(zip(times[idx:idx + 13],
                                          kold_series[idx:idx + 13])),
        }
        weather = dict(_state["weather"])

    client.publish("erik-tune/koldfaktor/c", kold, retain=True, qos=1)
    client.publish("erik-tune/forecast/koldfaktor_c", kold_h,
                   retain=True, qos=1)
    client.publish("erik-tune/solar/wm2", round(rad, 1), retain=True, qos=1)
    client.publish("erik-tune/forecast/solar_wm2", round(rad_h, 1),
                   retain=True, qos=1)
    client.publish("erik-tune/forecast/temp_c", t_h, retain=True, qos=1)
    client.publish("erik-tune/forecast/drop_c", drop, retain=True, qos=1)
    client.publish("erik-tune/weather/now",
                   json.dumps(weather, ensure_ascii=False), retain=True, qos=1)
    log(f"väder OK: {temp} C, köldfaktor {kold} C | prognos {horizon} h:"
        f" {t_h} C (sol {round(rad, 1)}/{round(rad_h, 1)} W/m2)")


def weather_loop():
    while True:
        try:
            poll_weather()
            _log_states.pop("weather_err", None)   # felet är läkt: logga nästa fel igen
        except Exception as exc:
            with _lock:
                if not _state["mqtt_error"]:
                    _state["mqtt_error"] = f"väderfel: {exc}"
            log_change("weather_err", f"väderfel: {exc}")
        time.sleep(int(CONFIG["weather"]["poll_interval_s"]))


# --------------------------------------------------------------------------
# Injektionshjärnan
# --------------------------------------------------------------------------

def get_sample(role):
    with _lock:
        s = _state["samples"].get(role)
    if s and time.time() - s["ts"] < 3600:
        return s["value"]
    return None


def log_energy_hour():
    """Tim-delta av den ACKUMULERADE fjv-energin (Kamstrup 'energy', MWh).

    Mätarens räknare är sanningen: inga integrationsfel som vid
    effektsampling, och differensen per timme är marsregressionens
    renaste beroendevariabel. Fältet kommer i MWh (123.456 = 1 kWh
    upplösning): tim-deltat konverteras och loggas som kWh i
    'fjv_energy_h_kwh'. Räknarbyte/nollställning (val < start) loggar
    inget Tim-delta, bara en rad i loggen."""
    with _lock:
        rec = _state["samples"].get("fjv_energy_mwh")
        e_hour = _state.get("energy_hour") or {}
    if not rec or time.time() - rec["ts"] > 7200:
        return
    val = float(rec["value"])
    hour = int(time.time() // 3600)
    if not e_hour:
        with _lock:
            _state["energy_hour"] = {"hour": hour, "start": val}
        return
    if hour == e_hour["hour"]:
        return
    delta_kwh = (val - e_hour["start"]) * 1000.0   # MWh -> kWh
    if delta_kwh >= 0:
        log_sample("fjv_energy_h_kwh", round(delta_kwh, 3))
    else:
        log_change("energy_reset",
                   f"fjv-energiräknare minskade ({e_hour['start']} -> {val} MWh): "
                   "nollställd/utbytt, tim-delta hoppas över")
    with _lock:
        _state["energy_hour"] = {"hour": hour, "start": val}



def current_ute():
    """Föredrar MQTT-ute; faller tillbaka på väder-APIts nu-prognos."""
    ute = get_sample("ute_temp_c")
    if ute is not None:
        return ute
    with _lock:
        w = _state["weather"]
    if w and time.time() - w["ts"] < 4000:
        return interp_weather_temp(w, time.time())
    return None


def interp_weather_temp(w, now):
    """REN FUNKTION (v0.24): Open-Meteos timtemperatur linjärt interpolerad
    till 'now' ur w["temp_points"] [(epoch, C), ...]. Utan punkter (äldre
    väder-dict) eller utanför intervallet: timmens värde w["temp_c"]."""
    pts = w.get("temp_points") or []
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t0 <= now <= t1 and t1 > t0 and v0 is not None and v1 is not None:
            return round(v0 + (v1 - v0) * (now - t0) / (t1 - t0), 2)
    return w.get("temp_c")


def weather_max_age_s():
    """Konfigurerad åldersgräns för väderdata; default 2 x pollintervallet."""
    wcfg = CONFIG["weather"]
    v = wcfg.get("max_age_s")
    return float(v) if v else 2.0 * float(wcfg.get("poll_interval_s", 1800))


def fresh_weather(w, now, max_age_s):
    """REN FUNKTION (v0.25): väder-dict om färsk, annars {} så att
    köldfaktor-/sol-/prognostermerna blir 0 i compute_inject."""
    if w and now - float(w.get("ts") or 0) <= float(max_age_s):
        return w
    return {}


def parse_esp32_status(payload):
    """REN FUNKTION (v0.26): tolka erik-tune/esp32/status-JSON från
    ESP32-injektorn. Returnerar dict med kända fält, eller None vid
    ogiltig payload. Okända/extra fält ignoreras."""
    try:
        d = json.loads(payload.decode("utf-8")
                       if isinstance(payload, (bytes, bytearray)) else payload)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    out = {}
    if isinstance(d.get("relay"), bool):
        out["relay"] = d["relay"]
    for k in ("temp_applied_c", "r_target_ohm", "r_code_ohm", "r_ab", "r_w",
              "rssi", "uptime_s"):
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = v
    for k in ("code", "seq_seen"):
        v = d.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    if isinstance(d.get("reason"), str):
        out["reason"] = d["reason"]
    if isinstance(d.get("ntp"), bool):
        out["ntp"] = d["ntp"]
    return out


ESP32_STATUS_MAX_AGE_S = 150.0   # ESP32 publicerar status var 30:e sekund


def injector_stale(esp32, now, max_age_s=ESP32_STATUS_MAX_AGE_S):
    """REN FUNKTION (v0.26): True om ESP32-injektorn inte går att lita på
    just nu -> regulatorn ska frysa bias-inlärningen (granskningspunkt #5).
    Ingen status mottagen alls (ts saknas) = ingen injector i drift = False.
    Annars: status äldre än max_age_s, eller LWT är "offline"."""
    if not esp32:
        return False
    ts = float(esp32.get("ts") or 0)
    if ts <= 0:
        return False
    if now - ts > float(max_age_s):
        return True
    return esp32.get("lwt") == "offline"


def esp32_chip(esp32, now, max_age_s=ESP32_STATUS_MAX_AGE_S):
    """REN FUNKTION (v0.26): (label, css-klass) för dashboard-chippen.
    Ingen status alls -> neutral '-'. Annars PÅ/AV + senaste värde,
    eller offline/stale."""
    if not esp32 or not esp32.get("ts"):
        return "ESP32: -", ""
    if injector_stale(esp32, now, max_age_s):
        return ("ESP32: offline/stale"
                + (f" ({esp32.get('lwt')})" if esp32.get("lwt") else ""), "warn")
    if esp32.get("relay"):
        t = esp32.get("temp_applied_c")
        c = esp32.get("code")
        return (f"ESP32: PÅ {t:.1f} °C"
                + (f" kod {c}" if c is not None else ""), "ok")
    r = esp32.get("reason") or "AV"
    return f"ESP32: AV ({r})", "warn"


def clip_inject(v, p):
    """Klipp till skärningen av [min_inject_c, max_inject_c] och hårdvarans
    [hw_min_c, hw_max_c] (v0.25), med två decimaler. Saknas hw-gränser
    används bara mjukvarugränserna (bakåtkompatibelt)."""
    lo = max(float(p["min_inject_c"]), float(p.get("hw_min_c", -1e9)))
    hi = min(float(p["max_inject_c"]), float(p.get("hw_max_c", 1e9)))
    return round(max(lo, min(hi, v)), 2)


def compute_inject(ute, w=None, p=None):
    """
    REN FUNKTION (testbar utan MQTT/DB): Inject = ute + offset +
    koldfaktorterm + solterm + prognosterm, klippt.
      ute: verklig utetemp (None => None, None)
      w:   väder-dict (koldfaktor_c, solar_wm2, forecast_drop_c)
      p:   injector-config (offset_c, *_gain, min/max)
    Med default (alla gains = 0, offset = 0) blir Inject = ute, dvs
    Influence = 0: man ser tydligt vad man gör när man vrider på parametrarna.
    OBS tecknet: HÖGRE inject = fejkad VARMARE ute = MINDRE värme till huset.
    """
    if ute is None:
        return None, None
    w = w or {}
    if p is None:
        p = CONFIG["injector"]
    inject = float(p["offset_c"])

    # v0.24: vindtillägget är OM-köldfaktorn minus OM:s EGEN temperatur
    # (ren vindeffekt), lagd på den lokala ute-tempen. Att jämföra OM-
    # köldfaktorn med den lokala givaren blandade in skillnaden givare/
    # modellcell som "vind". Äldre väder-dict utan temp_c: gamla beteendet.
    kold = w.get("koldfaktor_c")
    if kold is not None:
        ref = w.get("temp_c")
        wind = kold - (ref if ref is not None else ute)
        if wind < 0:
            inject += float(p["koldfaktor_gain"]) * wind  # kyliga halvan

    rad = w.get("solar_wm2") or 0.0
    inject += float(p["solar_gain"]) * rad / 100.0

    drop = w.get("forecast_drop_c")
    if drop is not None:
        inject += float(p["pre_gain"]) * drop  # kallare fram = mer värme nu

    inject += ute
    inject = clip_inject(inject, p)
    return inject, round(inject - ute, 2)


def _slope_c_h(hist, now, window_s):
    """Lutning (C/h) på RÅ rumstemp inom fönstret; None om för lite data.
    Husets tidskonstant är ~48 h: lutningar vida över learn_slope_max_c_h
    är vädring (fallande) eller kamin/ugn (stigande), inte radiatorreglering."""
    pts = [(ts, v) for ts, v in (hist or []) if now - ts <= int(window_s)]
    if len(pts) < 3 or now - pts[0][0] < int(window_s) / 3:
        return None
    t0 = pts[0][0]
    xs = [(ts - t0) / 3600.0 for ts, _ in pts]
    ys = [v for _, v in pts]
    n = float(len(xs))
    mx_ = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx_) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx_) ** 2 for x in xs)
    return num / den if den > 1e-9 else 0.0


def _t1_netfault(t1_hist, now, drop_c, window_s=3600, flow_lh=None,
                 flow_gate_lh=20.0):
    """T1-dipp: senaste T1 ligger mer än drop_c under timmens median (exkl.
    sista värdet) => returnerar dippen i C, annars None. Nätfel i
    fjv-nätet (Borlänge 26/11 kl 05: 74 -> 66,5 C) ska inte läras som
    husets underskott.
    v0.22: bara när primärflödet överstiger flow_gate_lh. Med EGEN ventil
    stängd/dämpad kyler stagnerande vatten vid givaren och T1 kollapsar
    (12°-testet 1/12 10:46: 67,4 -> 38,2 C var vårt eget test, inget
    nätfel). Borlänge-felet 26/11 hade normalt flöde och triggar vidare."""
    if flow_lh is not None and flow_lh < float(flow_gate_lh):
        return None          # egen ventil stängd: stagnationskylning, ej nätfel
    pts = [(ts, v) for ts, v in (t1_hist or []) if now - ts <= int(window_s)]
    if len(pts) < 4 or now - pts[0][0] < 1800:
        return None
    rest = sorted(v for _, v in pts[:-1])
    med = rest[len(rest) // 2]
    dip = med - pts[-1][1]
    return round(dip, 2) if dip >= float(drop_c) else None


# --------------------------------------------------------------------------
# v0.23: eco-schema - rena funktioner (testbara utan MQTT/DB/loop)
# --------------------------------------------------------------------------

def _parse_next_target(payload_text):
    """Validera + normalisera cmd/next_target. Dict eller None.
    {"target_c": 23.0, "at": "05:30"} = dagligen återkommande;
    {"target_c": 23.0, "deadline": "2026-12-24T05:30"} = engång.
    Fel (skräp-JSON, mål utanför 5-30, ogiltigt tidslag) => None,
    anroparen behåller föregående schema."""
    try:
        obj = json.loads(payload_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        tc = float(obj.get("target_c"))
    except (TypeError, ValueError):
        return None
    if not 5.0 <= tc <= 30.0:
        return None
    at, dl = obj.get("at"), obj.get("deadline")
    if at is not None:
        if not isinstance(at, str) or not re.match(r"^\d{1,2}:\d{2}$", at.strip()):
            return None
        h, m = at.strip().split(":")
        if int(h) > 23 or int(m) > 59:
            return None
        return {"target_c": round(tc, 1), "at": f"{int(h):02d}:{int(m):02d}"}
    if dl is not None:
        if not isinstance(dl, str):
            return None
        try:
            datetime.fromisoformat(dl.strip())
        except ValueError:
            return None
        return {"target_c": round(tc, 1), "deadline": dl.strip()}
    return None


def _next_deadline_ts(spec, tz_name, now):
    """Nästa förekomst av schemat som epoch. Returnerar (ts, one_shot):
    (None, False) = inget/ogiltigt schema; (ts, True) = engång (kan ligga i
    förfluten tid - fallback-logiken avgör); (ts, False) = daglig "at"-tid,
    alltid i framtiden (nästa förekomst, imorgon om den passerat idag)."""
    if not isinstance(spec, dict):
        return None, False
    try:
        tz = ZoneInfo(tz_name or "Europe/Stockholm")
    except Exception:
        tz = ZoneInfo("UTC")
    at = spec.get("at")
    if at:
        try:
            h, m = str(at).split(":")
            loc = datetime.fromtimestamp(float(now), tz)   # v0.24: ren funktion
            cand = loc.replace(hour=int(h), minute=int(m),
                               second=0, microsecond=0)
            if cand <= loc:
                cand += timedelta(days=1)
            return cand.timestamp(), False
        except (ValueError, TypeError):
            return None, False
    dl = spec.get("deadline")
    if dl:
        try:
            naive = datetime.fromisoformat(str(dl))
            if naive.tzinfo is None:
                naive = naive.replace(tzinfo=tz)
            return naive.timestamp(), True
        except ValueError:
            return None, False
    return None, False


def _k_upp_for(a, kold):
    """K_upp (K/h) vid en köldfaktor: linjär interpolering i frötabellen
    a["k_upp". Varmare än tabellen => varmaste bandet, kallare => kallaste
    (konservativt: längre förvärmning i kyla). Tom tabell => 0.5 K/h."""
    tab = a.get("k_upp") or {}
    if not tab:
        return 0.5
    pts = sorted((float(k), float(v)) for k, v in tab.items())
    k = float(kold)
    if k <= pts[0][0]:
        return pts[0][1]        # kallare än tabellen: kallaste bandets K/h
    if k >= pts[-1][0]:
        return pts[-1][1]      # varmare än tabellen: varmaste bandets K/h
    for (k0, v0), (k1, v1) in zip(pts, pts[1:]):
        if k0 <= k <= k1:
            f = (k - k0) / (k1 - k0) if k1 != k0 else 0.0
            return v0 + (v1 - v0) * f
    return pts[-1][1]


def evaluate_next_target(a, spec, kold, room_c, now, tz_name):
    """Beslut för eco-schemat. REN FUNKTION (muterar inget).
    Returnerar (action, deadline_ts, eta_s):
      'none'      - avvakta, eta_s = beräknad återhämtning + marginal
      'switch'    - optimal start NU (eller deadlinen nådd): sätt setpoint
      'fallback'  - engångs-deadline passerad + grace utan nytt mål: varm
                    fallback (fallback_target_c) + larm
      'drop'      - ogiltigt schema i config: släpp tyst
    eta räknas som max(0, mål - rum) / k_upp[band] + prewarm_margin_s.
    Rum okänt (None) => eta = marginalen (bytet sker vid deadlinen)."""
    ts, one_shot = _next_deadline_ts(spec, tz_name, now)
    if ts is None:
        return "drop", None, None
    if one_shot and now > ts + float(a.get("fallback_grace_s", 7200)):
        return "fallback", ts, None
    kupp = max(0.05, _k_upp_for(a, kold if kold is not None else 0.0))
    eta_s = float(a.get("prewarm_margin_s", 900))
    if room_c is not None:
        gap = max(0.0, float(spec.get("target_c", 0.0)) - float(room_c))
        eta_s += gap / kupp * 3600.0
    if now >= ts or now + eta_s >= ts:
        return "switch", ts, eta_s
    return "none", ts, eta_s


def auto_regulate(a, indoor, ar_hist, kold, pw, flow_lh, now, last_learn,
                  tapflow=None, t1_hist=None, mode=None, setpoint_age_s=None,
                  injector_stale=False):
    """
    REN FUNKTION (testbar utan MQTT/DB): självlärande rumsreglering (är/bör)
    med P-led på felet + lärt bias per köldfaktorband + snabb effekt-innerslinga.

      a:          auto-config-dict; MUTERAS (bands/p_bal består mellan anrop)
      indoor:     (ts, value) färskt rumsvärde, eller None
      ar_hist:    [(ts, value)] RÅ rumstemp-serie inom avg_window_s
      kold:       köldfaktor (fallboll prognostemp): bandindex
      pw, flow_lh: fjv-effekt kW / primärflöde l/h; kan vara None. Anroparen
                  skickar bara FÄRSKA värden (< power_max_age_s).
      tapflow:    tappvattenflöde m3/h (wmbus), färskt eller None: primär
                  tappindikator för DHW-grinden (v0.19)
      t1_hist:    [(ts, value)] RÅ T1-serie senaste timmen, för nätfelsvakten
      mode:       "shadow"|"active"|None (v0.22): i shadow fryser bias-
                  lärandet om learn_in_shadow != "on" (felet kan inte stängas)
      setpoint_age_s: sekunder sedan senaste börvärdesbyte (None = okänt):
                  inom settle_s fryser även detta bias-lärandet (transienten
                  efter målbyte är ingen bias-brist)
      injector_stale: True om ESP32-injektorn är offline/stale (v0.26,
                  granskningspunkt #5): frys bias-lärandet - om reläet släppt
                  ligger riktig utetemp på RVA:n och rumsfelet säger inget
                  om injectorns påverkan
      now:        epoch-sekunder; last_learn: epoch för senaste lärtillfälle
    Return: (reg, dirty). reg=None => reglering av / inga färska data.
    dirty=True <=> bands/p_bal uppdaterats (då sparar control_loop config).

    TECKENKONVENTION (v0.18): POSITIV corr = ÖKA värmebehovet = MER värme.
    control_loop applicerar den som Inject MINUS corr, eftersom HÖGRE inject
    = fejkad varmare ute = MINDRE värme till huset (värmekurvan faller).
    """
    if a.get("enabled") != "on":
        return None, False
    if isinstance(indoor, dict):
        # samples-post ({"ts", "value", ...}) accepteras: normalisera till
        # tupeln (ts, value) som resten av funktionen är kontrakterad för.
        indoor = (indoor.get("ts"), indoor.get("value"))
    if not indoor or now - indoor[0] > int(a["sample_max_age_s"]):
        return None, False
    if kold is None:
        return None, False

    # Trögt system (tidskonstant ca 48 h): fältfilter = 30-min-medel av RÅ
    # rumstemp (indoor_temp_c), inte momentanvärden (dörr, spis, sol...) och
    # INTE det redan filtrerade ar_c-värdet (v0.17:s bugg: rekursivt filter
    # med mångdubbelt längre eftersläpning). Serien måste täcka minst halva
    # fönstret (glesa zigbee-givare, ~12 min, är OK), annars momentanvärdet.
    win = int(a["avg_window_s"])
    hist = [(ts, v) for ts, v in (ar_hist or []) if now - ts <= win]
    if len(hist) >= 2 and now - hist[0][0] >= win / 2:
        ar = sum(v for _, v in hist) / len(hist)
    else:
        ar = indoor[1]       # uppstart: ingen täckande historik än

    bor = float(a["setpoint_c"])
    err = bor - ar          # positivt = för kallt = behöver MER värme
    band = int(kold // int(a["band_size"])) * int(a["band_size"])
    key = str(band)
    bias = float(a["bands"].get(key, 0.0))
    mx = float(a["max_correction_c"])
    dirty = False
    hold = abs(err) <= float(a["deadband_c"])

    # DHW-gate v0.19: primär indikator är wmbus-tappvattenflödet (läser 0
    # vid ren radiatorlast); backup är fjv-effekten. Primärflödestestet är
    # pensionerat (falska tappstopp i djupkyla 26/11, se changelog).
    # v0.22: tappmätaren är primär även för BACKUP-TRÖSKELN. Säger en färsk
    # mätare 0.0 (ren radiatorlast) krävs power_backup_kw (12 kW, t.ex.
    # värmareladdning 1/12 07:30: 14,5 kW / 483 l/h) för att gatera -
    # radiatoråterhämtning (1/12 12:00-12:09: 8,3-10 kW / 219-237 l/h)
    # loggas alltså inte längre som tappstopp. power_skip_kw (8 kW) gäller
    # bara när tapflow är okänt (mätare borta/stel).
    tapflow_on = (tapflow is not None
                  and tapflow > float(a.get("tapflow_skip_m3h", 0.05)))
    if tapflow_on:
        pw_tap = True
    elif tapflow is None:
        pw_tap = pw is not None and pw > float(a.get("power_skip_kw", 8.0))
    else:
        pw_tap = pw is not None and pw > float(a.get("power_backup_kw", 12.0))

    # Händelsevakter v0.19: lär bara i kvasi-jämvikt.
    slope = _slope_c_h(ar_hist, now, int(a.get("slope_window_s", 2700)))
    slope_hold = (slope is not None
                  and abs(slope) > float(a.get("learn_slope_max_c_h", 0.3)))
    t1_dip = _t1_netfault(t1_hist, now, float(a.get("netfault_drop_c", 5.0)),
                          flow_lh=flow_lh,
                          flow_gate_lh=float(a.get("netfault_flow_lh", 20.0)))
    net_hold = t1_dip is not None
    event_hold = slope_hold or net_hold

    # v0.22: bias-lärande fryses (a) i shadow - felet kan aldrig stängas när
    # någon annan styr, bias tickade +0,02/15 min monotont (1/12-natten) -
    # och (b) inom settle_s efter setpoint-byte: felet efter målbyte är en
    # transient (återhämtning), inte bias-brist (1/12 11:50: fel +0,40 mitt
    # i återhämtningen). p_bal lär vidare: balanseffekten per band är en
    # husegenskap, oberoende av vem som styr.
    shadow_freeze = (mode == "shadow"
                     and str(a.get("learn_in_shadow", "off")) != "on")
    settle_hold = (setpoint_age_s is not None
                   and setpoint_age_s < float(a.get("settle_s", 7200)))
    # v0.26 granskningspunkt #5: injector stale/offline -> frys också
    bias_hold = shadow_freeze or settle_hold or injector_stale
    frozen = ("shadow" if shadow_freeze
              else "settle" if settle_hold
              else "injector" if injector_stale else None)
    due = now - last_learn >= int(a["learn_interval_s"])
    would_learn = due and not event_hold and not hold

    # Innerslinga: effekt (kW) är snabbare än rumstempen (minuter mot
    # timmar). När huset ligger rätt lär vi bandets balanseffekt
    # (EMA 0.9/0.1); när det avviker driver effektgapet regleringen direkt.
    corr_p = 0.0
    if (pw is not None and not pw_tap and float(a["power_gain"]) > 0
            and not event_hold):
        if hold:
            if key not in a["p_bal"]:      # nytt band i frötabellen = spara
                dirty = True
            old = float(a["p_bal"].get(key, pw))
            new = round(old * 0.9 + pw * 0.1, 3)   # EMA mot verkligheten
            a["p_bal"][key] = new
            if abs(new - old) >= 0.05:   # bara märkbar ändring triggar sparning
                dirty = True
        elif key in a["p_bal"]:
            corr_p = max(-mx, min(mx,
                float(a["power_gain"]) * (float(a["p_bal"][key]) - pw)))
            # v0.19 riktningssäkring: innerslingan fär inte motarbeta
            # rumsfelet (26/11: corr_p -0,85 upphävde bias+P ca +0,72 medan
            # huset låg 0,5 C under börvärdet). Bara samma riktning som err;
            # innerslingan är fri som vanligt när felet är inom dödbandet.
            if err > float(a["deadband_c"]):
                corr_p = max(corr_p, 0.0)
            elif err < -float(a["deadband_c"]):
                corr_p = min(corr_p, 0.0)

    if hold:
        return {"err": 0.0, "corr": round(bias, 2), "band": band,
                "ar_c": round(ar, 2), "bor_c": bor, "bias": round(bias, 3),
                "new_bias": round(bias, 3), "learned": False,
                "learn_ts": last_learn, "hold": True, "pw": pw,
                "flow_lh": flow_lh, "pw_tap": pw_tap, "tapflow": tapflow,
                "corr_p": 0.0, "slope": slope, "slope_hold": slope_hold,
                "t1_dip": t1_dip, "net_hold": net_hold,
                "frozen": frozen, "would_learn": False}, dirty  # dödband
    corr = max(-mx, min(mx, bias + float(a["k_p"]) * err + corr_p))
    new_bias = bias
    learned = False
    if due and not event_hold and not bias_hold:
        new_bias = max(-mx, min(mx, bias + float(a["learn_rate"]) * err))
        a["bands"][key] = round(new_bias, 3)
        learned = True
        dirty = True
        last_learn = now      # lärtakt: max var 15 min (huset svarar i timmar)
    return {"err": round(err, 2), "corr": round(corr, 2), "band": band,
            "ar_c": round(ar, 2), "bor_c": bor, "bias": round(bias, 3),
            "new_bias": round(new_bias, 3), "learned": learned,
            "learn_ts": last_learn, "pw": pw, "flow_lh": flow_lh,
            "pw_tap": pw_tap, "tapflow": tapflow,
            "corr_p": round(corr_p, 2), "slope": slope,
            "slope_hold": slope_hold, "t1_dip": t1_dip,
            "net_hold": net_hold, "frozen": frozen,
            "would_learn": would_learn}, dirty



def apply_regulation(inject_c, reg, ute, p):
    """KORRIGERINGENS TECKEN (v0.18): positiv corr = öka värmebehovet = MER
    värme till huset. Reglercentralens kurva är FALLANDE, så mer värme fås
    genom LÄGRE inject: därför subtraheras corr (v0.17 adderade, vilket gav
    positiv återkoppling). Influence räknas EFTER klippningen så att
    "Influence = Inject - verklig ute" håller även vid tak/golv."""
    inject_c = clip_inject(inject_c - reg["corr"], p)
    return inject_c, round(inject_c - ute, 2)


def run_schedule(a, kold, room_c, now, tz_name):
    """v0.23-schemat utfört på auto-config a (MUTERAS; sparas vid ändring).
    Returnerar (deadline_ts, eta_s) för publiceringen.
    v0.24: ett engångsschema släpps vid "switch" ÄVEN när setpointen redan
    är målet - annars låg det kvar och gav falsk fallback efter grace."""
    nt = a.get("next_target")
    if not nt:
        return None, None
    action, nt_ts, nt_eta = evaluate_next_target(a, nt, kold, room_c, now,
                                                 tz_name)
    changed = False
    if action == "switch":
        if abs(float(a["setpoint_c"]) - float(nt["target_c"])) > 0.05:
            old_sp = a["setpoint_c"]
            a["setpoint_c"] = float(nt["target_c"])
            a["setpoint_ts"] = int(now)
            changed = True
            log(f"schemabyte: setpoint {old_sp} -> {a['setpoint_c']} "
                f"(mål {nt.get('target_c')} @ "
                f"{nt.get('at') or nt.get('deadline')}, eta "
                f"{int((nt_eta or 0) / 60)} min)")
        if "deadline" in nt:
            a["next_target"] = None   # engång: släppt efter bruk
            changed = True
    elif action == "fallback":
        a["next_target"] = None
        fb = float(a.get("fallback_target_c", 23.0))
        if float(a["setpoint_c"]) < fb - 0.5:
            a["setpoint_c"] = fb
            a["setpoint_ts"] = int(now)
        log("FELSAKER FALLBACK: engångs-deadline passerad utan "
            f"nytt mål - schemat släppt, setpoint "
            f"{a['setpoint_c']} (fallback_target_c {fb}). "
            "Kolla HA/automationen!")
        changed = True
    elif action == "drop":
        a["next_target"] = None
        log("next_target släppt: ogiltigt schema i config")
        changed = True
    if changed:
        save_config(CONFIG)               # schema + mål består omstart
    return nt_ts, nt_eta


def inject_payload(inject_c, influence_c, mode, now, seq, publish_on=True):
    """REN FUNKTION (v0.24): ESP32-kontraktet på erik-tune/inject/json.
    temp_c = None betyder "styr inte" (ingen ute-temp, eller publicering
    av): ESP32:n släpper reläet direkt. valid_s = hur länge värdet gäller;
    ESP32:n ska behandla ts + valid_s < nu som utgånget (vakthund)."""
    ok = publish_on and inject_c is not None
    inj = CONFIG["injector"]
    return {"temp_c": inject_c if ok else None,
            "influence_c": influence_c if ok else None,
            "mode": mode, "ts": int(now), "seq": int(seq),
            "valid_s": 3 * CYCLE_S,
            "hw_min_c": float(inj.get("hw_min_c", -35.0)),
            "hw_max_c": float(inj.get("hw_max_c", 20.0))}


def control_loop():
    seq = 0
    while True:
        try:
            with _lock:
                w = dict(_state["weather"] or {})
                samples = dict(_state["samples"])   # skalet kopieras; posterna ersätts aldrig
                last_learn = _state["last_learn"]
                last_prune = _state["last_prune"]
                now = time.time()
                max_age = weather_max_age_s()
                # v0.26: injector-stale (ingen färsk esp32/status / LWT offline)
                _state["injector_stale"] = injector_stale(_state["esp32"], now)
                stale = bool(w) and (now - float(w.get("ts") or 0)) > max_age
                if stale:
                    w = {}   # v0.25: gammal väderdata -> alla vädertermer 0
                    _state["weather_stale"] = True
                    log_change("weather_stale",
                               f"väderdata för gammal (> {int(max_age)} s): "
                               "köldfaktor/sol/prognos sätts till 0")
                else:
                    _state["weather_stale"] = False
                    _log_states.pop("weather_stale", None)

            # gallra samples.db ~en gång per dygn (logging.retention_days)
            if time.time() - last_prune >= 86400:
                removed = prune_samples(int(CONFIG["logging"].get("retention_days", 400)))
                with _lock:
                    _state["last_prune"] = time.time()
                if removed:
                    log(f"samples.db: gallrade {removed} rader (äldre än "
                        f"{CONFIG['logging'].get('retention_days')} dagar)")

            ute_now = current_ute()
            p = CONFIG["injector"]
            inject_c, influence_c = compute_inject(ute_now, w, p)

            # Regulatorn: ren funktion, all historik skickas som argument.
            a = CONFIG["auto"]
            # samples-post {"ts","value"}: auto_regulate vill ha tupel
            # (ts, value). v0.18 skickade dicten rakt av -> KeyError: 0
            # så fort självlärande reglering slogs på (allt annat körde ok).
            indoor = samples.get("indoor_temp_c")
            indoor = (indoor["ts"], indoor["value"]) if indoor else None
            pwrec = samples.get("fjv_power_kw")
            flrec = samples.get("fjv_flow_lh")
            tfrec = samples.get("tapwater_flow_m3h")
            tapflow = (tfrec["value"] if tfrec and
                       time.time() - tfrec["ts"] <= int(a["power_max_age_s"])
                       else None)
            pw = (pwrec["value"] if pwrec and
                  time.time() - pwrec["ts"] <= int(a["power_max_age_s"]) else None)
            flow_lh = (flrec["value"] if flrec and
                       time.time() - flrec["ts"] <= int(a["power_max_age_s"])
                       else None)
            kold = w.get("koldfaktor_c")
            if kold is None:
                kold = w.get("temp_c")   # fallboll: prognostemp som bandindex
            # RÅ rumstemp ur databasen (inte ar_c: rekursivt filter i v0.17);
            # lutningsvakten vill ha slope_window_s, nätfelsvakten T1-serien.
            hist_win = max(int(a["avg_window_s"]),
                           int(a.get("slope_window_s", 2700)))
            ar_hist = read_series("indoor_temp_c", hist_win)
            t1_hist = read_series("t1_c", 3600)
            # v0.24: schemat och regulatorn muterar CONFIG["auto"] => under
            # _cfg_lock, så att MQTT-/webbtrådar inte ändrar samtidigt.
            with _cfg_lock:
                # v0.23: eco-schemat körs FÖRE regulatorn (den ska se nya
                # målet) och före settle-beräkningen (bytet slår på klockan).
                room_now = indoor[1] if indoor else None
                nt_ts, nt_eta = run_schedule(a, kold, room_now, time.time(),
                                             CONFIG["location"].get("tz"))
                # v0.22: shadow-/settle-frysen behöver veta (a) vilket läge
                # ET kör i och (b) hur länge sedan börvärdet ändrades.
                sp_ts = a.get("setpoint_ts")
                setpoint_age_s = (time.time() - sp_ts) if sp_ts else None
                reg, dirty = auto_regulate(a, indoor, ar_hist, kold, pw,
                                           flow_lh, time.time(), last_learn,
                                           tapflow=tapflow, t1_hist=t1_hist,
                                           mode=CONFIG["injector"].get("mode"),
                                           setpoint_age_s=setpoint_age_s,
                                           injector_stale=bool(
                                               _state["injector_stale"]))
            if reg is not None:
                with _lock:
                    _state["last_learn"] = reg["learn_ts"]
                if reg["learned"]:
                    log(f"regulatorn lär: band {reg['band']}, "
                        f"fel {reg['err']:+.2f} C"
                        f" -> bias {reg['new_bias']:+.2f} C"
                        + (f", effekt {reg['pw']} kW"
                           if reg["pw"] is not None else ""))
                if reg["pw_tap"]:
                    # detaljerna i meddelandet är de färska värdena; log_change
                    # dedupar på hela strängen, så EN rad per pass räcker.
                    det = [p for p in (
                        f"effekt {reg['pw']} kW" if reg["pw"] is not None
                        else None,
                        f"flöde {reg['flow_lh']} l/h" if reg["flow_lh"] is not
                        None else None,
                        f"tappvatten {reg.get('tapflow')} m3/h"
                        if reg.get("tapflow") is not None else None,
                    ) if p]
                    log_change("tap",
                               "tappstopp: " + " / ".join(det)
                               + " - balansinlärning och "
                               "effekt-korrigeringen pausad")
                elif reg.get("net_hold"):
                    # VÄRDESTABILT meddelande (t1_dip varierar varje cykel;
                    # log_change dedupar på strängen => EN rad per fel).
                    log_change("net",
                               "inlärning pausad: fjv-nätfel? T1 mer än "
                               f"{a.get('netfault_drop_c', 5.0)} C under "
                               "timmedian - bias och balanseffekt lär inte "
                               "under felet")
                elif reg.get("slope_hold"):
                    # VÄRDESTABILT meddelande (slope varierar varje cykel);
                    # ny rad först om riktningen växlar fallande/stigande.
                    log_change("slope",
                               "inlärning pausad: "
                               + ("vädring? rumstemp faller"
                                  if (reg.get("slope") or 0) < 0
                                  else "kamin/ugn? rumstemp stiger")
                               + f" mer än "
                               f"{a.get('learn_slope_max_c_h', 0.3)} C/h - "
                               "bias och balanseffekt lär inte under händelsen")
                elif reg.get("frozen") and reg.get("would_learn"):
                    # v0.22: värdetabilt meddelande per orsak; log_change
                    # dedupar => EN rad per frysepisode.
                    if reg["frozen"] == "shadow":
                        log_change("frozen",
                                   "inlärning fryst: shadow-läge - bias lär "
                                   "inte när ET inte styr (felet kan inte "
                                   "stängas), balanseffekten lär vidare")
                    else:
                        log_change("frozen",
                                   "inlärning fryst: börvärdesbyte för "
                                   f"mindre än {int(a.get('settle_s', 7200)) // 3600} h "
                                   "sedan - bias lär inte under "
                                   "återhämtningstransienten")
                else:
                    with _log_lock:
                        for k in ("tap", "net", "slope", "frozen"):
                            _log_states.pop(k, None)   # lägena läkta

            # v0.19: råa givare ut på MQTT (HA-discovery). ute är temperaturen
            # regleringen FAKTISKT använder (MQTT-topic el. Open-Meteo-fallboll),
            # inne är den konfigurerade inne-rollens senaste värde. Publiceras
            # varje cykel oavsett om auto/inject är på, så HA-graferna syns alltid.
            if ute_now is not None:
                client.publish("erik-tune/ute/temp_c", round(ute_now, 2),
                               retain=True, qos=1)
            if indoor is not None:
                client.publish("erik-tune/room/temp_c", indoor[1],
                               retain=True, qos=1)
            # v0.23: schemat ut på MQTT (discovery-sensor "Erik Tune Nästa
            # mål"); tomt retained-meddelande töcker sensorn vid inget schema.
            if a.get("next_target"):
                ntp = dict(a["next_target"])
                ntp["eta_s"] = int(nt_eta) if nt_eta is not None else None
                if nt_ts:
                    try:
                        ntp["deadline_iso"] = datetime.fromtimestamp(
                            nt_ts, ZoneInfo(CONFIG["location"].get(
                                "tz", "Europe/Stockholm"))).isoformat()
                    except Exception:
                        ntp["deadline_iso"] = None
                client.publish("erik-tune/next_target/json",
                               json.dumps(ntp), retain=True, qos=1)
            else:
                client.publish("erik-tune/next_target/json", "",
                               retain=True, qos=1)

            batch = {}   # v0.24: cykelns mätvärden, EN commit i slutet
            if inject_c is not None and reg is not None:
                inject_c, influence_c = apply_regulation(
                    inject_c, reg, ute_now, p)
                client.publish("erik-tune/room/ar_c", reg["ar_c"],
                               retain=True, qos=1)
                client.publish("erik-tune/room/bor_c", reg["bor_c"],
                               retain=True, qos=1)
                batch["ar_c"] = reg["ar_c"]    # display/marsdata; regulatorn
                batch["err_c"] = reg["err"]    # läser RÅ indoor_temp_c
                if dirty:   # bands/p_bal uppdaterat: minnet består omstarten
                    save_config(CONFIG)
                with _lock:
                    _state["last_reg"] = reg
            publish_on = CONFIG["publish"].get("inject") == "on"
            if inject_c is not None:
                with _lock:
                    _state["inject_c"] = inject_c
                    _state["influence_c"] = influence_c
                    _state["last_calc"] = time.time()
                if publish_on:
                    client.publish("erik-tune/inject/temp_c", inject_c,
                                   retain=True, qos=1)
                    client.publish("erik-tune/influence/c", influence_c,
                                   retain=True, qos=1)
                client.publish("erik-tune/mode", CONFIG["injector"]["mode"],
                               retain=True, qos=1)
                client.publish("erik-tune/offset/c",
                               CONFIG["injector"]["offset_c"],
                               retain=True, qos=1)
                batch["inject_c"] = inject_c
                batch["influence_c"] = influence_c
            # v0.24: ESP32-kontraktet varje cykel, även utan värde (temp_c
            # null => ESP32 släpper reläet), med tidsstämpel och löpnummer.
            seq += 1
            client.publish("erik-tune/inject/json", json.dumps(inject_payload(
                inject_c, influence_c, CONFIG["injector"]["mode"],
                time.time(), seq, publish_on)), retain=True, qos=1)
            client.publish("erik-tune/heartbeat", "online", retain=True, qos=1)
            for role in ROLES:
                val = get_sample(role)
                if val is not None:
                    batch[role] = val
            log_samples(batch)
            log_energy_hour()
            HEARTBEAT_FILE.write_text(str(int(time.time())))
        except Exception:
            import traceback
            traceback.print_exc()
        time.sleep(CYCLE_S)


# ---------------------------------------------------------------------------
# Webgränssnitt (svenska, LAN-internt; ingen autentisering: aldrig portforw.)
# ---------------------------------------------------------------------------

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# v0.24: CSRF-vakt. Gränssnittet saknar inloggning (LAN-internt), så en
# webbsida från internet som öppnas i en webbläsare på LAN:et kunde annars
# POSTa till /offset, /setpoint m.fl. och ändra värmen. Webbläsare skickar
# Origin (POST) eller Referer; matchar värden inte Host avvisas begäran.
# Saknas båda (curl, skript) släpps POST igenom; det tillståndsändrande
# GET /geo/set kräver däremot en Referer från den egna sidan.
_UNSAFE_GET = {"/geo/set"}


def same_origin(headers) -> "bool | None":
    """REN FUNKTION: True/False om Origin/Referer matchar Host, None om
    webbläsaren inte skickade någon av dem."""
    host = (headers.get("host") or "").lower()
    src = headers.get("origin") or headers.get("referer") or ""
    if not src:
        return None
    return urllib.parse.urlsplit(src).netloc.lower() == host and bool(host)


async def csrf_guard(request, call_next):
    path = request.url.path
    if request.method == "POST" or path in _UNSAFE_GET:
        ok = same_origin(request.headers)
        if ok is False or (ok is None and path in _UNSAFE_GET):
            log_change("csrf", f"CSRF-vakt: avvisade {request.method} {path}"
                       f" (Origin/Referer {request.headers.get('origin') or request.headers.get('referer')})")
            return HTMLResponse("403: begäran kom inte från Erik Tunes egna "
                                "sidor", status_code=403)
    return await call_next(request)


if hasattr(app, "middleware"):          # teststubben saknar middleware
    app.middleware("http")(csrf_guard)

# v0.20: mobil-först, Ngenic Tune-inspirerat mörkt tema (guldaccent).
CSS = """
:root{--bg:#121212;--card:#2d2d2d;--line:#3f3f3f;--mut:#9e9e9e;--gold:#f5c518}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);
color:#fff;margin:0;color-scheme:dark;padding-bottom:calc(78px + env(safe-area-inset-bottom))}
header{display:flex;justify-content:space-between;align-items:center;gap:10px;
max-width:1000px;margin:0 auto;padding:14px 16px 6px}
header h1{font-size:1.05em;margin:0;letter-spacing:.12em;text-transform:uppercase;
display:flex;align-items:center;gap:10px}
main{max-width:1000px;margin:0 auto;padding:8px 14px 34px}
h2{font-size:.85em;letter-spacing:.1em;text-transform:uppercase;color:var(--mut);
margin:26px 4px 10px}
.card{background:var(--card);border-radius:14px;padding:15px 17px;margin:8px 0;
display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.card.col{display:block}
.card.col label{margin:0 0 4px}
.card.col .muted{display:block;margin:0 0 8px;font-size:.85em}
.card.col input,.card.col select{margin:0}
.big{font-size:1.9em;font-weight:700;font-variant-numeric:tabular-nums}
.lbl{color:var(--mut);font-size:.95em}
.muted{color:var(--mut)}
.warn{background:#3a2525}.ok{background:#25392b}
code{background:#1e1e1e;padding:1px 5px;border-radius:4px}
a{color:var(--gold);text-decoration:none}
.hero{position:relative;border-radius:18px;overflow:hidden;margin:6px 0 12px;
background:#1a1a1a;min-height:200px}
.hero img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.hero .ov{position:absolute;inset:0;
background:linear-gradient(180deg,rgba(8,8,8,.1) 30%,rgba(8,8,8,.82))}
.hero .vals{position:relative;z-index:1;display:flex;flex-wrap:wrap;
gap:6px 34px;padding:26px 22px 20px}
.hero .v .t{font-size:.72em;letter-spacing:.14em;text-transform:uppercase;color:var(--mut)}
.hero .v .n{font-size:2.7em;font-weight:700;line-height:1.05;font-variant-numeric:tabular-nums}
.hero .v .n small{font-size:.33em;font-weight:500;color:var(--mut);letter-spacing:0}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 4px}
.chip{background:var(--card);border-radius:999px;padding:7px 14px;font-size:.85em;color:#ddd}
.chip.ok{background:#25392b}.chip.warn{background:#3a2525}
.dot{width:10px;height:10px;border-radius:50%;display:inline-block;background:var(--mut)}
.dot.ok{background:#57c973}.dot.warn{background:#e05b4d}
.setbtns{display:flex;gap:8px;width:100%}
.setbtns form{flex:1}
.setbtns button{width:100%;margin-top:0;font-size:1.3em;padding:15px 0;border-radius:12px}
.setbtns button.cur{background:var(--gold);color:#141414}
form{display:inline}
label{display:block;margin:12px 0 4px;font-size:.9em;color:var(--mut)}
input,select{background:#1e1e1e;color:#fff;border:1px solid var(--line);
border-radius:10px;padding:11px 12px;width:100%;font-size:16px}
input:focus,select:focus{outline:2px solid var(--gold);outline-offset:-1px}
button{background:var(--gold);color:#141414;border:none;border-radius:10px;
padding:11px 18px;font-size:1em;font-weight:600;margin-top:10px;cursor:pointer}
button.ghost{background:transparent;color:#fff;border:1px solid var(--line)}
table{border-collapse:collapse;width:100%;display:block;overflow-x:auto}
td,th{padding:8px 10px;border-bottom:1px solid #262626;text-align:left;vertical-align:top;white-space:nowrap}
th{color:var(--mut);font-weight:600;font-size:.85em;text-transform:uppercase;letter-spacing:.06em}
nav.bottom{position:fixed;left:0;right:0;bottom:0;z-index:20;background:#1a1a1a;
border-top:1px solid #262626;display:flex;justify-content:space-around;
padding:6px 0 calc(7px + env(safe-area-inset-bottom))}
nav.bottom a{display:flex;flex-direction:column;align-items:center;gap:3px;
color:var(--mut);font-size:.68em;letter-spacing:.03em;padding:6px 12px;border-radius:12px}
nav.bottom a.act{color:var(--gold)}
nav.bottom svg{width:23px;height:23px}
@media(min-width:820px){
 body{padding-bottom:0}
 nav.bottom{position:static;border-top:0;background:transparent;
  justify-content:flex-start;gap:4px;max-width:1000px;margin:0 auto;padding:6px 16px}
 nav.bottom a{flex-direction:row;gap:8px;font-size:.85em}
 main,header{padding-left:16px;padding-right:16px}
}
"""

BASE_T = """<!doctype html><html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#121212">
<link rel="manifest" href="/static/manifest.webmanifest">
<link rel="icon" href="/static/icon-192.png" type="image/png">
<link rel="apple-touch-icon" href="/static/icon-192.png">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Erik Tune">
<title>Erik Tune</title><style>{{ css }}</style></head><body>
<header><h1>Erik Tune
<span class="dot {{ 'ok' if mqtt_ok else 'warn' }}" id="d-mqtt"
title="MQTT {{ 'ansluten' if mqtt_ok else 'nere' }}"></span></h1></header>
<main>{{ body }}</main>
<nav class="bottom">
<a href="/" class="{{ 'act' if active=='hem' }}">
 <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
 stroke-linecap="round" stroke-linejoin="round"><path d="M3 11l9-8 9 8v9a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/></svg>
 <span>Hem</span></a>
<a href="/tuning" class="{{ 'act' if active=='styrning' }}">
 <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
 stroke-linecap="round"><path d="M4 7h9M19 7h1M4 17h1M11 17h9"/>
 <circle cx="16" cy="7" r="2.2"/><circle cx="8" cy="17" r="2.2"/></svg>
 <span>Styrning</span></a>
<a href="/topics" class="{{ 'act' if active=='topics' }}">
 <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
 stroke-linecap="round"><path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/></svg>
 <span>Topics</span></a>
<a href="/setup" class="{{ 'act' if active=='installningar' }}">
 <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
 stroke-linecap="round"><circle cx="12" cy="12" r="3.2"/>
 <path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3l2 2M16.7 16.7l2 2M18.7 5.3l-2 2M7.3 16.7l-2 2"/></svg>
 <span>Inställningar</span></a>
</nav>
{% if dash %}<script src="/static/app.js" defer></script>{% endif %}
</body></html>"""

DASH_T = """
<div class="hero">
 <img src="/static/hero.svg" alt="">
 <div class="ov"></div>
 <div class="vals">
  <div class="v"><span class="t">Innegivare</span>
   <span class="n" id="v-ar">{{ ar }}<small> °C</small></span></div>
  <div class="v"><span class="t">Utomhus</span>
   <span class="n" id="v-ute">{{ ute }}<small> °C</small></span></div>
 </div>
</div>
<div class="chips">
 <span class="chip {{ 'ok' if mqtt_ok else 'warn' }}">MQTT {{ 'ansluten' if mqtt_ok else err }}</span>
 <span class="chip">Läge: {{ mode }}</span>
 <span class="chip {{ 'ok' if auto_on else 'warn' }}">{{ auto_lbl }}</span>
 <span class="chip">Väder: {{ last_weather }}</span>
 {% if weather_stale %}<span class="chip warn">Väderdata för gammal – köldfaktor/sol/prognos = 0</span>{% endif %}
 <span class="chip {{ esp32_cls }}" id="chip-esp32">{{ esp32_lbl }}</span>
</div>

<h2>Vår styrning</h2>
<div class="card"><span>Inject (fejkad utetemp)</span>
<span class="big" id="v-inject">{{ inject }} °C</span></div>
<div class="card"><span>Influence (vår Påverkan)</span>
<span class="big" id="v-influence">{{ influence }} °C</span></div>
<div class="card"><span>Bör-värde (mål rumstemperatur)</span>
<span class="big">{{ bor }} °C</span>
<a href="/tuning">Ändra i Styrning →</a></div>
{{ reg_status }}
{{ spark }}

<h2>MQTT-ingångar</h2>
<table><tr><th>Roll</th><th>Värde</th><th>Senast</th><th>Topic</th></tr>
{% for r in rows %}<tr><td>{{r.role}}</td><td>{{r.val}}</td>
<td class="muted">{{r.age}}</td><td class="muted">{{r.topic}}{{r.diag}}</td></tr>{% endfor %}
</table>

<h2>Väder, {{ place }} (Open-Meteo, lat {{lat}} lon {{lon}})</h2>
<div class="card"><span>Ute / Köldfaktor</span><span class="big">{{ w_temp }} / {{ w_kold }} °C</span></div>
<div class="card"><span>Vind / moln / sol</span><span class="muted">{{w_wind}} km/h, {{w_cc}} %, {{w_rad}} W/m²</span></div>
<div class="card"><span>Prognos {{pre_h}} h</span><span class="muted">{{w_ft}} °C (ändring {{w_drop}})</span></div>
<div class="card"><span>Köldfaktor prognos {{pre_h}} h</span><span class="muted">{{w_fk}} °C (ändring {{w_kold_drop}})</span></div>
{{ w_forecast_svg }}
"""

SETUP_T = """
<h2>Position: var på planeten?</h2>
<div class="card"><span>Valt ställe för väderprognos</span>
 <span class="big">{{ place }}<div class="muted">tidszon {{cfg["location"]["tz"]}} (styr prognos-indexet)</div></span></div>
<form method="get" action="/geo/search">
<label>Sök ort (Open-Meteo geokodning, svenska)</label>
<input name="q" placeholder="t.ex. Borlänge, Säter, Mora...">
<button>Sök</button></form>
<p class="muted">Välj träff i resultatlistan; koordinaterna lagras och styr
väder-APIt. Fine-justera lat/lon nedan till exakt tomt-position för bästa
gårdsprognos (microklimat, höjd över havet).</p>

<h2>MQTT-broker</h2>
<form method="post" action="/setup">
<label>Host</label><input name="host" value="{{cfg['mqtt']['host']}}" placeholder="192.168.1.10">
<label>Port</label><input name="port" value="{{cfg['mqtt']['port']}}">
<label>Användare (frivilligt)</label><input name="user" value="{{cfg['mqtt']['user']}}">
<label>Lösenord (frivilligt)</label><input name="passw" type="password" value="" autocomplete="new-password" placeholder="{{ '(sparat - lämna tomt för oförändrat)' if cfg['mqtt']['pass'] else '' }}">
<label>Topicutforskare (prenumerera på alla topics)</label>
<select name="explorer">
 <option value="on" {{ex1}}>on: listar allt som publiceras under /topics</option>
 <option value="off" {{ex2}}>off: prenumererar bara på rollerna</option>
</select>
<h2>Fine-position väder-API (fylls även i av ort-sökningen ovan)</h2>
<label>Latitud</label><input name="lat" value="{{cfg['location']['lat']}}">
<label>Longitud</label><input name="lon" value="{{cfg['location']['lon']}}">

<h2>MQTT-topics att prenumerera på</h2>
<table><tr><th>Roll</th><th>Topic-filter</th></tr>
{% for role, hint in roles.items() %}<tr>
<td>{{role}}<div class="muted">{{hint}}</div></td>
<td><input name="topic_{{role}}" value="{{cfg['topics'][role]}}"
   placeholder="t.ex. homeassistant/sensor/namn/state"></td></tr>{% endfor %}
</table>
<button>Spara</button></form>
<h2>Topics på brokern</h2>
<div class="card"><span>Sedda topics (senaste timmen, minnestabellen)</span>
<span class="big">{{ n_seen }}</span></div>
{% if seen_rows %}
<table><tr><th>Senast sedd topic</th><th>Värde</th></tr>
{% for r in seen_rows %}<tr>
<td>{{r.topic}}<div class="muted">{{r.age}}</div></td>
<td class="muted">{{r.payload}}</td></tr>{% endfor %}
</table>
{% endif %}
<p><a href="/topics">Öppna topicutforskaren: lista allt som publiceras,
sök på namn/värde och koppla en topic direkt till en roll - inga
topic-namn att skriva utantill.</a></p>
<p class="muted">Tips: HA-entiteter som inte redan finns på MQTT (SMHI-ute,
köldfaktorn, Tado) streamas enklast ut med en automation som gör
<code>mqtt.publish</code> vid varje ändring – se README.
Topics som publicerar JSON-objekt (t.ex. wmbus-mätarna) kopplas som
<code>topic|nyckel</code>, t.ex. <code>fjv/kamstrup/values|temp1</code> –
topicutforskaren bryter ut nycklarna automatiskt.</p>
"""

TUNE_T = """
<h2>Rumstemperatur: är/bör</h2>
<div class="card"><span>Är-värde (rumstemperatur)</span><span class="big">{{ ar }} °C</span></div>
<div class="card {{ 'ok' if auto_on else 'warn' }}">
<span>Självlärande reglering {{ 'PÅ' if auto_on else 'AV' }}</span>
<form method="post" action="/auto"><button>{{ 'Stäng av' if auto_on else 'Slå på' }}</button></form></div>
<div class="setbtns">
 <form method="post" action="/setpoint"><input type="hidden" name="v" value="22.5">
  <button class="{{ 'cur' if bor|string == '22.5' }}">22,5°</button></form>
 <form method="post" action="/setpoint"><input type="hidden" name="v" value="23.0">
  <button class="{{ 'cur' if bor|string == '23.0' }}">23,0°</button></form>
 <form method="post" action="/setpoint"><input type="hidden" name="v" value="23.5">
  <button class="{{ 'cur' if bor|string == '23.5' }}">23,5°</button></form>
</div>
<div class="card"><span>Bör-värde (mål rumstemperatur)</span>
<form method="post" action="/setpoint">
<input name="v" type="number" step="0.5" value="{{ bor }}">
<button>Spara</button></form></div>
{{ learn_table }}

<h2>Injektionsparametrar</h2>
<form method="post" action="/tuning">
<div class="card col"><label for="mode">Mode</label>
<select name="mode" id="mode">
 <option value="shadow" {{sel}}>shadow (publicerar, ESP32/digipot av)</option>
 <option value="active" {{sel2}}>active</option></select></div>

<div class="card col"><label for="offset_c">offset_c</label>
<span class="muted">konstant Påverkan; positiv = energibesparing</span>
<input name="offset_c" id="offset_c" value="{{i['offset_c']}}"></div>

<div class="card col"><label for="pre_gain">pre_gain</label>
<span class="muted">grader Inject per grads prognosändring; positiv = värmer ikapp köldknäcken</span>
<input name="pre_gain" id="pre_gain" value="{{i['pre_gain']}}"></div>

<div class="card col"><label for="pre_hours">pre_hours</label>
<span class="muted">prognoshorisont i timmar (1-48); husets tidskonstant är ~48 h - testa 12-24</span>
<input name="pre_hours" id="pre_hours" value="{{i['pre_hours']}}"></div>

<div class="card col"><label for="koldfaktor_gain">koldfaktor_gain</label>
<span class="muted">0-1 av vindavkylningen som fejkad extrakyla; dämpa: huset förlorar bara ~1,6 kWh/dag extra per m/s vind</span>
<input name="koldfaktor_gain" id="koldfaktor_gain" value="{{i['koldfaktor_gain']}}"></div>

<div class="card col"><label for="solar_gain">solar_gain</label>
<span class="muted">grader fejkad extra värme per 100 W/m²</span>
<input name="solar_gain" id="solar_gain" value="{{i['solar_gain']}}"></div>

<div class="card col"><label for="hw_min_c">hw_min_c (hårdvara)</label>
<span class="muted">lägst fejkad utetemp ESP32/digipot kan ge (°C)</span>
<input name="hw_min_c" id="hw_min_c" value="{{i['hw_min_c']}}"></div>

<div class="card col"><label for="hw_max_c">hw_max_c (hårdvara)</label>
<span class="muted">högst fejkad utetemp ESP32/digipot kan ge (°C)</span>
<input name="hw_max_c" id="hw_max_c" value="{{i['hw_max_c']}}"></div>

<div class="card col"><label for="pub">Publicera Inject/Influence</label>
<select name="pub" id="pub"><option value="on" {{p1}}>on</option>
<option value="off" {{p2}}>off</option></select></div>
<button>Spara</button></form>

<div class="card"><span>Inject (fejkad utetemp)</span>
<span class="big" id="v-inject">{{ inject }} °C</span></div>
<div class="card"><span>Influence (vår Påverkan)</span>
<span class="big" id="v-influence">{{ influence }} °C</span></div>
{{ spark }}

<h2>Formel</h2>
<p class="muted">Inject = ute + offset + koldfaktor_gain·(köldfaktor − ute, enbart kyliga)
+ solar_gain·sol/100 + pre_gain·(T_prognos(pre_hours) − ute), klippt till [min, max].
Influence = Inject − ute. Nollställda gains ger Inject = ute.</p>
"""


def render(body_t, dash=False, active="hem", **ctx):
    # autoescape=True: MQTT-payloads, topic-namn, söksträngar m.m. escapes
    # automatiskt (trasiga payloads kan inte sönder layouten). Betrodd
    # intern HTML (spark/forecast/learn_table/pager/role_opts/diag) skickas
    # in inslagen i Markup(...) av anroparen - se länkarna nedan.
    env = Environment(autoescape=True)
    body = env.from_string(body_t).render(**ctx)
    with _lock:
        mqtt_ok = bool(ctx.get("mqtt_ok", _state["mqtt_connected"]))
    return HTMLResponse(env.from_string(BASE_T).render(
        css=CSS, body=Markup(body), dash=dash, active=active,
        mqtt_ok=mqtt_ok))


def fmt_age(ts):
    if not ts:
        return "-"
    s = int(time.time() - ts)
    return f"{s//60} min" if s < 3600 else f"{s//3600} h"


def topic_diag(spec):
    """Diagnos-HTML for en rollkoppling utan friskt sample: talar om
    om topiken pratar pa busen och om JSON-nyckeln finns. Syns pa
    dashboardens ingangstabell sa fel kopplingar syns direkt."""
    if not spec:
        return ""
    base, _, key = spec.partition("|")
    with _lock:
        seen = _seen.get(base)
        fields = {k: v for k, v in (seen.get("fields") or {}).items()
                  if k not in _NOISE_KEYS} if seen else None
    if not seen:
        return ' <span class="warn">topic aldrig sedd sedan start</span>'
    out = f' <span class="warn">sedd {fmt_age(seen["ts"])} sedan</span>'
    if key and key not in (fields or {}):
        # nycklar/värden kommer från MQTT-payloads: escape:a även om hela
        # diag-blocket wrappas i Markup av anroparen (den stänger escape)
        ks = ", ".join(html.escape(k) for k in list(fields)[:6]) \
            if fields else "inga num. nycklar"
        out += (f' <span class="warn">nyckeln {html.escape(key)} saknas!'
                f' finns: {ks}</span>')
    return out


def spark_svg():
    def path_for(key, color):
        pts = read_series(key, 86400)
        if len(pts) < 2:
            return None, None
        vals = [p[1] for p in pts]
        lo, hi = min(vals), max(vals)
        pad = (hi - lo) or 1.0
        coords = " ".join(
            f"{(p[0] - pts[0][0]) / 86400 * 600:.0f},"
            f"{40 - (p[1] - lo) / pad * 36:.0f}" for p in pts)
        svg = (f'<svg width="600" height="44" style="margin-top:6px">'
               f'<polyline fill="none" stroke="{color}" stroke-width="2" '
               f'points="{coords}"/></svg>')
        return f"{lo:.1f}..{hi:.1f} °C (24 h)", svg
    rng_i, svg_i = path_for("inject_c", "#7ab8f5")
    rng_f, svg_f = path_for("influence_c", "#f5c518")
    html = ""
    if svg_i:
        html += (f'<div class="card"><span>Inject 24 h&nbsp;'
                 f'<span class="muted">{rng_i}</span></span>{svg_i}</div>')
    if svg_f:
        html += (f'<div class="card"><span>Influence 24 h&nbsp;'
                 f'<span class="muted">{rng_f}</span></span>{svg_f}</div>')
    return html


@app.get("/", response_class=HTMLResponse)
def dashboard():
    if not CONFIG["mqtt"]["host"]:
        return RedirectResponse("/setup")
    w = _state["weather"]
    s = _state["samples"]
    rows = []
    for role in ROLES:
        rec = s.get(role)
        spec = CONFIG["topics"][role] or ""
        stale = (not rec) or (time.time() - rec["ts"] > 1800)
        rows.append({
            "role": role,
            "val": f"{rec['value']:.2f}" if rec else "-",
            "age": fmt_age(rec["ts"]) if rec else "-",
            "topic": (rec["topic"] if rec else (spec or "-")),
            "diag": Markup(topic_diag(spec)) if stale else Markup(""),
        })

    forecast_svg = ""
    series = (w or {}).get("series") or []
    if series:
        vals = [v for _, v in series]
        lo, hi = min(vals), max(vals)
        pad = (hi - lo) or 1.0
        coords = " ".join(f"{i * 50},{40 - (v - lo) / pad * 36:.0f}"
                          for i, (_, v) in enumerate(series))
        forecast_svg = ('<div class="card"><span>Prognos 12 h</span>'
                        '<svg width="600" height="44" style="margin-top:6px">'
                        '<polyline fill="none" stroke="#7ab8f5" stroke-width="2"'
                        f' points="{coords}"/></svg></div>')

    a = CONFIG["auto"]
    rec = _state["samples"].get("indoor_temp_c")
    ar = f"{rec['value']:.1f}" if rec else "-"
    learn_rows = ""
    for bd, v in sorted(((int(k), val) for k, val in a["bands"].items()),
                        reverse=True)[:12]:
        learn_rows += (f"<tr><td>{bd} … {bd + int(a['band_size'])} °C"
                       f" köldfaktor</td><td>{v:+.2f} °C</td></tr>")
    bands_table = ""
    if learn_rows:
        bands_table = ("<h2>Regulatorns minne (inlärd korrigering per"
                       " köldfaktorband)</h2><table><tr><th>Band</th>"
                       "<th>Korrigering</th></tr>"
                       f"{learn_rows}</table>"
                       '<p class="muted">Positiv korrigering = ökat'
                       " värmebehov: Inject sänks med samma belopp"
                       " (högre inject = fejk varmare = mindre värme).</p>")
    reg_status = ""
    if _state.get("last_reg"):
        lg = _state["last_reg"]
        reg_status = (f'<div class="card"><span>Senaste reglering</span>'
                      f'<span class="muted">fel {lg["err"]} °C'
                      f', korrigering {lg["corr"]} °C (positivt = mer värme),'
                      f' band {lg["band"]}'
                      + (f', effekt {lg["pw"]} kW'
                         if lg.get("pw") is not None else '')
                      + (', tappstopp: regleringen pausad'
                         if lg.get("pw_tap") else '')
                      + '.</span></div>')

    auto_on = (a.get("enabled") == "on")
    # chip-text: shadow-läget styr inget fysiskt - det SKALL synas
    if not auto_on:
        auto_lbl = "Inlärning AV"
    elif CONFIG["injector"]["mode"] == "shadow":
        auto_lbl = "Inlärning PÅ (shadow)"
    else:
        auto_lbl = "Reglering PÅ (active)"

    return render(DASH_T, dash=True, active="hem",
        mqtt_ok=_state["mqtt_connected"],
        host=CONFIG["mqtt"]["host"] or "-",
        place=CONFIG["location"].get("place") or "-",
        err=_state["mqtt_error"] or "inte ansluten",
        mode=CONFIG["injector"]["mode"],
        auto_lbl=auto_lbl,
        last_weather=(f"senast {fmt_age(_state['last_weather_ok'])}"
                      if _state["last_weather_ok"] else "väntar på svar"),
        weather_stale=bool(_state.get("weather_stale")),
        esp32_lbl=esp32_chip(_state.get("esp32") or {}, time.time())[0],
        esp32_cls=esp32_chip(_state.get("esp32") or {}, time.time())[1],
        inject=_state["inject_c"], influence=_state["influence_c"],
        off=CONFIG["injector"]["offset_c"],
        ute=current_ute(), rows=rows,
        lat=CONFIG["location"]["lat"], lon=CONFIG["location"]["lon"],
        w_temp=((w or {}).get("temp_c", "-")),
        w_kold=((w or {}).get("koldfaktor_c", "-")),
        w_wind=((w or {}).get("wind_kmh", "-")),
        w_cc=((w or {}).get("cloud_cover", "-")),
        w_rad=((w or {}).get("solar_wm2", "-")),
        w_ft=((w or {}).get("forecast_temp_c", "-")),
        w_drop=((w or {}).get("forecast_drop_c", "-")),
        w_fk=((w or {}).get("forecast_koldfaktor_c", "-")),
        w_kold_drop=((w or {}).get("koldfaktor_drop_c", "-")),
        pre_h=CONFIG["injector"]["pre_hours"],
        spark=Markup(spark_svg()), w_forecast_svg=Markup(forecast_svg),
        ar=ar, bor=a["setpoint_c"],
        auto_on=auto_on, learn_table=Markup(bands_table),
        reg_status=Markup(reg_status))


# --------------------------------------------------------------- v0.20 webb
# Statiska filer (PWA-manifest, service worker, ikoner, hero-bild). Namnet
# vitlistas: inga sökvägar, inga punkter, kända filändelser -> inget
# path-traversal och inget slumpinnehåll från disken.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_TYPES = {".svg": "image/svg+xml", ".png": "image/png",
                 ".js": "text/javascript", ".webmanifest":
                 "application/manifest+json", ".css": "text/css"}


@app.get("/static/{fname}")
def static_file(fname: str):
    p = Path(fname)
    if (p.name != fname or not p.suffix
            or p.suffix.lower() not in _STATIC_TYPES
            or not (_STATIC_DIR / p.name).is_file()):
        return HTMLResponse("finns inte", status_code=404)
    return FileResponse(_STATIC_DIR / p.name,
                        media_type=_STATIC_TYPES[p.suffix.lower()])


@app.get("/api/state")
def api_state():
    """Live-värden för app.js tyst pollning (ingen sidomladdning)."""
    rec = _state["samples"].get("indoor_temp_c")
    return JSONResponse({
        "ar": f"{rec['value']:.1f}" if rec else "-",
        "bor": CONFIG["auto"]["setpoint_c"],
        "ute": current_ute(),
        "inject": _state["inject_c"], "influence": _state["influence_c"],
        "mode": CONFIG["injector"]["mode"],
        "mqtt_ok": bool(_state["mqtt_connected"]),
        "last_weather": (f"senast {fmt_age(_state['last_weather_ok'])}"
                         if _state["last_weather_ok"]
                         else "väntar på svar"),
        "weather_stale": bool(_state.get("weather_stale")),
        "weather_age_s": (int(time.time() - (_state["weather"] or {}).get("ts", 0))
                          if _state["weather"] else None),
        # v0.26: ESP32-injektorns status (granskningspunkt #5)
        "esp32": dict(_state.get("esp32") or {}),
        "esp32_age_s": (int(time.time() - _state["esp32"].get("ts", 0))
                        if _state.get("esp32") else None),
        "injector_stale": bool(_state.get("injector_stale")),
    })


@app.get("/setup", response_class=HTMLResponse)
def setup_get():
    with _lock:
        seen = sorted(_seen.items(), key=lambda kv: kv[1]["ts"], reverse=True)
    def _disp(d):
        f = d.get("fields")
        if f:
            f = {k: v for k, v in f.items() if k not in _NOISE_KEYS}
            return " ".join(f"{k}={v}" for k, v in list(f.items())[:5])
        return d["payload"][:40]

    seen_rows = [{"topic": t, "payload": _disp(d),
                  "age": fmt_age(d["ts"])} for t, d in seen[:12]]
    ex = CONFIG["mqtt"].get("explorer", "on")
    return render(SETUP_T, active="installningar", cfg=CONFIG, roles=ROLES,
                  place=CONFIG["location"].get("place") or "inte valt",
                  seen_rows=seen_rows, n_seen=len(seen),
                  ex1="selected" if ex != "off" else "",
                  ex2="selected" if ex == "off" else "")


GEO_T = """
<h2>Ort-sökning: "{{ q }}"</h2>
{% if hits %}
<table><tr><th>Ställe</th><th>Koordinater</th><th></th></tr>
{% for h in hits %}<tr>
<td>{{ h.name }}<div class="muted">{{ h.admin }}, {{ h.country }}</div></td>
<td class="muted">{{ h.lat }}, {{ h.lon }}</td>
<td><a href="/geo/set?lat={{ h.lat }}&lon={{ h.lon }}&tz={{ h.tz }}&name={{ h.name_url }}">Välj</a></td>
</tr>{% endfor %}
</table>
{% else %}
<p class="muted">Inga träffar - prova annan stavning eller sök på närmaste
tätort.</p>{% endif %}
<p><a href="/setup">&laquo; Tillbaka till konfigureringen</a></p>
"""

GEO_URL = ("https://geocoding-api.open-meteo.com/v1/search"
           "?name={q}&count=8&language=sv&format=json")

TOPICS_T = """
<h2>Topics som publiceras på brokern</h2>
<form method="get" action="/topics">
<label>Filtrera (sök i topic-namn eller värde)</label>
<input name="q" value="{{ q }}">
<label><input type="checkbox" name="showall" {{ allsel }}>
Visa även HA-discovery, egna erik-tune och systemtopics</label>
<button>Filtrera</button></form>
<p class="muted">{{ n }} rader visas på sidan (av {{ total }} filtrerade;
{{ seen_total }} topics sedda totalt; sortering: senast sedd först).
Retained-meddelanden syns direkt efter anslutning.
JSON-topics (t.ex. wmbus-mätare) listas per nyckel: raden
<code>fjv/kamstrup/values ◆ temp1</code> kopplar rollen till
<code>fjv/kamstrup/values|temp1</code>.</p>
<table><tr><th>Topic</th><th>Senaste värde</th><th>Senast</th>
<th>Koppla till roll</th></tr>
{% for r in rows %}
<tr><td>{{r.topic}}</td><td class="muted">{{r.payload}}</td>
<td class="muted">{{r.age}}</td><td>
<form method="post" action="/topics/use">
<input type="hidden" name="topic" value="{{r.assign}}">
<select name="role">{{role_opts}}</select>
<button>Använd</button></form></td></tr>
{% endfor %}
</table>
{{ pager }}
<p><a href="/setup">&laquo; Tillbaka till konfigureringen</a></p>
"""


@app.get("/topics", response_class=HTMLResponse)
def topics(q: str = "", showall: str = "", page: int = 1):
    """Topicutforskare: se allt som publiceras, filtrera, koppla till roll."""
    with _lock:
        items = list(_seen.items())
    items.sort(key=lambda kv: kv[1]["ts"], reverse=True)
    seen_total = len(items)
    if not showall:
        items = [(t, d) for t, d in items if not (
            t.startswith("homeassistant/") and t.endswith("/config"))
            and not t.startswith("erik-tune/")
            and not t.startswith("$")]
    qf = (q or "").strip().lower()
    if qf:
        def _hit(t, d):
            if qf in t.lower() or qf in d["payload"].lower():
                return True
            for k, v in (d.get("fields") or {}).items():
                if qf in k.lower() or qf in str(v).lower():
                    return True   # sök även på JSON-nyckel/värde
            return False
        items = [(t, d) for t, d in items if _hit(t, d)]
    all_rows = []
    for t, d in items:      # ALLA filtrerade topics, ingen 200-topp
        fields = d.get("fields") or {}
        if not showall:    # brus som rssi/battery doljs; "visa alla" tar fram allt
            fields = {k: v for k, v in fields.items()
                      if k not in _NOISE_KEYS}
        if fields:   # JSON-topic: en rad per nyckel = valbara direkt
            for k in sorted(fields):
                all_rows.append({"topic": f"{t} ◆ {k}",
                                 "payload": str(fields[k]),
                                 "age": fmt_age(d["ts"]),
                                 "assign": f"{t}|{k}"})
        else:
            rows_ = {"topic": t, "payload": d["payload"],
                    "age": fmt_age(d["ts"]), "assign": t}
            all_rows.append(rows_)
    PAGE = 250
    n_pages = (len(all_rows) + PAGE - 1) // PAGE
    page = max(1, min(page, n_pages or 1))
    rows = all_rows[(page - 1) * PAGE: page * PAGE]

    def _link(p):
        params = {}
        if q:
            params["q"] = q
        if showall:
            params["showall"] = "1"
        params["page"] = str(p)
        return f'<a href="/topics?{urllib.parse.urlencode(params)}">{p}</a>'

    if n_pages > 1:
        parts = [f"<strong>{p}</strong>" if p == page else _link(p)
                 for p in range(1, n_pages + 1)]
        pager = '<p class="muted">Sida: ' + " ".join(parts) + "</p>"
    else:
        pager = ""
    role_opts = "".join(f'<option value="{r}">{r}</option>' for r in ROLES)
    return render(TOPICS_T, active="topics", rows=rows, q=q or "",
                  role_opts=Markup(role_opts),
                  allsel="checked" if showall else "",
                  n=len(rows), total=len(all_rows),
                  seen_total=seen_total, pager=Markup(pager))


@app.post("/topics/use")
async def topics_use(request: Request):
    """Koppla en sedd topic till en roll (från topicutforskaren)."""
    f = await request.form()
    role, topic = f.get("role", ""), f.get("topic", "").strip()
    if role in ROLES and topic:
        with _cfg_lock:
            CONFIG["topics"][role] = topic
            save_config(CONFIG)
        _mqtt_rebuild.set()  # prenumerera om med den nya rollkopplingen
        log(f"rollkoppling: {role} <- {topic}")
    return RedirectResponse("/setup", status_code=303)


@app.get("/geo/search", response_class=HTMLResponse)
def geo_search(q: str = ""):
    """Slå upp ort via Open-Meteos geokodnings-API, serversidat (ingen JS)."""
    q = (q or "").strip()
    if len(q) < 2:
        return RedirectResponse("/setup")
    try:
        r = requests.get(GEO_URL.format(q=urllib.parse.quote(q)), timeout=20)
        r.raise_for_status()
        results = r.json().get("results") or []
    except Exception:
        results = []
    hits = [{"name": g["name"],
             "admin": g.get("admin1") or "",
             "country": g.get("country") or "",
             "lat": round(g["latitude"], 4),
             "lon": round(g["longitude"], 4),
             "tz": g.get("timezone") or "",
             "name_url": urllib.parse.quote(g["name"])}
            for g in results]
    return render(GEO_T, active="installningar", q=q, hits=hits)


@app.get("/geo/set")
def geo_set(lat: float = 0.0, lon: float = 0.0, tz: str = "", name: str = ""):
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        with _cfg_lock:
            CONFIG["location"]["lat"] = lat
            CONFIG["location"]["lon"] = lon
            CONFIG["location"]["place"] = name or f"{lat}, {lon}"
            # tidszonen styr både Open-Meteos tidsstämplar och _now_label:
            # index i prognosserien blir rätt oavsett containerns TZ
            tz = (tz or "").strip()
            if tz:
                try:
                    ZoneInfo(tz)   # ogiltig tidszon förkastas tyst
                    CONFIG["location"]["tz"] = tz
                except Exception:
                    pass
            save_config(CONFIG)
    return RedirectResponse("/setup", status_code=303)


def _form_to_config_ports(f):
    """v0.24: lösenordet visas inte längre i formuläret. Tomt fält med
    samma användare = behåll lösenordet; tom användare = inget lösenord."""
    user = f.get("user", "").strip()
    passw = f.get("passw", "")
    if not passw and user and user == CONFIG["mqtt"]["user"]:
        passw = CONFIG["mqtt"]["pass"]
    if not user:
        passw = ""
    mqtt_changed = any([
        f.get("host", "") != CONFIG["mqtt"]["host"],
        f.get("port", str(CONFIG["mqtt"]["port"])) != str(CONFIG["mqtt"]["port"]),
        user != CONFIG["mqtt"]["user"],
        passw != CONFIG["mqtt"]["pass"]])
    CONFIG["mqtt"].update({"host": f.get("host", "").strip(),
                           "port": int(f.get("port") or 1883),
                           "user": user,
                           "pass": passw})
    return mqtt_changed


@app.post("/setup")
async def setup_post(request: Request):
    global CONFIG
    f = await request.form()
    with _cfg_lock:
        mqtt_changed = _setup_apply(f)
    if mqtt_changed:
        _mqtt_rebuild.set()
    return RedirectResponse("/", status_code=303)


def _setup_apply(f) -> bool:
    """/setup-formuläret till CONFIG (anropas under _cfg_lock)."""
    mqtt_changed = _form_to_config_ports(f)
    ex = "off" if f.get("explorer") == "off" else "on"
    if ex != CONFIG["mqtt"].get("explorer", "on"):
        CONFIG["mqtt"]["explorer"] = ex
        mqtt_changed = True
    try:
        CONFIG["location"]["lat"] = float(f.get("lat"))
        CONFIG["location"]["lon"] = float(f.get("lon"))
    except (TypeError, ValueError):
        pass  # ogiltig position ignoreras, konfig behålls
    old_topics = dict(CONFIG["topics"])
    for role in ROLES:
        CONFIG["topics"][role] = f.get(f"topic_{role}", "").strip()
    if CONFIG["topics"] != old_topics:
        mqtt_changed = True   # nya rollkopplingar: prenumerera om NU
    save_config(CONFIG)
    return mqtt_changed


def bands_and_status():
    """Styrning-sidans regulator-block: bands-minnet + senaste reglersvar."""
    a = CONFIG["auto"]
    rows_html = ""
    for bd, v in sorted(((int(k), val) for k, val in a["bands"].items()),
                        reverse=True)[:12]:
        rows_html += (f"<tr><td>{bd} … {bd + int(a['band_size'])} °C"
                      f" köldfaktor</td><td>{v:+.2f} °C</td></tr>")
    out = ""
    if rows_html:
        out += ("<h2>Regulatorns minne (inlärd korrigering per"
                " köldfaktorband)</h2><table><tr><th>Band</th>"
                "<th>Korrigering</th></tr>"
                f"{rows_html}</table>"
                '<p class="muted">Positiv korrigering = ökat värmebehov:'
                " Inject sänks med samma belopp (högre inject = fejk"
                " varmare = mindre värme).</p>")
    if _state.get("last_reg"):
        lg = _state["last_reg"]
        out += (f'<p class="muted">Senaste reglering: fel {lg["err"]} °C'
                f', korrigering {lg["corr"]} °C (positivt = mer värme),'
                f' band {lg["band"]}'
                + (f', effekt {lg["pw"]} kW' if lg.get("pw") is not None
                   else '')
                + (', tappstopp: regleringen pausad' if lg.get("pw_tap")
                   else '')
                + '.</p>')
    return out


@app.get("/tuning", response_class=HTMLResponse)
def tune_get():
    i = CONFIG["injector"]
    a = CONFIG["auto"]
    rec = _state["samples"].get("indoor_temp_c")
    ar = f"{rec['value']:.1f}" if rec else "-"
    return render(TUNE_T, active="styrning", i=i,
                  ar=ar, bor=a["setpoint_c"],
                  auto_on=(a.get("enabled") == "on"),
                  learn_table=Markup(bands_and_status()),
                  inject=_state["inject_c"], influence=_state["influence_c"],
                  spark=Markup(spark_svg()),
                  sel="selected" if i["mode"] == "shadow" else "",
                  sel2="selected" if i["mode"] == "active" else "",
                  p1="selected" if CONFIG["publish"]["inject"] == "on" else "",
                  p2="selected" if CONFIG["publish"]["inject"] == "off" else "")


@app.post("/tuning")
async def tune_post(request: Request):
    global CONFIG
    f = await request.form()
    with _cfg_lock:
        _tune_apply(f)
    return RedirectResponse("/tuning", status_code=303)


def _tune_apply(f) -> None:
    """/tuning-formuläret till CONFIG (anropas under _cfg_lock)."""
    i = CONFIG["injector"]
    i["mode"] = "active" if f.get("mode") == "active" else "shadow"
    for k in ("offset_c", "pre_gain", "koldfaktor_gain", "solar_gain",
              "hw_min_c", "hw_max_c"):
        try:
            i[k] = float(f.get(k) or 0)
        except ValueError:
            pass
    old_ph = i.get("pre_hours", 6)
    try:
        i["pre_hours"] = max(1, min(48, int(f.get("pre_hours") or 6)))
    except ValueError:
        pass
    if i["pre_hours"] != old_ph:
        _mqtt_rebuild.set()   # oppublicera discovery: ny horisont i namnen
    CONFIG["publish"]["inject"] = "off" if f.get("pub") == "off" else "on"
    save_config(CONFIG)


@app.post("/offset")
async def offset_post(request: Request):
    """Snabbjustering av Påverkan från dashboarden (samma som HA-slidern).
    v0.24: samma väg som MQTT-kommandot (lås, sparning, publicering)."""
    f = await request.form()
    try:
        v = round(float(f.get("v")), 2)
        if -30 <= v <= 30:
            with _cfg_lock:
                changed = _apply_cmd("offset", str(v))
                if changed:
                    save_config(CONFIG)
            if changed:
                publish_state()
    except (TypeError, ValueError):
        pass  # ogiltig inmatning ignoreras, värdet behålls
    return RedirectResponse("/", status_code=303)


@app.post("/setpoint")
async def setpoint_post(request: Request):
    """Bör-värde (mål rumstemperatur) från dashboarden.
    v0.24: samma väg som cmd/setpoint - settle-klockan startas och ett
    aktivt schema rensas (manuellt vinner), precis som från HA."""
    f = await request.form()
    try:
        v = round(float(f.get("v")), 1)
        if 5 <= v <= 30:
            with _cfg_lock:
                changed = _apply_cmd("setpoint", str(v))
                if changed:
                    save_config(CONFIG)
            publish_state()
            log(f"börvärde = {v} C (webben)")
    except (TypeError, ValueError):
        pass
    return RedirectResponse("/tuning", status_code=303)


@app.post("/auto")
async def auto_post():
    """Slå på/av självlärande rumsreglering."""
    with _cfg_lock:
        CONFIG["auto"]["enabled"] = (
            "off" if CONFIG["auto"].get("enabled") == "on" else "on")
        save_config(CONFIG)
    log(f"självlärande reglering: {CONFIG['auto']['enabled'].upper()}")
    return RedirectResponse("/tuning", status_code=303)


@app.get("/healthz")
def healthz():
    age = None
    if HEARTBEAT_FILE.exists():
        age = time.time() - HEARTBEAT_FILE.stat().st_mtime
    if age is None or age > 600:
        return HTMLResponse("stale", status_code=503)
    return HTMLResponse("ok")


# --------------------------------------------------------------------------
# Start
# --------------------------------------------------------------------------

if __name__ == "__main__":
    log("Erik Tune startar: webb på port "
        f"{WEB_PORT}, data i {DATA}, mqtt {CONFIG['mqtt']['host'] or 'ej satt'}"
        f" | mode {CONFIG['injector']['mode']}, reglering "
        f"{CONFIG['auto'].get('enabled', 'off')}")
    threading.Thread(target=mqtt_manager, daemon=True).start()
    threading.Thread(target=weather_loop, daemon=True).start()
    threading.Thread(target=control_loop, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=WEB_PORT, log_level="warning")

