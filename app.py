#!/usr/bin/env python3
"""
MQTT RVA Heat: en egen fristående värmeregulator i EN Python-fil.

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
  mqtt-rva-heat/inject/temp_c     retain, QoS1   fejkad utetemp (ESP32/digipoten prenumerar)
  mqtt-rva-heat/influence/c       retain, QoS1   Inject - verklig utetemp
  mqtt-rva-heat/mode              retain         shadow | active
  mqtt-rva-heat/heartbeat         retain + LWT   "online"/"offline"
  mqtt-rva-heat/koldfaktor/c      retain         köldfaktorn just nu (beräknas: ingen API har den)
  mqtt-rva-heat/forecast/koldfaktor_c retain     köldfaktorn på prognoshorisonten
  mqtt-rva-heat/weather/now       retain, JSON   aktuellt väder + koldfaktorserien + prognos
  mqtt-rva-heat/sec/fram_c        retain, QoS1   sekundär framledning (MATAS av givaren, ej av oss)
  mqtt-rva-heat/sec/retur_c       retain, QoS1   sekundär returledning (samma)
  mqtt-rva-heat/sec/delta_k       retain, QoS1   fram - retur (härleds här; observation, ej reglering)

Säkerhet: "shadow" är default. Mode "active" är bara en markering för
ESP32-sidan; själva watchdog-logiken (heartbeat-timeout -> digipot till fast
0C-värde) sitter i ESP32:n - se projektanteckningarna.

Kör: all konfiguration via /setup i webgränssnittet; sparas i /data/config.json.

Ändringslogg: se CHANGELOG.md.
"""

import html
from regulator import (  # noqa: F401 - publika via app.*
                       QAC31_HW_MIN_C, QAC31_HW_MAX_C, prune_seen, interp_weather_temp, fresh_weather,
                       parse_esp32_status, ESP32_STATUS_MAX_AGE_S,
                       injector_stale, esp32_chip, clip_inject, _slope_c_h,
                       _t1_netfault, _parse_next_target, _next_deadline_ts,
                       _k_upp_for, learn_k_upp, evaluate_next_target,
                       auto_regulate, apply_regulation)
from regulator import compute_inject as _compute_inject
import json
import os
import sqlite3

# v0.26 (#9): rena funktioner ligger i regulator.py; app.py wrappar bara det
# som behöver CONFIG-defaults.
def compute_inject(ute, w=None, p=None):
    """Som regulator.compute_inject, men p defaultar till CONFIG["injector"]."""
    return _compute_inject(ute, w, p if p is not None else CONFIG["injector"])
import threading
import time
import urllib.parse
from datetime import datetime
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

DATA = Path(os.environ.get("MQTT_RVA_HEAT_DATA", "/data"))
DATA = Path(os.environ.get("MQTT_RVA_HEAT_DATA", "/data"))
CONFIG_PATH = DATA / "config.json"
DB_PATH = DATA / "samples.db"
HEARTBEAT_FILE = DATA / "heartbeat"
DATA.mkdir(parents=True, exist_ok=True)

WEB_PORT = int(os.environ.get("MQTT_RVA_HEAT_PORT", "8080"))
CYCLE_S = 60  # injektionsberäkning/publicering/logging

# ---- logg rakt till stdout: `docker logs mqtt-rva-heat` -----------------------------
_log_states: dict = {}    # nyckel -> senaste meddelandet (endast ändringar loggas)
_log_first: set = set()  # roller som redan loggats första gången
_retained_warned: set = set()  # topics dar vi varnat for retained skrap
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
    # v1.2: sekundärsidan = husets EGEN krets (RVA -> radiatorerna). Primärsidan
    # är fjärrvärmenätet (t1_c/t2_c från Kamstrup). Två givare matas in på
    # mqtt-rva-heat/sec/... - idag från HA/Zigbee, i morgon från ESP32:ns
    # DS18B20. BARA observation: ingen av rollerna är ett regleringsingång.
    "sec_fram_c":        "Sekundär framledning (RVA -> radiatorerna; husets egen krets, EJ primär T1)",
    "sec_retur_c":       "Sekundär returledning (radiatorerna -> RVA; EJ primär T2)",
}

DEFAULT_CONFIG = {
    "mqtt": {"host": "", "port": 1883, "user": "", "pass": "",
             "client_id": "mqtt-rva-heat",
             "topic_prefix": "mqtt-rva-heat",   # v0.28: alla egna topics ligger under detta prefix
             "explorer": "on",
             "explorer_window_s": 86400},  # v0.26 (#8): topics äldre än så gallras; 0 = behåll alla
    "location": {"lat": 60.4858, "lon": 15.4342, "tz": "Europe/Stockholm",
                 "place": "Borlänge (default)"},
    # v1.2: sekundärsidans två roller pekar redan från start på vårt EGET
    # kontrakt (mqtt-rva-heat/sec/...). Samma topic i dag (Zigbee/HA som
    # producent) och i morgon (ESP32:ns DS18B20) - bara producenten byts,
    # ingen ommappning i efterhand.
    "topics": {**{role: "" for role in ROLES},
               "sec_fram_c": "mqtt-rva-heat/sec/fram_c",
               "sec_retur_c": "mqtt-rva-heat/sec/retur_c"},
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
    # v1.2: sekundärsidans givare är observation. expire_after styr hur länge
    # HA visar ett värde innan entiteten blir "unavailable". Längre än inject-
    # kontraktets 3 x CYCLE_S = 180 s: en batterigivare (Zigbee) rapporterar
    # medvetet glest och kan vara tyst i många minuter utan att vara trasig.
    "plant": {"expire_after_s": 1800},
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
        # v0.26 granskningspunkt #7: k_upp lärs online per band (bara active)
        "k_upp_learn": "on",        # "off" = använd bara frötabellen
        "k_upp_learn_rate": 0.2,    # EMA-vikt för nya mätningar
        "k_upp_min_meas_c_h": 0.02, # minsta uppmätta stigning för att lära
        "settle_s": 7200,           # bias lär inte inom 2 h efter setpoint-byte
        # v1.1: boost vid börvärdesbyte (ingen effekttarifa) med prediktiv
        # broms: full korrigering tills err <= k_upp*boost_coast_s/3600 + dödband
        "boost_on_setpoint_change": "off",   # "on" = full fräs eco->comfort
        "boost_coast_s": 1800,               # antagen eftersläpningstid (lärs vid behov)
        "netfault_flow_lh": 20.0,    # T1-dipp = nätfel bara vid flöde över detta (stagnation annars)
        "power_backup_kw": 12.0,     # effekt-backup när tappmätaren är färsk och säger 0.0
        # v0.23 (eco-läge): schema i MRH, optimal start, felsäker fallback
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
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))   # ny installation
    # fyll saknade nycklar (framåtkompatibelt)
    def merge(dst, src):
        for k, v in src.items():
            if k not in dst:
                dst[k] = json.loads(json.dumps(v))
            elif isinstance(v, dict) and isinstance(dst[k], dict):
                merge(dst[k], v)
    merge(cfg, DEFAULT_CONFIG)
    # v1.2.1: gallra rollkopplingar som inte längre finns i ROLES.
    if prune_stale_roles(cfg):
        try:
            save_config(cfg)
        except OSError as exc:
            log(f"VARNING: kunde inte skriva tillbaka städad config: {exc}")
    return cfg


def prune_stale_roles(cfg) -> list:
    """Ta bort topics-nycklar som inte finns i ROLES; returnera de borttagna.

    v1.2.1: en roll som döpts om (fjv_energy_kwh -> fjv_energy_mwh) lämnade
    annars kvar sin koppling i config.json för alltid. Den var OSYNLIG i
    /setup (som renderas ur ROLES) men prenumererades på, loggades i stdout
    och räknades i "N rollkopplingar" - och eftersom save_config skriver hela
    diktet skrevs den tillbaka nästa gång regulatorn lärde något. En manuell
    städning var alltså verkningslös; gallringen måste ske här vid inläsning.
    """
    topics = cfg.get("topics")
    if not isinstance(topics, dict):
        return []
    stale = [k for k in topics if k not in ROLES]
    for k in stale:
        log(f"VARNING: okänd rollkoppling '{k}' = '{topics.pop(k)}' tas bort "
            "(rollen finns inte längre i ROLES)")
    return stale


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

# v0.28: MQTT-prefix konfigurerbart (mqtt.topic_prefix); alla egna topics
# byggs via T("...") så namnbytet bara är en config-ändring.
PREFIX = str(CONFIG["mqtt"].get("topic_prefix") or "mqtt-rva-heat")


def T(suffix: str) -> str:
    """Bygg ett eget MQTT-topic under det konfigurerade prefixet."""
    return f"{PREFIX}/{suffix}"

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
    "esp32": {},          # v0.26: senast mottagna mqtt-rva-heat/esp32/status (+lwt, ts)
    "injector_stale": False,  # v0.26: ESP32 svarar inte / offline -> frys inlärning
    "last_learn": 0,      # regulatorn: senaste lärtillfället (bands-minnet)
    "last_reg": None,     # senaste reglersvar (dashboarden)
    "last_prune": 0,      # senaste gallringen av samples.db
    "sec_mirror": {},     # v1.2: roll -> sample-ts vi senast speglade till sec/...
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
    Eget/styrtopic (mqtt-rva-heat/) loggas inte: det ar bokföring av egna
    utmatningar, inte ingangar."""
    if msg.topic.startswith(T("")):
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
        # v0.26 (#8): tidsfönster - gallra äldre än explorer_window_s
        # (amorterat: bara när tabellen växer, inte varje meddelande)
        if len(_seen) > 500:
            prune_seen(_seen, time.time(),
                       CONFIG["mqtt"].get("explorer_window_s", 86400))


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


def discovery_cfg(unique_id, name, state_topic, uom, device_class=None,
                  expire_after=None):
    cfg = {
        "name": name, "unique_id": unique_id, "object_id": unique_id,
        "state_topic": state_topic,
        "unit_of_measurement": uom, "state_class": "measurement",
        "device": {"identifiers": ["mqtt-rva-heat"], "name": "MQTT RVA Heat",
                   "model": "ESP32-S3 injector", "manufacturer": "(open source)"},
    }
    if device_class:
        cfg["device_class"] = device_class
    if expire_after:
        cfg["expire_after"] = int(expire_after)
    return json.dumps(cfg)


# v1.1: Inject/Influence publiceras bara när publish.inject = "on"
# (control_loop). Stängs publiceringen av ligger deras retained-meddelanden
# kvar och HA visar ett fruset värde som ser levande ut - det var sista
# siffran före avstängningen. expire_after gör entiteten "unavailable" i
# stället, med SAMMA 3 x CYCLE_S som ESP32:ns valid_s i inject_payload och
# dess vakthund i firmware. Ett kontrakt, tre konsumenter.
# v1.2: sekundärsidans värden är observation med en producent som kan tystna
# (batterigivare i dag, ESP32:ns DS18B20 i morgon). De får samma behandling:
# expire_after => HA visar "unavailable" i stället för ett fruset värde som
# ser levande ut. Tiden är plant.expire_after_s (default 30 min), inte 180 s,
# eftersom givaren rapporterar glest med flit.
_SEC_EXPIRE_UIDS = ("mqtt_rva_heat_sec_fram_c", "mqtt_rva_heat_sec_retur_c",
                    "mqtt_rva_heat_sec_delta_k")
_EXPIRE_UIDS = ("mqtt_rva_heat_inject_temp_c", "mqtt_rva_heat_influence_c")


def publish_discovery(client):
    if CONFIG["publish"].get("discovery") != "on":
        return
    ph = max(1, int(CONFIG["injector"].get("pre_hours", 6)))
    pre = "homeassistant/sensor"
    items = [
        ("mqtt_rva_heat_inject_temp_c", "Injected Outdoor",
         T("inject/temp_c"), "°C", "temperature"),
        ("mqtt_rva_heat_influence_c", "Influence",
         T("influence/c"), "°C", "temperature"),
        ("mqtt_rva_heat_koldfaktor_c", "Köldfaktor",
         T("koldfaktor/c"), "°C", "temperature"),
        ("mqtt_rva_heat_solar_wm2", "Solinstrålning",
         T("solar/wm2"), "W/m²", "irradiance"),
        ("mqtt_rva_heat_forecast_solar_wm2",
         f"Solinstrålningprognos ({ph} h)",
         T("forecast/solar_wm2"), "W/m²", "irradiance"),
        ("mqtt_rva_heat_forecast_temp_c",
         f"Prognostemp ({ph} h)",
         T("forecast/temp_c"), "°C", "temperature"),
        ("mqtt_rva_heat_forecast_drop_c",
         f"Prognosändring ({ph} h)",
         T("forecast/drop_c"), "°C", None),
        ("mqtt_rva_heat_forecast_koldfaktor_c",
         f"Köldfaktorprognos ({ph} h)",
         T("forecast/koldfaktor_c"), "°C", "temperature"),
        ("mqtt_rva_heat_mode", "Mode",
         T("mode"), None, None),
        ("mqtt_rva_heat_ute_temp_c", "Utetemperatur",
         T("ute/temp_c"), "°C", "temperature"),
        ("mqtt_rva_heat_room_temp_c", "Rumstemperatur",
         T("room/temp_c"), "°C", "temperature"),
        ("mqtt_rva_heat_room_ar_c", "Rumstemp filtrerad",
         T("room/ar_c"), "°C", "temperature"),
        ("mqtt_rva_heat_room_bor_c", "Börvärde",
         T("room/bor_c"), "°C", "temperature"),
        ("mqtt_rva_heat_next_target_c", "Nästa mål",
         T("next_target/json"), "°C", None),
        # v1.2: sekundärsidan (husets egen krets). Fram/retur matas in av
        # givaren (HA/Zigbee i dag, ESP32:ns DS18B20 i morgon); ΔT härleds.
        ("mqtt_rva_heat_sec_fram_c", "Sekundär framledning",
         T("sec/fram_c"), "°C", "temperature"),
        ("mqtt_rva_heat_sec_retur_c", "Sekundär returledning",
         T("sec/retur_c"), "°C", "temperature"),
        # ΔT är en differens, inte en temperatur: enhet K och ingen
        # device_class, så HA inte enhetsomvandlar skillnaden.
        ("mqtt_rva_heat_sec_delta_k", "Sekundärt ΔT (fram − retur)",
         T("sec/delta_k"), "K", None),
    ]
    for uid, name, topic, uom, dc in items:
        cfg = json.loads(discovery_cfg(uid, name, topic, uom, dc))
        if uid == "mqtt_rva_heat_next_target_c":
            # v0.23: payloaden är JSON => plocka målet + allt som attribut
            cfg["value_template"] = "{{ value_json.target_c }}"
            cfg["json_attributes_topic"] = topic
        if uid in _EXPIRE_UIDS:
            cfg["expire_after"] = 3 * CYCLE_S   # = ESP32:ns valid_s
        if uid in _SEC_EXPIRE_UIDS:
            cfg["expire_after"] = sec_expire_s()
        if uom is None:  # mode: bara en etikett, ingen enhet
            cfg.pop("unit_of_measurement")
            cfg.pop("state_class", None)
            cfg.pop("device_class", None)
        client.publish(f"{pre}/{uid}/config", json.dumps(cfg),
                       retain=True, qos=1)
    # Number-entitet: HA-slider som sätter offset (Påverkan) via MQTT
    num = {
        "name": "Påverkan", "unique_id": "mqtt_rva_heat_offset", "object_id": "mqtt_rva_heat_offset",
        "state_topic": T("offset/c"),
        "command_topic": T("cmd/offset"),
        "min": -10.0, "max": 10.0, "step": 0.1, "mode": "slider",
        "unit_of_measurement": "°C",
        "device": {"identifiers": ["mqtt-rva-heat"], "name": "MQTT RVA Heat",
                   "model": "ESP32-S3 injector", "manufacturer": "(open source)"},
    }
    client.publish("homeassistant/number/mqtt_rva_heat_offset/config",
                   json.dumps(num), retain=True, qos=1)
    # Number-entitet: Bör-värdet (mål-rumstemperatur), styrbar från HA
    num2 = dict(num)
    num2.update({"name": "Börvärde",
                 "unique_id": "mqtt_rva_heat_borvarde", "object_id": "mqtt_rva_heat_borvarde",
                 "device_class": "temperature",
                 "min": 10.0, "max": 30.0, "step": 0.5,
                 "state_topic": T("setpoint/c"),
                 "command_topic": T("cmd/setpoint")})
    client.publish("homeassistant/number/mqtt_rva_heat_borvarde/config",
                   json.dumps(num2), retain=True, qos=1)


def handle_cmd(client, msg) -> None:
    """MQTT-kommandon (t.ex. från HA): cmd/offset <- tal, cmd/mode <- shadow|active."""
    payload = msg.payload.decode("utf-8", "replace").strip()
    sub = msg.topic[len(T("cmd/")):]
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
    client.publish(T("offset/c"), CONFIG["injector"]["offset_c"],
                   retain=True, qos=1)
    client.publish(T("mode"), CONFIG["injector"]["mode"],
                   retain=True, qos=1)
    client.publish(T("setpoint/c"), CONFIG["auto"]["setpoint_c"],
                   retain=True, qos=1)


def on_connect(client, userdata, flags, reason_code, properties):
    if not getattr(reason_code, "is_failure", True):
        client.publish(T("heartbeat"), "online", retain=True, qos=1)
        with _lock:
            _state["mqtt_connected"] = True
            _state["mqtt_error"] = ""
        client.subscribe(T("cmd/#"), qos=1)
        # v0.27.3: ESP32-injektorns status/LWT alltid, oberoende av utforskaren
        # (utforskaren prenumererar bara på # när den är på; utan den skulle
        # esp32/status aldrig nå hjärnan och chipen blev "ESP32: -")
        client.subscribe(T("esp32/status"), qos=1)
        client.subscribe(T("esp32/lwt"), qos=1)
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
    if msg.topic.startswith(T("cmd/")):
        handle_cmd(client, msg)  # kommandon från HA (setpoint, mode)
        return
    # v0.26: ESP32-injektorns status/LWT konsumeras direkt (inte som roll):
    # granskningspunkt #5 - hjärnan ska veta vad injectorn gör.
    if msg.topic == T("esp32/status"):
        data = parse_esp32_status(msg.payload)
        if data is not None:
            with _lock:
                data["ts"] = time.time()
                prev = _state["esp32"]
                if "lwt" in prev:
                    data["lwt"] = prev["lwt"]
                _state["esp32"] = data
        return
    if msg.topic == T("esp32/lwt"):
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
    # v1.2.6: ett retained-meddelande som levereras vid prenumerationen ar ett
    # MINNE, inte en matning. Utan den har vakten blev ett kvarglomt
    # retain-varde en levande givare: det levereras om vid varje ateranslutning,
    # stemplas med ankomsttiden och ser farskt ut i plant.expire_after_s
    # sekunder (30 min) - och dyker upp igen vid nasta omstart. Precis den
    # fallan expire_after finns for att tappa, fast pa vara egna indata.
    #
    # MQTT 3.1.1 [MQTT-3.3.1-8/-9]: retain-flaggan pa en LEVERANS ar 1 bara
    # nar meddelandet skickas ut pa nytt for en ny prenumeration. En vanlig
    # publicering till en befintlig prenumerant kommer alltid med retain=0.
    # Alltsa: retain=1 har betyder "gammalt minne", aldrig "ny matning".
    if getattr(msg, "retain", 0):
        with _lock:
            first_warn = msg.topic not in _retained_warned
            if first_warn:
                _retained_warned.add(msg.topic)
        if first_warn:
            log(f"VARNING: retained meddelande pa {msg.topic} ignoreras - "
                "det ar ett minne, inte en matning. Rensa med: mosquitto_pub "
                f"-t '{msg.topic}' -r -n")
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
    client.will_set(T("heartbeat"), "offline", qos=1, retain=True)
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

    client.publish(T("koldfaktor/c"), kold, retain=True, qos=1)
    client.publish(T("forecast/koldfaktor_c"), kold_h,
                   retain=True, qos=1)
    client.publish(T("solar/wm2"), round(rad, 1), retain=True, qos=1)
    client.publish(T("forecast/solar_wm2"), round(rad_h, 1),
                   retain=True, qos=1)
    client.publish(T("forecast/temp_c"), t_h, retain=True, qos=1)
    client.publish(T("forecast/drop_c"), drop, retain=True, qos=1)
    client.publish(T("weather/now"),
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

def get_sample(role, max_age_s=3600):
    with _lock:
        s = _state["samples"].get(role)
    if s and time.time() - s["ts"] < max_age_s:
        return s["value"]
    return None


# --------------------------------------------------------------------------
# v1.2: sekundärsidan (husets egen krets, RVA -> radiatorerna)
# --------------------------------------------------------------------------
# Primärsidan är fjärrvärmenätet (t1_c/t2_c från Kamstrup-mätaren). Sekundär-
# sidan är det vatten RVA skickar ut i radiatorerna - det är DEN temperaturen
# som avslöjar om radiatorerna orkar avge effekten (returen stiger => systemet
# går i mättnad). Två givare behövs: fram och retur.
#
# Givarna finns ännu inte på ESP32:n. Fram till dess matas de in på valfri
# topic (Zigbee2MQTT/HA) och speglas hit till vårt EGET kontrakt:
#     mqtt-rva-heat/sec/fram_c    sekundär framledning, °C
#     mqtt-rva-heat/sec/retur_c   sekundär returledning, °C
#     mqtt-rva-heat/sec/delta_k   fram - retur, K (HÄRLEDS här, aldrig matad)
# Samma topics i dag och i morgon: när ESP32:n får sina DS18B20 pekar rollerna
# om till den i stället, och HA-entiteterna/loggen är oförändrade.
#
# Viktigt: de här rollerna är OBSERVATION. De går inte in i compute_inject/
# auto_regulate - regulatorn är orörd.
_SEC_ROLES = {"sec_fram_c": "sec/fram_c", "sec_retur_c": "sec/retur_c"}


def sec_expire_s() -> int:
    """Hur länge ett sekundärvärde får vara tyst innan det räknas som dött.

    Längre än inject-kontraktets 3 x CYCLE_S = 180 s: en batterigivare
    (Zigbee) rapporterar medvetet glest och kan vara tyst i många minuter utan
    att vara trasig - 180 s skulle fladdra mellan värde och "unavailable".
    """
    try:
        return max(60, int(CONFIG["plant"].get("expire_after_s") or 1800))
    except (KeyError, TypeError, ValueError):
        return 1800


def sample_max_age(role: str) -> int:
    """Max ålder på ett rollvärde innan det inte längre får loggas."""
    return sec_expire_s() if role in _SEC_ROLES else 3600


def role_topic(role: str) -> str:
    """Topic-delen av en rollkoppling ('topic|jsonnyckel' -> 'topic')."""
    return (CONFIG["topics"].get(role) or "").partition("|")[0].strip()


def publish_secondary(client) -> dict:
    """Sekundärsidan ut på MQTT. Returnerar värden för SQLite-loggen.

    - Källan speglas till vårt eget kontrakt sec/... men BARA när ett NYTT
      värde anlänt. En tyst upprepning varje cykel skulle göra ett dött värde
      evigt "färskt" - exakt den fällan expire_after är till för att täppa.
    - Pekar rollen redan på kontraktet (ESP32:ns DS18B20 kommer att göra det)
      speglas ingenting: då är producenten redan rätt och en spegel skulle
      skriva till en topic vi själva prenumererar på.
    - ΔT publiceras bara när BÅDA givarna är färska.
    """
    now = time.time()
    exp = sec_expire_s()
    vals = {}
    out = {}
    for role, suffix in _SEC_ROLES.items():
        with _lock:
            rec = dict(_state["samples"].get(role) or {})
        if not rec or now - rec["ts"] >= exp:
            out[role] = None          # död givare: logga inget, HA får timeout
            continue
        vals[role] = float(rec["value"])
        out[role] = vals[role]
        if role_topic(role) == T(suffix):
            continue                  # redan på kontraktet, inget att spegla
        with _lock:
            if _state["sec_mirror"].get(role) == rec["ts"]:
                continue              # samma värde: spegla inte om
            _state["sec_mirror"][role] = rec["ts"]
        client.publish(T(suffix), round(vals[role], 2), retain=True, qos=1)
    fram, retur = vals.get("sec_fram_c"), vals.get("sec_retur_c")
    if fram is not None and retur is not None:
        delta = round(fram - retur, 2)
        client.publish(T("sec/delta_k"), delta, retain=True, qos=1)
        out["sec_delta_k"] = delta
    return out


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


def weather_max_age_s():
    """Konfigurerad åldersgräns för väderdata; default 2 x pollintervallet."""
    wcfg = CONFIG["weather"]
    v = wcfg.get("max_age_s")
    return float(v) if v else 2.0 * float(wcfg.get("poll_interval_s", 1800))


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
    """REN FUNKTION (v0.24): ESP32-kontraktet på mqtt-rva-heat/inject/json.
    temp_c = None betyder "styr inte" (ingen ute-temp, eller publicering
    av): ESP32:n släpper reläet direkt. valid_s = hur länge värdet gäller;
    ESP32:n ska behandla ts + valid_s < nu som utgånget (vakthund)."""
    ok = publish_on and inject_c is not None
    return {"temp_c": inject_c if ok else None,
            "influence_c": influence_c if ok else None,
            "mode": mode, "ts": int(now), "seq": int(seq),
            "valid_s": 3 * CYCLE_S,
            "hw_min_c": QAC31_HW_MIN_C,   # v1.0: hårdkodat QAC31-område
            "hw_max_c": QAC31_HW_MAX_C}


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
                # MRH kör i och (b) hur länge sedan börvärdet ändrades.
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
                                   "inte när MRH inte styr (felet kan inte "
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
                client.publish(T("ute/temp_c"), round(ute_now, 2),
                               retain=True, qos=1)
            if indoor is not None:
                client.publish(T("room/temp_c"), indoor[1],
                               retain=True, qos=1)
            # v0.23: schemat ut på MQTT (discovery-sensor "Nästa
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
                client.publish(T("next_target/json"),
                               json.dumps(ntp), retain=True, qos=1)
            else:
                client.publish(T("next_target/json"), "",
                               retain=True, qos=1)

            batch = {}   # v0.24: cykelns mätvärden, EN commit i slutet
            # v1.2: sekundärsidan (husets egen krets) - observation, aldrig ett
            # regleringsingång. Speglar källan till sec/... och härleder ΔT.
            batch.update(publish_secondary(client))
            if inject_c is not None and reg is not None:
                inject_c, influence_c = apply_regulation(
                    inject_c, reg, ute_now, p)
                client.publish(T("room/ar_c"), reg["ar_c"],
                               retain=True, qos=1)
                client.publish(T("room/bor_c"), reg["bor_c"],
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
                    client.publish(T("inject/temp_c"), inject_c,
                                   retain=True, qos=1)
                    client.publish(T("influence/c"), influence_c,
                                   retain=True, qos=1)
                client.publish(T("mode"), CONFIG["injector"]["mode"],
                               retain=True, qos=1)
                client.publish(T("offset/c"),
                               CONFIG["injector"]["offset_c"],
                               retain=True, qos=1)
                batch["inject_c"] = inject_c
                batch["influence_c"] = influence_c
            # v0.24: ESP32-kontraktet varje cykel, även utan värde (temp_c
            # null => ESP32 släpper reläet), med tidsstämpel och löpnummer.
            seq += 1
            client.publish(T("inject/json"), json.dumps(inject_payload(
                inject_c, influence_c, CONFIG["injector"]["mode"],
                time.time(), seq, publish_on)), retain=True, qos=1)
            client.publish(T("heartbeat"), "online", retain=True, qos=1)
            for role in ROLES:
                val = get_sample(role, sample_max_age(role))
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
            return HTMLResponse("403: begäran kom inte från MQTT RVA Heats egna "
                                "sidor", status_code=403)
    return await call_next(request)


if hasattr(app, "middleware"):          # teststubben saknar middleware
    app.middleware("http")(csrf_guard)

# v0.20: mobil-först, mörkt tema med guldaccent.
CSS = """
:root{
 --bg:#0f1013;
 --card:rgba(28,31,38,.58);
 --card-soft:rgba(255,255,255,.07);
 --line:rgba(255,255,255,.15);
 --mut:rgba(232,236,246,.64);
 --accent:#7ab8f5;
 --ink:#f3f5fa;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{
 font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI Variable Text","Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
 background:var(--bg);color:var(--ink);margin:0;color-scheme:dark;
 -webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale;
 letter-spacing:-.006em;
 padding-bottom:calc(78px + env(safe-area-inset-bottom))}
/* v1.2.2: vinterbild som SIDOBAKGRUND (inte sidhuvud). Eget fixed-lager i
   stallet for background-attachment:fixed - iOS behandlar "fixed" som
   "scroll", och da skulle bilden stranas ut over hela den scrollbara
   hojden. Skiktet ligger pa z-index:-1, alltsa bakom allt innehall men
   framfor kroppens egen farg (som annars propagerar till canvas). */
body::before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
background-image:
 linear-gradient(180deg,rgba(15,16,19,.58) 0%,rgba(15,16,19,.78) 45%,
  rgba(15,16,19,.96) 100%),
 url("/static/bg-winter.jpg");
background-position:center top,center top;background-size:cover,cover;
background-repeat:no-repeat,no-repeat}
/* v1.2.5: sidhuvudet ar en egen glasbar. Tidigare lag titeln direkt pa
   bilden utan bakgrund och sag ocentrerad ut. Nu: centrerad, klibbar fast,
   samma genomskinlighet som korten. */
header{position:sticky;top:0;z-index:15;display:flex;justify-content:center;
align-items:center;gap:10px;
padding:calc(12px + env(safe-area-inset-top)) 16px 11px;
background:rgba(15,16,19,.55);border-bottom:1px solid rgba(255,255,255,.08);
-webkit-backdrop-filter:blur(18px) saturate(140%);
backdrop-filter:blur(18px) saturate(140%)}
header h1{font-size:.88em;margin:0;letter-spacing:.2em;text-transform:uppercase;
font-weight:700;color:var(--ink);display:flex;align-items:center;
justify-content:center;gap:9px}
main{max-width:1000px;margin:0 auto;padding:8px 14px 34px}
h2{font-size:.74em;letter-spacing:.16em;text-transform:uppercase;color:var(--mut);
font-weight:600;margin:28px 4px 10px}
/* v1.2.4: falten ar glas - genomskinliga med backdrop-blur, sa vinterbilden
   lyser igenom men texten behaller kontrast. blurren ar det som gor det
   lasbart: den suddar motivet bakom texten i stallet for att morka det. */
.card{background:var(--card);border:1px solid rgba(255,255,255,.10);
border-radius:16px;padding:15px 17px;margin:8px 0;
box-shadow:0 10px 26px rgba(0,0,0,.26);
-webkit-backdrop-filter:blur(18px) saturate(140%);
backdrop-filter:blur(18px) saturate(140%);
display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.card.col{display:block}
.card.col label{margin:0 0 4px}
.card.col .muted{display:block;margin:0 0 8px;font-size:.85em}
.card.col input,.card.col select{margin:0}
.big{font-size:2em;font-weight:700;font-variant-numeric:tabular-nums;
letter-spacing:-.02em;color:var(--ink)}
.lbl{color:var(--mut);font-size:.95em}
.muted{color:var(--mut)}
.warn{background:rgba(150,48,44,.42);border-color:rgba(255,124,112,.30)}
.ok{background:rgba(40,112,64,.42);border-color:rgba(122,222,154,.24)}
code{background:rgba(255,255,255,.09);color:#e9edf6;padding:2px 6px;border-radius:6px;
font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;font-size:.92em}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
/* v1.2.7: hero anvander VAR egen vinterbild - narmare beskuren, latt
   oskarp och nedtonad - i stallet for en separat vektorillustration.
   Inne/ute star centrerade i tva lika stora halvor med en tunn delare, sa
   panelen blir symmetrisk i stallet for att hanga i vansterkanten. */
.hero{position:relative;border-radius:20px;overflow:hidden;margin:6px 0 12px;
min-height:176px;display:flex;align-items:center;justify-content:center;
border:1px solid rgba(255,255,255,.10);background:rgba(20,22,27,.45);
-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px)}
.hero img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;
transform:scale(1.22);filter:blur(1.6px) saturate(1.05) brightness(.72)}
.hero .ov{position:absolute;inset:0;
background:radial-gradient(120% 90% at 50% 0%,rgba(15,16,19,.10) 0%,
 rgba(15,16,19,.45) 58%,rgba(15,16,19,.86) 100%)}
.hero .vals{position:relative;z-index:1;display:flex;align-items:stretch;
justify-content:center;width:100%;padding:22px 12px}
.hero .v{flex:1 1 0;min-width:0;display:flex;flex-direction:column;
align-items:center;justify-content:center;gap:3px;text-align:center}
.hero .v + .v{border-left:1px solid rgba(255,255,255,.16)}
.hero .v .t{font-size:.68em;letter-spacing:.16em;text-transform:uppercase;
color:var(--mut);font-weight:600}
.hero .v .n{font-size:2.5em;font-weight:700;line-height:1.05;
font-variant-numeric:tabular-nums;letter-spacing:-.025em;color:var(--ink)}
.hero .v .n small{font-size:.33em;font-weight:500;color:var(--mut);letter-spacing:0}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:2px 0 4px}
.chip{background:var(--card-soft);border:1px solid rgba(255,255,255,.10);
border-radius:999px;padding:7px 14px;font-size:.83em;color:#e9edf6;
-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
.chip.ok{background:rgba(40,112,64,.46);border-color:rgba(122,222,154,.24)}
.chip.warn{background:rgba(150,48,44,.46);border-color:rgba(255,124,112,.28)}
.dot{width:10px;height:10px;border-radius:50%;display:inline-block;background:var(--mut)}
.dot.ok{background:#57c973}.dot.warn{background:#e05b4d}
.setbtns{display:flex;gap:8px;width:100%}
.setbtns form{flex:1}
.setbtns button{width:100%;margin-top:0;font-size:1.25em;padding:15px 0;border-radius:14px}
.setbtns button.cur{background:var(--accent);color:#17181c}
form{display:inline}
label{display:block;margin:14px 0 6px;font-size:.86em;color:var(--mut);
letter-spacing:.02em;font-weight:500}
input,select{background:rgba(255,255,255,.07);color:var(--ink);
border:1px solid rgba(255,255,255,.16);border-radius:12px;padding:12px 14px;
width:100%;max-width:100%;font-size:16px;font-family:inherit;
transition:border-color .16s ease,box-shadow .16s ease,background .16s ease}
input:focus,select:focus{outline:none;border-color:var(--accent);
background:rgba(255,255,255,.11);box-shadow:0 0 0 3px rgba(122,184,245,.25)}
/* v1.2.5: knapparna ar glas som resten. Accentfarg ar en ACCENT, inte en
   bakgrundsfarg - den anvands bara dar den betyder nagot: valt lage
   (.cur) och .primary. Innan var varje knapp gul, aven de ovalda. */
button{background:rgba(255,255,255,.10);color:var(--ink);
border:1px solid rgba(255,255,255,.16);border-radius:12px;
padding:12px 20px;font-family:inherit;font-size:1em;font-weight:600;
letter-spacing:-.01em;margin-top:10px;cursor:pointer;
transition:background .16s ease,border-color .16s ease,transform .06s ease}
button:hover{background:rgba(255,255,255,.17)}
button:active{transform:translateY(1px)}
button.ghost{background:transparent;border:1px solid var(--line)}
button.primary,.setbtns button.cur{background:var(--accent);color:#17181c;
border-color:transparent;font-weight:650}
table{border-collapse:collapse;width:100%;display:block;overflow-x:auto}
td,th{padding:9px 10px;border-bottom:1px solid rgba(255,255,255,.08);
text-align:left;vertical-align:top;white-space:nowrap}
th{color:var(--mut);font-weight:600;font-size:.76em;text-transform:uppercase;
letter-spacing:.1em}
/* v1.2.4: rollkopplingarna ar ett FORMULAR, inte en tabell. Med
   white-space:nowrap tvingades topic-faltet utanfor skarmkanten och man
   maste dra sidledes for att na det. Stapla i stallet: roll, hjalptext,
   falt - full bredd, ingen horisontell scroll. */
table.roles{display:block;overflow:visible}
table.roles tr{display:block;padding:13px 0;border-bottom:1px solid rgba(255,255,255,.08)}
table.roles tr:first-child{display:none}
table.roles td{display:block;border:0;padding:0 0 7px;white-space:normal}
table.roles td:last-child{padding-bottom:0}
table.roles input{width:100%}
table.wrap td,table.wrap th{white-space:normal;overflow-wrap:anywhere}
/* v1.2.4: topic-listan har fyra kolumner varav en ar ett formulär
   (select + knapp). Pa en telefon blev den bredare an skarmen och man maste
   dra sidledes for att komma at "Anvand". Stapla raderna: topic, varde,
   tid, sedan formularad raden - ingen horisontell scroll. Fran 820 px ar
   det ater en riktig tabell. */
table.topics{display:block;overflow:visible}
table.topics tr{display:block;padding:12px 0;border-bottom:1px solid rgba(255,255,255,.08)}
table.topics tr:first-child{display:none}
table.topics td{display:block;border:0;padding:2px 0;white-space:normal;overflow-wrap:anywhere}
table.topics td:first-child{font-family:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
font-size:.86em;line-height:1.35;color:var(--ink)}
table.topics td:nth-child(2),table.topics td:nth-child(3){font-size:.84em}
table.topics td:last-child{padding-top:9px}
table.topics td:last-child form{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
table.topics td:last-child select{flex:1 1 52%;width:auto;min-width:0}
table.topics td:last-child button{margin-top:0;flex:0 0 auto;font-size:.92em;padding:10px 16px}
@media(min-width:820px){
 table.topics{display:table;overflow:visible}
 table.topics tr{display:table-row;padding:0}
 table.topics tr:first-child{display:table-row}
 table.topics td,table.topics th{display:table-cell;padding:9px 10px;
  border-bottom:1px solid rgba(255,255,255,.08);white-space:nowrap}
 table.topics td:last-child form{display:inline;flex-wrap:nowrap}
 table.topics td:last-child select{width:100%}
}
nav.bottom{position:fixed;left:0;right:0;bottom:0;z-index:20;
background:rgba(15,16,19,.72);border-top:1px solid rgba(255,255,255,.09);
-webkit-backdrop-filter:blur(20px) saturate(140%);
backdrop-filter:blur(20px) saturate(140%);
display:flex;justify-content:space-around;
padding:6px 0 calc(7px + env(safe-area-inset-bottom))}
nav.bottom a{display:flex;flex-direction:column;align-items:center;gap:3px;
color:var(--mut);font-size:.68em;letter-spacing:.03em;padding:6px 12px;border-radius:12px}
nav.bottom a.act{color:var(--accent)}
nav.bottom svg{width:23px;height:23px}
/* klickbar graf: hela kortet ar en lank (t.ex. till framsidan med mer
   historik) men texten ska inte fargas som en vanlig lank */
a.graph{display:block;color:inherit;text-decoration:none}
a.graph:hover{text-decoration:none}
a.graph .card{cursor:pointer;transition:border-color .16s ease}
a.graph:hover .card{border-color:rgba(122,184,245,.5)}
@media(max-width:600px){
 /* passage i sidled ar alltid ett fel pa en telefon */
 td,th{white-space:normal;overflow-wrap:anywhere}
}
@media(min-width:820px){
 body{padding-bottom:0}
 nav.bottom{position:static;border-top:0;background:transparent;
  justify-content:flex-start;gap:4px;max-width:1000px;margin:0 auto;padding:6px 16px;
  -webkit-backdrop-filter:none;backdrop-filter:none}
 nav.bottom a{flex-direction:row;gap:8px;font-size:.85em}
 main,header{padding-left:16px;padding-right:16px}
}
"""
BASE_T = """<!doctype html><html lang="sv"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0f1013">
<link rel="manifest" href="/static/manifest.webmanifest">
<link rel="icon" href="/static/icon-192.png" type="image/png">
<link rel="apple-touch-icon" href="/static/icon-192.png">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="MQTT RVA Heat">
<title>MQTT RVA Heat</title><style>{{ css }}</style></head><body>
<header><h1>MQTT RVA Heat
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
 <img src="/static/bg-winter.jpg" alt="Vinterlandskap">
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
<table class="roles"><tr><th>Roll</th><th>Topic-filter</th></tr>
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
<table class="wrap"><tr><th>Senast sedd topic</th><th>Värde</th></tr>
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
<span class="muted">konstant påverkan (rek −10…+10 °C); positiv = energibesparing</span>
<input name="offset_c" id="offset_c" value="{{i['offset_c']}}"></div>

<div class="card col"><label for="pre_gain">pre_gain</label>
<span class="muted">grader Inject per grads prognosändring (rek 0–2); positiv = värmer ikapp köldknäcken</span>
<input name="pre_gain" id="pre_gain" value="{{i['pre_gain']}}"></div>

<div class="card col"><label for="pre_hours">pre_hours</label>
<span class="muted">prognoshorisont i timmar (1-48); husets tidskonstant är ~48 h - testa 12-24</span>
<input name="pre_hours" id="pre_hours" value="{{i['pre_hours']}}"></div>

<div class="card col"><label for="koldfaktor_gain">koldfaktor_gain</label>
<span class="muted">andel av vindavkylningen som fejkad extrakyla (rek 0–1, börja 0.2–0.5); huset förlorar bara ~1,6 kWh/dag extra per m/s vind</span>
<input name="koldfaktor_gain" id="koldfaktor_gain" value="{{i['koldfaktor_gain']}}"></div>

<div class="card col"><label for="solar_gain">solar_gain</label>
<span class="muted">grader fejkad extra värme per 100 W/m² (rek 0–1, börja smått)</span>
<input name="solar_gain" id="solar_gain" value="{{i['solar_gain']}}"></div>

<div class="card col"><label for="hw_min_c">hw_min_c (hårdvara)</label>
<span class="muted">hårdkodat −35 °C (QAC31/RVA; kläms dit automatiskt)</span>
<input name="hw_min_c" id="hw_min_c" value="{{i['hw_min_c']}}"></div>

<div class="card col"><label for="hw_max_c">hw_max_c (hårdvara)</label>
<span class="muted">hårdkodat +20 °C (RVA sommarläge vid ~18 °C inne; kläms dit automatiskt)</span>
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
    # CSS MASTE vara Markup: <style> ar ett raw-text-element, sa HTML-entiteter
    # avkodas INTE inuti det. Med autoescape=True blev css=CSS till
    #   url(&#34;/static/bg-winter.jpg&#34;)   och   content:&#34;&#34;
    # alltsa ogiltig CSS - webblasaren kastade hela background-image-regeln och
    # genererade aldrig pseudo-elementet. Samma sak gjorde "Segoe UI" till
    # &#34;Segoe UI&#34; i font-family (tyst, foll tillbaka pa system-ui). CSS:en ar
    # en modulkonstant utan anvandarinput, sa Markup ar sakert har.
    return HTMLResponse(env.from_string(BASE_T).render(
        css=Markup(CSS), body=Markup(body), dash=dash, active=active,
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


def spark_svg(seconds=86400, link=None):
    """Historikgrafer: Påverkan (Influence) + utetemperatur. På styrning-
    sidan (24 h) är hela kortet en länk till framsidan där grafen visar
    samma serier över 7 dygn."""
    span = "24 h" if seconds <= 86400 else f"{seconds // 86400} dygn"

    def path_for(key, color):
        pts = read_series(key, seconds)
        if len(pts) < 2:
            return None, None
        vals = [p[1] for p in pts]
        lo, hi = min(vals), max(vals)
        pad = (hi - lo) or 1.0
        t0 = pts[0][0]
        coords = " ".join(
            f"{(p[0] - t0) / seconds * 600:.0f},"
            f"{40 - (p[1] - lo) / pad * 36:.0f}" for p in pts)
        # tidsaxel: klockslag vid 24 h, datum vid längre historik
        if seconds <= 86400:
            steps = list(range(0, seconds, 6 * 3600))
        else:
            steps = list(range(0, seconds, 86400))
        if steps[-1] != seconds:
            steps.append(seconds)
        labels = ""
        for i, off in enumerate(steps):
            ts = t0 + off
            txt = (time.strftime("%H:%M", time.localtime(ts)) if seconds <= 86400
                   else time.strftime("%d/%m", time.localtime(ts)))
            anchor = ("start" if i == 0 else
                      "end" if i == len(steps) - 1 else "middle")
            labels += (f'<text x="{off / seconds * 600:.0f}" y="55" '
                       f'font-size="11" fill="rgba(232,236,246,.55)" '
                       f'text-anchor="{anchor}">{txt}</text>')
        svg = (f'<svg viewBox="0 0 600 58" '
               f'style="width:100%;height:auto;display:block;margin-top:6px">'
               f'<polyline fill="none" stroke="{color}" stroke-width="2" '
               f'points="{coords}"/>{labels}</svg>')
        return f"{lo:.1f}..{hi:.1f} °C ({span})", svg

    def card(label, rng, svg):
        inner = (f'<div class="card"><span>{label}&nbsp;'
                 f'<span class="muted">{rng}</span></span>{svg}</div>')
        if link:
            return f'<a class="graph" href="{link}">{inner}</a>'
        return inner

    rng_p, svg_p = path_for("influence_c", "#7ab8f5")
    rng_u, svg_u = path_for("ute_temp_c", "#6fd3e7")
    html = ""
    if svg_p:
        html += card("Påverkan", rng_p, svg_p)
    if svg_u:
        html += card("Ute", rng_u, svg_u)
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
        spark=Markup(spark_svg(7 * 86400)), w_forecast_svg=Markup(forecast_svg),
        ar=ar, bor=a["setpoint_c"],
        auto_on=auto_on, learn_table=Markup(bands_table),
        reg_status=Markup(reg_status))


# --------------------------------------------------------------- v0.20 webb
# Statiska filer (PWA-manifest, service worker, ikoner, hero- och
# bakgrundsbild). Namnet
# vitlistas: inga sökvägar, inga punkter, kända filändelser -> inget
# path-traversal och inget slumpinnehåll från disken.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_TYPES = {".svg": "image/svg+xml", ".png": "image/png",
                 ".jpg": "image/jpeg",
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
Visa även HA-discovery, egna mqtt-rva-heat och systemtopics</label>
<button>Filtrera</button></form>
<p class="muted">{{ n }} rader visas på sidan (av {{ total }} filtrerade;
{{ seen_total }} topics sedda totalt; sortering: senast sedd först).
Retained-meddelanden syns direkt efter anslutning.
JSON-topics (t.ex. wmbus-mätare) listas per nyckel: raden
<code>fjv/kamstrup/values ◆ temp1</code> kopplar rollen till
<code>fjv/kamstrup/values|temp1</code>.</p>
<table class="topics"><tr><th>Topic</th><th>Senaste värde</th><th>Senast</th>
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
            and not t.startswith(T(""))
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
                  spark=Markup(spark_svg(86400, link="/")),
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
    new_mode = "active" if f.get("mode") == "active" else "shadow"
    if i.get("mode") != new_mode:
        log_change("mode", f"/tuning: mode {i.get('mode')} -> {new_mode}")
    i["mode"] = new_mode
    # v1.0: gains kläms till rekommenderade/säkra intervall (se /tuning-hjälp)
    for k, lo, hi in (("offset_c", -10.0, 10.0),        # konstant påverkan, °C
                      ("pre_gain", 0.0, 2.0),           # °C inject per °C prognosändring
                      ("koldfaktor_gain", 0.0, 1.0),    # andel vindkyla som fejkad kyla
                      ("solar_gain", 0.0, 1.0)):        # °C fejkad värme per 100 W/m²
        try:
            newv = max(lo, min(hi, float(f.get(k) or 0)))
        except ValueError:
            continue
        if abs(float(i.get(k) or 0) - newv) > 1e-9:
            log_change(f"gain:{k}", f"/tuning: {k} {i.get(k)} -> {newv}")
        i[k] = newv
    # v1.0: hw-gränserna är hårdkodade till QAC31-området (RVA sommarläge
    # vid ~18 C inne) - formulärvärden kläms dit, inte sparas rå.
    for k, lo, hi, dflt in (("hw_min_c", QAC31_HW_MIN_C, QAC31_HW_MAX_C - 1, QAC31_HW_MIN_C),
                            ("hw_max_c", QAC31_HW_MIN_C + 1, QAC31_HW_MAX_C, QAC31_HW_MAX_C)):
        try:
            newv = max(lo, min(hi, float(f.get(k) or dflt)))
        except ValueError:
            newv = dflt
        if abs(float(i.get(k) or 0) - newv) > 1e-9:
            log_change(f"hw:{k}", f"/tuning: {k} {i.get(k)} -> {newv} (klämd till QAC31-område)")
        i[k] = newv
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
    log("startar: webb på port "
        f"{WEB_PORT}, data i {DATA}, mqtt {CONFIG['mqtt']['host'] or 'ej satt'}"
        f" | mode {CONFIG['injector']['mode']}, reglering "
        f"{CONFIG['auto'].get('enabled', 'off')}")
    threading.Thread(target=mqtt_manager, daemon=True).start()
    threading.Thread(target=weather_loop, daemon=True).start()
    threading.Thread(target=control_loop, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=WEB_PORT, log_level="warning")

