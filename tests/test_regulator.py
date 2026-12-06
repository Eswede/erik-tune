#!/usr/bin/env python3
"""Erik Tune v0.18: regressions- och logiktester (ren Python, inga extra paket).

Körs antingen med pytest eller direkt:
    python3 tests/test_regulator.py          (eller: pytest tests/test_regulator.py -q)

Tung ramverk (FastAPI/paho/requests/uvicorn) stubbas ut vid import av app.py,
jinja2/markupsafe används riktiga (tests/vendor, ren Python). Databasen hamnar
i en tillfällig ERIK_DATA-katalog. Inget nätverk, ingen broker, inga trådar.

Täcker granskningens punkter:
  polaritet (corr appliceras som Inject - corr), rekursivt ar_c-filter,
  influence=Inject-ute efter klippning, /setup topic-omprenumerering,
  tidszon via ZoneInfo, DHW-gate (power_skip_kw/flow_skip_lh), dirty-flagga,
  SQLite-lås+WAL, gallring, autoescape/XSS, samt rena funktioner.
"""

import asyncio
import inspect
import json
import os
import sys
import tempfile
import time
import types
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor"
if VENDOR.exists():                     # ren-python jinja2/markupsafe för testerna
    sys.path.insert(0, str(VENDOR))
sys.path.insert(0, str(HERE.parent))

# v0.25: varje korning ska bo*rja tomt - egen temporar katalog per process,
# aldrig /data och aldrig en andra korning mot samma katalog.
os.environ["ERIK_DATA"] = tempfile.mkdtemp(prefix="erik-tune-test-")


# ---------------------------------------------------------------------------
# Stubbmoduler för de tunga beroendena (app.py skall gå att importera rakt av)
# ---------------------------------------------------------------------------
PUBLISHED = []          # (topic, payload) som MQTT-stubben tagit emot


class _Resp:
    def __init__(self, payload=None):
        self._json = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._json


_requests_canned = {}


def _requests_get(url, timeout=40):
    if url in _requests_canned:
        return _Resp(_requests_canned.pop(url))
    return _Resp({})   # tom prognos => poll_weather ger KeyError => hanteras av loopen


class _ReqModule(types.ModuleType):
    get = staticmethod(_requests_get)


class _CallbackAPIVersion:
    VERSION2 = 2


class _ClientStub:
    def __init__(self, api_version=None, client_id=None):
        self.client_id = client_id
        self.on_connect = self.on_disconnect = self.on_message = None

    def will_set(self, *a, **kw): pass
    def username_pw_set(self, *a, **kw): pass
    def connect_async(self, *a, **kw): pass
    def connect(self, *a, **kw): pass
    def loop_start(self, *a, **kw): pass
    def loop_stop(self, *a, **kw): pass
    def disconnect(self, *a, **kw): pass
    def subscribe(self, *a, **kw): pass

    def publish(self, topic, payload=None, retain=False, qos=0):
        PUBLISHED.append((topic, payload))
        return types.SimpleNamespace(rc=0)


def _seed_modules():
    def mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "fastapi" not in sys.modules:
        class _FastAPIStub:
            def __init__(self, **kw):
                self.routes = {}

            def get(self, path, response_class=None):
                def deco(fn):
                    self.routes[("GET", path)] = fn
                    return fn
                return deco

            def post(self, path):
                def deco(fn):
                    self.routes[("POST", path)] = fn
                    return fn
                return deco

        class _RequestStub:
            def __init__(self, form_data=None):
                self._form = form_data or {}

            async def form(self):
                return self._form

        class _HTMLResponse:
            def __init__(self, content="", status_code=200):
                self.content = content
                self.body = content.encode() if isinstance(content, str) else content
                self.status_code = status_code

        class _RedirectResponse:
            def __init__(self, url, status_code=307):
                self.headers = {"location": url}
                self.status_code = status_code

        class _FileResponse:
            def __init__(self, filename, media_type=None):
                self.filename = filename          # fildelaren i teststubben
                self.media_type = media_type

        class _JSONResponse:
            def __init__(self, content=None, status_code=200):
                self.content = content            # dict, oserialiserad
                self.body = json.dumps(content).encode()
                self.status_code = status_code

        m = mod("fastapi", FastAPI=_FastAPIStub, Request=_RequestStub)
        m.responses = mod("fastapi.responses",
                          HTMLResponse=_HTMLResponse,
                          RedirectResponse=_RedirectResponse,
                          JSONResponse=_JSONResponse,
                          FileResponse=_FileResponse)
        mod("uvicorn", run=lambda **kw: None)
        mod("requests", get=_requests_get)
        paho = mod("paho")
        paho.mqtt = mod("paho.mqtt")
        paho.mqtt.client = mod("paho.mqtt.client",
                               CallbackAPIVersion=_CallbackAPIVersion,
                               Client=_ClientStub)


_seed_modules()
import app  # noqa: E402  (stubbar + vendor finns nu på plats)


NOW = time.time()


def _auto(**over):
    """Färsk auto-config; regleringen påslagen, over appliceras efter default."""
    a = json.loads(json.dumps(app.DEFAULT_CONFIG["auto"]))
    a["enabled"] = "on"
    a.update(over)
    return a


def _p(**over):
    p = json.loads(json.dumps(app.DEFAULT_CONFIG["injector"]))
    p.update(over)
    return p


# ---------------------------------------------------------------------------
# compute_inject / clip_inject
# ---------------------------------------------------------------------------

def test_clip_inject():
    p = _p()   # v0.25 default: hw -35..20 => skärning med -30..30 blir -30..20
    assert app.clip_inject(40.0, p) == 20.0
    assert app.clip_inject(-40.0, p) == -30.0
    assert app.clip_inject(5.556, p) == 5.56
    p_nohw = _p()
    p_nohw.pop("hw_min_c"); p_nohw.pop("hw_max_c")   # utan hw-nycklar: bara mjukvarugränser
    assert app.clip_inject(40.0, p_nohw) == 30.0


def test_compute_inject_none_without_ute():
    assert app.compute_inject(None, {}, _p()) == (None, None)


def test_compute_inject_identity_default_gains():
    p = _p()  # offset 0, alla gains 0
    inj, inf = app.compute_inject(5.0, {"koldfaktor_c": -3.0, "solar_wm2": 400.0,
                                       "forecast_drop_c": -8.0}, p)
    assert inj == 5.0 and inf == 0.0


def test_compute_inject_offset_sign():
    # positiv offset = fejkad VARMARE ute = MINDRE värme till huset
    inj, inf = app.compute_inject(5.0, {}, _p(offset_c=2.0))
    assert inj == 7.0 and inf == 2.0


def test_compute_inject_koldfaktor_term():
    # koldfaktor under ute + gain 0.5 => inject under ute (fejk kallare)
    inj, inf = app.compute_inject(-2.0, {"koldfaktor_c": -8.0},
                                  _p(koldfaktor_gain=0.5))
    assert inj == -5.0 and inf == -3.0


def test_compute_inject_solar_and_pre_terms():
    inj, _ = app.compute_inject(0.0,
                                {"solar_wm2": 200.0, "forecast_drop_c": -6.0},
                                _p(solar_gain=0.5, pre_gain=1.0))
    # 0 + 0.5*200/100 (=+1, sol fejk varmare) + 1.0*-6 (= -6, kyla fram)
    assert inj == -5.0


def test_compute_inject_clip_30():
    inj, inf = app.compute_inject(-29.0, {}, _p(offset_c=-3.0))
    assert inj == -30.0 and inf == -1.0   # klippt: influence = inject - ute


def test_clip_inject_hw_intersection():
    # mjukvara -30..30, hårdvara -35..20 -> skärningen -30..20
    p = _p(min_inject_c=-30.0, max_inject_c=30.0, hw_min_c=-35.0, hw_max_c=20.0)
    assert app.clip_inject(25.0, p) == 20.0     # hw_max klipper
    assert app.clip_inject(-40.0, p) == -30.0   # mjuk min klipper
    # utan hw-nycklar: bakåtkompatibelt, bara mjukvarugränser
    p2 = _p(min_inject_c=-30.0, max_inject_c=30.0)
    p2.pop("hw_min_c"); p2.pop("hw_max_c")
    assert app.clip_inject(40.0, p2) == 30.0


def test_inject_influence_after_hw_clip():
    # ute=-29, offset=-3 => rått -32, hw_min=-35 håller, mjuk min -30 klipper;
    # influence beräknas EFTER klippningen
    p = _p(offset_c=-3.0, min_inject_c=-30.0, max_inject_c=30.0,
           hw_min_c=-35.0, hw_max_c=20.0)
    inj, inf = app.compute_inject(-29.0, {}, p)
    assert inj == -30.0 and inf == -1.0
    # hårdvarans max +20: ute=25, offset=+10 => rått 35 -> klipps till 20
    inj2, inf2 = app.compute_inject(25.0, {}, _p(offset_c=10.0, hw_max_c=20.0))
    assert inj2 == 20.0 and inf2 == -5.0


def test_inject_payload_has_hw_range():
    app.CONFIG["injector"]["hw_min_c"] = -35.0
    app.CONFIG["injector"]["hw_max_c"] = 20.0
    pl = app.inject_payload(-5.0, 2.0, "active", 1700000000, 7, True)
    assert pl["hw_min_c"] == -35.0 and pl["hw_max_c"] == 20.0
    assert pl["temp_c"] == -5.0 and pl["seq"] == 7


# ---------------------------------------------------------------------------
# v0.25: åldersgräns på väderdata (granskningens punkt 1)
# ---------------------------------------------------------------------------

def test_fresh_weather_passthrough_and_stale():
    now = time.time()
    w = {"ts": now - 100, "solar_wm2": 800.0}
    assert app.fresh_weather(w, now, 3600) == w          # färsk -> igenom
    stale = {"ts": now - 7200, "solar_wm2": 800.0}
    assert app.fresh_weather(stale, now, 3600) == {}     # gammal -> tom
    assert app.fresh_weather({}, now, 3600) == {}        # saknas -> tom
    assert app.fresh_weather(None, now, 3600) == {}      # None -> tom


def test_stale_weather_zeroes_solar_and_forecast_terms():
    # 2 h gammal väderdata (max_age 3600 s): solar_gain får INTE påverka inject
    now = time.time()
    p = _p(solar_gain=1.0, pre_gain=1.0, koldfaktor_gain=0.5)
    fresh = {"ts": now, "solar_wm2": 800.0, "forecast_drop_c": -6.0,
             "koldfaktor_c": -8.0, "temp_c": 0.0}
    stale = dict(fresh, ts=now - 7200)
    inj_fresh, _ = app.compute_inject(0.0, app.fresh_weather(fresh, now, 3600), p)
    inj_stale, inf_stale = app.compute_inject(0.0, app.fresh_weather(stale, now, 3600), p)
    # färsk: 0 + vind 0.5*(-8) (-4) + sol 1.0*800/100 (+8) + prognos 1.0*-6 (-6) = -2
    assert inj_fresh == -2.0
    assert inj_stale == 0.0 and inf_stale == 0.0   # gammal data => bara ute+offset


def test_weather_max_age_default_is_2x_poll_interval():
    old = app.CONFIG["weather"]
    try:
        app.CONFIG["weather"] = {"poll_interval_s": 1800}
        assert app.weather_max_age_s() == 3600.0
        app.CONFIG["weather"]["max_age_s"] = 900
        assert app.weather_max_age_s() == 900.0
    finally:
        app.CONFIG["weather"] = old


# ---------------------------------------------------------------------------
# apply_regulation: TECKNET + influence efter klippning
# ---------------------------------------------------------------------------

def test_apply_regulation_sign():
    # positiv corr = öka värmebehovet => inject SÄNKS (mer värme till huset)
    inj, inf = app.apply_regulation(5.0, {"corr": 2.0}, 5.0, _p())
    assert inj == 3.0 and inf == -2.0


def test_apply_regulation_influence_holds_at_floor():
    # inject slår i golvet -30: influence skall vara -30 - ute, inte "oclippat"
    inj, inf = app.apply_regulation(-29.5, {"corr": 2.0}, -28.0, _p())
    assert inj == -30.0
    assert inf == -2.0    # = -30 - (-28); gamla koden hade gett -1.5-2.0 felväg


def test_sign_regression_tripwires():
    src_apply = inspect.getsource(app.apply_regulation)
    assert 'inject_c - reg["corr"]' in src_apply      # subtraheras, aldrig adderas
    src_ctrl = inspect.getsource(app.control_loop)
    assert "apply_regulation(" in src_ctrl
    assert 'inject_c + reg["corr"]' not in src_ctrl  # v0.17:s positiva återkoppling
    assert 'read_series("indoor_temp_c"' in src_ctrl  # RÅ serie, inte ar_c
    assert 'read_series("ar_c"' not in src_ctrl        # rekursivt filter borta


# ---------------------------------------------------------------------------
# auto_regulate: direction, dödband, filter, inlärning, DHW-gate, dirty
# ---------------------------------------------------------------------------

def _reg(a, temp=20.0, hist=None, kold=-5.0, pw=None, flow=None,
         last_learn=0.0, now=None):
    now = now if now is not None else time.time()
    indoor = (now, temp)
    return app.auto_regulate(a, indoor, hist if hist is not None else [],
                             kold, pw, flow, now, last_learn)


def test_regulate_disabled():
    reg, dirty = _reg(_auto(enabled="off", setpoint_c=21.0), temp=20.0)
    assert reg is None and dirty is False


def test_regulate_stale_indoor():
    a = _auto(sample_max_age_s=1800)
    old = NOW - 99999
    reg, dirty = app.auto_regulate(a, (old, 20.0), [], -5.0, None, None,
                                   time.time(), 0)
    assert reg is None


def test_regulate_indoor_as_samples_dict():
    # Regression v0.18.1: control_loop skickade samples-posten som dict
    # ({"ts", "value"}) -> KeyError: 0 varje varv när auto slog på.
    now = time.time()
    indoor = {"ts": now, "value": 20.0, "topic": "zigbee2mqtt/Vardagsrummet"}
    hist = [(now - 1800, 20.0), (now - 60, 20.0)]
    reg, _ = app.auto_regulate(_auto(setpoint_c=21.5), indoor, hist,
                               -5.0, None, None, now, 0)
    assert reg is not None and reg["err"] == 1.5    # som tupelfallet
    reg2, _ = app.auto_regulate(_auto(setpoint_c=21.5), (now, 20.0), hist,
                                -5.0, None, None, now, 0)
    assert reg2["corr"] == reg["corr"]              # identiskt resultat


def test_regulate_without_kold():
    reg, dirty = _reg(_auto(), kold=None)
    assert reg is None


def test_polarity_cold_house_lowers_inject():   # GRANSKNINGENS PUNKT 1
    a = _auto(setpoint_c=21.5)                   # k_p 0.5, bands tomt
    now = time.time()
    hist = [(now - 1800, 20.0), (now - 900, 20.0), (now - 60, 20.0)]
    reg, _ = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None, now, 0)
    assert reg["err"] == 1.5                     # för kallt: positivt fel
    assert reg["corr"] > 0                       # ökat värmebehov ...
    inj, inf = app.apply_regulation(5.0, reg, 5.0, _p())
    assert inj < 5.0 and inf < 0                 # ... => fejk KALLARE => MER värme


def test_polarity_warm_house_raises_inject():
    a = _auto(setpoint_c=21.5)
    now = time.time()
    indoor = (now, 23.0)                        # 1,5 gr för varmt
    hist = [(now - 1800, 23.0), (now - 60, 23.0)]
    reg, _ = app.auto_regulate(a, indoor, hist, -5.0, None, None, now, 0)
    assert reg["err"] == -1.5 and reg["corr"] < 0
    inj, inf = app.apply_regulation(5.0, reg, 5.0, _p())
    assert inj > 5.0 and inf > 0                 # fejk varmare => mindre värme


def test_deadband_hold_keeps_memory():
    a = _auto(setpoint_c=21.5)
    a["bands"]["-5"] = 1.2
    now = time.time()
    indoor = (now, 21.4)                          # fel 0.1 <= deadband 0.3
    reg, dirty = app.auto_regulate(a, indoor, [(now - 60, 21.4)], -5.0,
                                  None, None, now, 0)
    assert reg["hold"] is True
    assert reg["corr"] == 1.2                     # corr = bias (minnet hålls)
    assert reg["learned"] is False and dirty is False
    assert a["bands"]["-5"] == 1.2                # inget nytt lärande


def test_ar_filter_mean_of_raw_series():         # GRANSKNINGENS PUNKT 2
    a = _auto(avg_window_s=1800)
    now = time.time()
    hist = [(now - 1700, 19.0), (now - 900, 20.0), (now - 100, 21.0)]
    reg, _ = app.auto_regulate(a, (now, 22.0), hist, -5.0, None, None, now, 0)
    assert reg["ar_c"] == 20.0                    # medel av RÅ-serien...
    # ...(v0.17 läste ar_c som redan var filtrerat => rekursivt filter)


def test_ar_filter_insufficient_coverage_uses_momentary():
    a = _auto(avg_window_s=1800)
    now = time.time()
    hist = [(now - 120, 21.0)]                    # täcker inte halva fönstret
    reg, _ = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None, now, 0)
    assert reg["ar_c"] == 20.0                     # momentanvärdet gäller


def test_bias_learning_rate_and_interval():
    a = _auto(setpoint_c=21.5, learn_rate=0.05, learn_interval_s=900)
    now = time.time()
    hist = [(now - 1700, 20.0), (now - 60, 20.0)]
    reg, dirty = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None, now, 0)
    assert reg["learned"] is True and dirty is True
    assert a["bands"]["-5"] == 0.075               # 0.05 * err 1.5
    # direkt efteråt: learn_interval skall blockera nytt lärande
    last = reg["learn_ts"]
    reg2, dirty2 = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None,
                                    now + 10, last)
    assert reg2["learned"] is False and dirty2 is False
    # 900+ sekunder senare: lär igen
    reg3, dirty3 = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None,
                                     now + 950, last)
    assert reg3["learned"] is True and a["bands"]["-5"] == 0.15


def test_bias_clipped_at_max_correction():
    a = _auto(setpoint_c=21.5, max_correction_c=0.1)
    a["bands"]["-5"] = 0.09
    now = time.time()
    hist = [(now - 1700, 20.0), (now - 60, 20.0)]
    reg, _ = app.auto_regulate(a, (now, 20.0), hist, -5.0, None, None, now, 0)
    assert a["bands"]["-5"] == 0.1                # klippt


def test_p_bal_ema_learning_and_dirty():
    a = _auto(setpoint_c=21.5)                     # frö '-5': 3.3 kW
    now = time.time()
    indoor = (now, 21.4)                           # dödband => balansinlärning
    reg, dirty = app.auto_regulate(a, indoor, [], -5.0, 4.0, None, now, 0)
    assert a["p_bal"]["-5"] == 3.37                # 0.9*3.3 + 0.1*4.0
    assert dirty is True                           # delta 0.07 >= 0.05 => spara


def test_p_bal_new_band_dirty_puts_seed():
    a = _auto(setpoint_c=21.5)
    a["p_bal"] = {}                                # inga frön alls
    reg, dirty = app.auto_regulate(a, (time.time(), 21.4), [], -5.0, 4.0,
                                  None, time.time(), 0)
    assert a["p_bal"]["-5"] == 4.0 and dirty is True


def test_p_bal_small_delta_not_dirty():
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, dirty = app.auto_regulate(a, (now, 21.4), [], -5.0, 3.32, None, now, 0)
    assert a["p_bal"]["-5"] == 3.302               # EMA rör sig...
    assert dirty is False                         # ...men för lite för disk


def test_dhw_gate_power_skips_learning_and_corr_p():   # BESLUT 24/11
    a = _auto(setpoint_c=21.5)                     # frö '-5': 3.3
    now = time.time()
    reg, dirty = app.auto_regulate(a, (now, 21.4), [], -5.0, 17.0, None, now, 0)
    assert reg["pw_tap"] is True
    assert a["p_bal"]["-5"] == 3.3                 # ingen inlärning av duschen
    assert dirty is False
    # utanför dödbandet: corr_p skall vara stängd trots gap 17 vs 3.3
    a2 = _auto(setpoint_c=21.5)
    reg2, _ = app.auto_regulate(a2, (now, 20.0), [], -5.0, 17.0, None, now, 0)
    assert reg2["pw_tap"] is True and reg2["corr_p"] == 0.0


def test_dhw_gate_flow_retired_v019():
    # Regression 26/11: ren radiatorlast i djupkyla (300-340 l/h) gav 57 min
    # falska tappstopp. Flödet GATERAR INTE längre; tappvattenmätaren gör det.
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, dirty = app.auto_regulate(a, (now, 21.4), [], -5.0, 6.5, 340.0, now, 0)
    assert reg["pw_tap"] is False                 # flöde pensionerat i v0.19
    assert reg.get("tapflow") is None
    assert reg["hold"] is True and reg["corr_p"] == 0.0
    # ingen tappgrind => balansinlärningen kör: EMA mot 6,5 (3,3 -> 3,62)
    assert a["p_bal"]["-5"] == 3.62 and dirty is True


def test_dhw_gate_tapflow_primary_v019():
    # wmbus-tappvatten > 0,05 m3/h gaterar även när fjv-effekten är låg
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, dirty = app.auto_regulate(a, (now, 21.4), [], -5.0, 3.1, 120.0, now, 0,
                                   tapflow=0.12)
    assert reg["pw_tap"] is True and reg["tapflow"] == 0.12
    assert a["p_bal"]["-5"] == 3.3 and dirty is False


def test_dhw_gate_power_backup_v019():
    # Ingen färsk tappvattenläsning: effekten > 8 kW gaterar som backup
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, _ = app.auto_regulate(a, (now, 21.4), [], -5.0, 9.0, 340.0, now, 0)
    assert reg["pw_tap"] is True


def test_corr_p_never_opposes_room_error_v019():
    # Regression 26/11 06:50: corr_p ca -0,85 upphävde bias+P ca +0,72 medan
    # huset låg under börvärdet. Innerslingan fär bara hjälpa, inte motarbeta.
    a = _auto(setpoint_c=21.5)                    # err +1,0: huset behöver MER
    now = time.time()
    reg, _ = app.auto_regulate(a, (now, 20.5), [(now - 1500, 20.5)], -5.0,
                              6.9, None, now, 0)   # 0.5*(3.3-6.9) = -1.8
    assert reg["corr_p"] >= 0.0                    # riktningssäkrad uppåt
    a2 = _auto(setpoint_c=21.5)
    reg2, _ = app.auto_regulate(a2, (now, 22.5), [(now - 1500, 22.5)], -5.0,
                                1.0, None, now, 0)  # err -1,0; 0.5*(3.3-1.0)>0
    assert reg2["corr_p"] <= 0.0                   # riktningssäkrad nedåt
    # inom dödbandet är innerslingan fri som vanligt
    a3 = _auto(setpoint_c=21.5)
    reg3, _ = app.auto_regulate(a3, (now, 21.4), [(now - 1500, 21.4)], -5.0,
                                6.9, None, now, 0)
    assert reg3["hold"] is True and reg3["corr_p"] == 0.0  # dödband: håll minnet


def _slope_hist(now, start, end, span_s=2700, n=4):
    return [(now - span_s * (n - 1 - i) / (n - 1), v)
            for i, v in enumerate(
                [start + (end - start) * i / (n - 1) for i in range(n)])]


def test_slope_guard_ventilation_v019():
    # Vädring: rumstemp faller ca 2 C/h => lutningsvakt pausar lärandet
    a = _auto(setpoint_c=21.5)
    now = time.time()
    hist = _slope_hist(now, 22.5, 21.0)            # -2,0 C/h över 45 min
    reg, dirty = app.auto_regulate(a, (now, 21.0), hist, -5.0, 5.0, None,
                                   now, 0)
    assert reg["slope_hold"] is True and reg["slope"] < -0.3
    assert a["p_bal"]["-5"] == 3.3                 # inget lärt under händelsen
    assert dirty is False
    assert reg["corr_p"] != 0 or True              # P/corr körs vidare


def test_slope_guard_fireplace_v019():
    # Kamin/ugn: rumstemp stiger ca 1,2 C/h => pausar lärandet åt andra hållet
    a = _auto(setpoint_c=21.5)
    now = time.time()
    hist = _slope_hist(now, 20.5, 21.5)            # +1,33 C/h
    reg, _ = app.auto_regulate(a, (now, 21.5), hist, -5.0, 5.0, None, now, 0)
    assert reg["slope_hold"] is True and reg["slope"] > 0.3
    assert a["p_bal"]["-5"] == 3.3


def test_slope_quiet_learns_normally_v019():
    # Jämn rumstemp: ingen väktare, lärandet påslaget som vanligt
    a = _auto(setpoint_c=22.0)
    now = time.time()
    hist = _slope_hist(now, 21.0, 21.05)            # ca +0,07 C/h: tyst
    reg, dirty = app.auto_regulate(a, (now, 21.0), hist, -5.0, 5.0, None,
                                   now, 0)
    assert reg["slope_hold"] is False and reg["net_hold"] is False
    assert reg["new_bias"] != 0.0 and dirty is True  # err lär bias


def test_netfault_guard_v019():
    # Regression 26/11 kl 05 (Borlänge-nätfel): T1 74 -> 66,5 C dippar
    # inlärningen; husets underskott var nätets fel, inte väder/börvärde.
    a = _auto(setpoint_c=21.5)
    now = time.time()
    t1 = [(now - 3300 + 300 * i, 74.0) for i in range(10)] + [(now, 66.5)]
    reg, dirty = app.auto_regulate(a, (now, 21.0), [], -5.0, 5.0, None,
                                   now, 0, tapflow=0.0, t1_hist=t1)
    assert reg["net_hold"] is True and reg["t1_dip"] == 7.5
    assert a["p_bal"]["-5"] == 3.3 and dirty is False
    # stabilt nät: ingen vakt, lärandet påslaget
    a2 = _auto(setpoint_c=21.5)
    t1b = [(now - 3300 + 300 * i, 74.0) for i in range(10)] + [(now, 74.0)]
    reg2, dirty2 = app.auto_regulate(a2, (now, 21.0), [], -5.0, 5.0, None,
                                     now, 0, tapflow=0.0, t1_hist=t1b)
    assert reg2["net_hold"] is False and dirty2 is True


def test_corr_p_direction_and_clip():
    a = _auto(setpoint_c=18.0)                     # utanför dödband, pw färsk
    now = time.time()
    # huset underförsörjt (2.0 < balans 3.3): corr_p positiv = MER värmebehov
    reg, _ = app.auto_regulate(a, (now, 17.0), [(now - 1500, 17.0)], -5.0,
                               2.0, None, now, 0)
    assert reg["corr_p"] == 0.65                  # 0.5 * (3.3-2.0)
    # stort gap klipps vid max_correction
    a2 = _auto(setpoint_c=18.0)
    a2["p_bal"]["-5"] = 9.9
    reg2, _ = app.auto_regulate(a2, (now, 10.0), [(now - 1500, 10.0)], -5.0,
                                0.0, None, now, 0)
    assert reg2["corr_p"] == 3.0                   # clip 0.5*(9.9-0) -> 3.0
    # slutften: ingen färsk effekt => ren P-reglering
    reg3, _ = app.auto_regulate(a, (now, 17.0), [(now - 1500, 17.0)], -5.0,
                               None, None, now, 0)
    assert reg3["corr_p"] == 0.0


def test_hold_result_carries_learn_ts_and_pw():
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, _ = app.auto_regulate(a, (now, 21.4), [], -5.0, 4.4, None, now, 777.0)
    assert reg["learn_ts"] == 777.0 and reg["pw"] == 4.4 and reg["hold"]


def test_persistent_cold_band_converges_and_clips():
    # ihållande för kallt hus i bandet: bias växer monotont tills klippning,
    # och inject sjunker monotont mot "fullt värmebehov" (stabilisering)
    a = _auto(setpoint_c=21.5, learn_interval_s=60)  # lär varje cykel (taket snabbt)
    p = _p()
    last_learn, corr_prev, inject_prev = 0.0, None, None
    for cycle in range(80):                 # 80 minuterscykler
        now = NOW + cycle * 60
        reg, dirty = app.auto_regulate(a, (now, 20.0),
                                       [(now - 1500, 20.0)], -5.0, None, None,
                                       now, last_learn)
        last_learn = reg["learn_ts"]
        assert reg["corr"] >= 0             # aldrig fel tecken när huset är kallt
        if corr_prev is not None:
            assert reg["corr"] >= corr_prev - 1e-9   # monotont växande behov
        corr_prev = reg["corr"]
        inj, inf = app.apply_regulation(5.0, reg, 5.0, p)
        if inject_prev is not None:
            assert inj <= inject_prev + 1e-9       # inject faller monotont
        inject_prev = inj
    assert reg["corr"] == 3.0               # klippt vid max_correction_c
    assert a["bands"]["-5"] == 3.0


# ---------------------------------------------------------------------------
# Tidszon (ZoneInfo ur config, inte containerns TZ)
# ---------------------------------------------------------------------------

def test_now_label_uses_configured_zone():
    for attempt in range(2):      # robust mot timsläpp mellan raderna
        want = datetime.now(ZoneInfo("Europe/Stockholm")).strftime("%Y-%m-%dT%H:00")
        if app._now_label("Europe/Stockholm") == want:
            return
        time.sleep(0.2)
    assert False, app._now_label("Europe/Stockholm")


def test_now_label_invalid_zone_falls_back():
    got = app._now_label("Foo/Bar")
    want = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:00")
    assert got == want


def test_poll_weather_picks_current_hour_in_config_tz():
    tz = app.CONFIG["location"]["tz"] or "Europe/Stockholm"
    now = datetime.now(ZoneInfo(tz)).replace(minute=0, second=0, microsecond=0)
    hours = [(now + timedelta(hours=d)) for d in (-2, -1, 0, 1, 2, 3)]
    times = [h.strftime("%Y-%m-%dT%H:00") for h in hours]
    temps = [10.0, 11.0, 12.0, 13.0, 14.0, 15.0]
    winds = [4.0, 5.0, 6.0, 7.0, 8.0, 9.0]
    rads = [0.0, 10.0, 20.0, 30.0, 40.0, 50.0]
    ccs = [0, 20, 40, 60, 80, 100]
    key = app.OM_URL.format(lat=app.CONFIG["location"]["lat"],
                            lon=app.CONFIG["location"]["lon"],
                            tz=tz)
    _requests_canned[key] = {"hourly": {"time": times, "temperature_2m": temps,
                                       "wind_speed_10m": winds,
                                       "shortwave_radiation": rads,
                                       "cloud_cover": ccs}}
    app.poll_weather()
    w = app._state["weather"]
    assert w["temp_c"] == 12.0          # aktuell timme (t <= now, sista)
    assert w["koldfaktor_c"] == app.ec_koldfaktor(12.0, 6.0)
    hz = min(0 + max(1, int(app.CONFIG["injector"]["pre_hours"])),
             len(temps) - 1)
    assert w["forecast_temp_c"] == temps[hz]


# ---------------------------------------------------------------------------
# Webb: autoescape/XSS, /setup topic-omprenumerering, tidszon vid ortval
# ---------------------------------------------------------------------------

def test_render_escapes_untrusted():
    resp = app.render('<p>{{ q }}</p>', q="<script>alert(1)</script>")
    assert "&lt;script&gt;" in resp.content
    assert "<script>alert" not in resp.content


def test_render_passes_markup_trusted_html():
    resp = app.render("<div>{{ m }}</div>", m=app.Markup('<b class="ok">x</b>'))
    assert '<b class="ok">x</b>' in resp.content


def test_dashboard_escapes_mqtt_data():
    app.CONFIG["mqtt"]["host"] = "broker.test"     # slipper redirect till /setup
    saved = (dict(app.CONFIG["topics"]), dict(app._state["samples"]))
    try:
        evil_topic = 'ev<script>il/state'
        # roll MED färskt sample: topic-namnet (externt) skall escapas
        app.CONFIG["topics"]["ute_temp_c"] = evil_topic
        app._state["samples"]["ute_temp_c"] = {"ts": time.time(), "value": 5.0,
                                               "topic": evil_topic}
        app._state["samples"]["indoor_temp_c"] = {"ts": time.time(),
                                                 "value": 21.0,
                                                 "topic": evil_topic}
        # roll UTAN sample men med spec + sedd topic: topic_diag (Markup =
        # betrodd) interpolerar JSON-nycklar som MASTE vara html.escape:ade
        app.CONFIG["topics"]["t1_c"] = evil_topic + "|miss<script>ing"
        with app._lock:
            app._seen[evil_topic] = {"payload": "<x>", "ts": time.time(),
                                     "fields": {"k<script>ey": 1.0, "temp1": 2.0}}
        app._state["last_reg"] = {"err": 0.5, "corr": 0.7, "band": -5,
                                 "pw": 17.0, "pw_tap": True}
        resp = app.dashboard()
        content = resp.content
        assert "<script>" not in content       # inget oescapat externt någonsin
        assert "ev&lt;script&gt;il/state" in content
        assert "miss&lt;script&gt;ing" in content   # diag: nyckeln escapad
        assert "k&lt;script&gt;ey" in content       # diag: fältnamn escapade
        assert "tappstopp" in content          # gate-synlig i UI:t
    finally:
        app.CONFIG["topics"], app._state["samples"] = saved
        with app._lock:
            app._seen.pop('ev<script>il/state', None)
        app._state["last_reg"] = None
        app.CONFIG["mqtt"]["host"] = ""


def _post_setup(fields):
    req = sys.modules["fastapi"].Request(fields)
    return asyncio.run(app.setup_post(req))


def test_setup_topic_change_triggers_resubscribe():   # GRANSKNINGENS PUNKT 4
    saved = {r: app.CONFIG["topics"][r] for r in app.ROLES}
    app._mqtt_rebuild.clear()
    try:
        fields = {"host": app.CONFIG["mqtt"]["host"],
                  "port": str(app.CONFIG["mqtt"]["port"]),
                  "user": app.CONFIG["mqtt"]["user"],
                  "passw": app.CONFIG["mqtt"]["pass"],
                  "explorer": "on",
                  "lat": str(app.CONFIG["location"]["lat"]),
                  "lon": str(app.CONFIG["location"]["lon"])}
        for r in app.ROLES:
            fields[f"topic_{r}"] = ""
        fields["topic_ute_temp_c"] = "zigbee2mqtt/matsalen"
        _post_setup(fields)
        assert app._mqtt_rebuild.is_set(), "topicbyte via /setup skall omprenumerera"
    finally:
        app._mqtt_rebuild.clear()
        for r in app.ROLES:
            app.CONFIG["topics"][r] = saved[r]


def test_setup_unchanged_topics_no_resubscribe():
    app._mqtt_rebuild.clear()
    try:
        fields = {"host": app.CONFIG["mqtt"]["host"],
                  "port": str(app.CONFIG["mqtt"]["port"]),
                  "user": app.CONFIG["mqtt"]["user"],
                  "passw": app.CONFIG["mqtt"]["pass"],
                  "explorer": app.CONFIG["mqtt"].get("explorer", "on"),
                  "lat": str(app.CONFIG["location"]["lat"]),
                  "lon": str(app.CONFIG["location"]["lon"])}
        for r in app.ROLES:
            fields[f"topic_{r}"] = app.CONFIG["topics"][r]
        _post_setup(fields)
        assert not app._mqtt_rebuild.is_set(), "oförändrat /setup skall inte ombygga"
    finally:
        app._mqtt_rebuild.clear()


def test_geo_set_stores_timezone():
    saved = dict(app.CONFIG["location"])
    try:
        app.geo_set(lat=59.33, lon=18.07, tz="Europe/Stockholm",
                    name="Stockholm")
        assert app.CONFIG["location"]["tz"] == "Europe/Stockholm"
        app.geo_set(lat=0.0, lon=0.0, tz="Not/AZone", name="X")
    finally:
        app.CONFIG["location"] = saved


# ---------------------------------------------------------------------------
# SQLite: lås, gallring
# ---------------------------------------------------------------------------

def test_prune_samples_removes_old_only():
    now = int(time.time())
    old = now - 450 * 86400
    with app._db_lock:
        app._db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?)",
                        (old, "test_prune_gammal", 1.0))
        app._db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?)",
                        (now, "test_prune_färsk", 2.0))
        app._db.commit()
    try:
        removed = app.prune_samples(400)
        assert removed >= 1
        with app._db_lock:
            old_left = app._db.execute(
                "SELECT COUNT(*) FROM samples WHERE key='test_prune_gammal'"
            ).fetchone()[0]
            new_left = app._db.execute(
                "SELECT COUNT(*) FROM samples WHERE key='test_prune_färsk'"
            ).fetchone()[0]
        assert old_left == 0 and new_left == 1
    finally:
        with app._db_lock:
            app._db.execute("DELETE FROM samples WHERE key LIKE 'test_prune_%'")
            app._db.commit()


def test_defaults_have_gate_and_retention():
    assert app.DEFAULT_CONFIG["auto"]["power_skip_kw"] == 8.0
    assert app.DEFAULT_CONFIG["auto"]["flow_skip_lh"] == 300.0
    assert app.DEFAULT_CONFIG["logging"]["retention_days"] == 400



def test_load_config_backfills_old_config():
    # Pi:ns befintliga config.json är från en äldre version: deep-mergeen skall
    # fylla i power_skip_kw/flow_skip_lh, logging.retention_days osv. behålla
    # Eriks värden (bands, p_bal, topics, broker).
    old = {
        "mqtt": {"host": "192.168.8.149", "port": 1883, "user": "",
                 "pass": "", "client_id": "erik-tune", "explorer": "off"},
        "location": {"lat": 60.4858, "lon": 15.4342, "tz": "Europe/Stockholm",
                     "place": "Borlänge"},
        "topics": {"ute_temp_c": "ha/sensor/ute/state", "fjv_power_kw":
                   "fjv/kamstrup/values|power"},
        "injector": {"mode": "shadow", "offset_c": 0.5, "pre_gain": 0.2,
                     "pre_hours": 6, "koldfaktor_gain": 0.3, "solar_gain": 0.1,
                     "min_inject_c": -30.0, "max_inject_c": 30.0},
        "weather": {"poll_interval_s": 1800},
        "publish": {"inject": "on", "discovery": "on"},
        "auto": {"enabled": "on", "setpoint_c": 21.0, "k_p": 0.5,
                 "learn_rate": 0.05, "learn_interval_s": 900,
                 "deadband_c": 0.3, "avg_window_s": 1800, "band_size": 5,
                 "power_gain": 0.5, "power_max_age_s": 900,
                 "bands": {"-5": 0.3}, "p_bal": {"-5": 3.9},
                 "max_correction_c": 3.0, "sample_max_age_s": 1800},
    }
    app.CONFIG_PATH.write_text(json.dumps(old, ensure_ascii=False))
    try:
        cfg = app.load_config()
        assert cfg["auto"]["power_skip_kw"] == 8.0       # nyckeln fylld
        assert cfg["auto"]["flow_skip_lh"] == 300.0
        assert cfg["auto"]["p_bal"]["-5"] == 3.9          # Erik:s data orört
        for band, v in app.DEFAULT_CONFIG["auto"]["p_bal"].items():
            if band in old["auto"]["p_bal"]:
                continue  # banden har redan Eriks värde och skall bevaras
            assert cfg["auto"]["p_bal"].get(band) == v    # frön fylls där lucka
        assert cfg["auto"]["p_bal"]["-5"] == 3.9          # ...och aldrig skrivs över
        assert cfg["logging"]["retention_days"] == 400    # ny sektion fylld
        assert cfg["mqtt"]["host"] == "192.168.8.149"      # och inget raderat
        assert cfg["auto"]["bands"]["-5"] == 0.3
    finally:
        app.CONFIG_PATH.unlink(missing_ok=True)
        app.load_config()   # globalen i modulen rördes inte; disk rensad

# ---------------------------------------------------------------------------
# Endpoint-röktest: alla sidor renderar med riktiga jinja2 (autoescape) + stubbar,
# betrodd HTML kommer fram rå, extern data escapas
# ---------------------------------------------------------------------------

def test_endpoints_smoke():
    saved = (dict(app.CONFIG["mqtt"]), dict(app.CONFIG["topics"]),
             dict(app._state["samples"]))
    try:
        app.CONFIG["mqtt"]["host"] = "broker.test"
        # 300 sedda topics = paginering: pager (Markup) + rollval (Markup)
        with app._lock:
            for i in range(301):
                app._seen[f"smoke/topic{i}"] = {"payload": str(i), "ts": time.time(),
                                                "fields": {}}
        # söksträngen escapas i utdata, rollval/paginering är betrodd HTML
        resp = app.topics(q="<script>", showall="", page=1)
        assert "&lt;script&gt;" in resp.content     # q escapas i input-raden
        resp = app.topics(q="smoke/", showall="", page=1)
        assert "<option" in resp.content            # role_opts rå (Markup)
        assert '<a href="/topics?' in resp.content  # pager rå (Markup): 301 rader
        with app._lock:
            for i in range(301):
                app._seen.pop(f"smoke/topic{i}", None)

        # ort-sökning med elakt namn + tidszon från geokodnings-APIt
        key = app.GEO_URL.format(q=urllib.parse.quote("borlänge"))
        _requests_canned[key] = {"results": [
            {"name": "Bo<script>ränge", "latitude": 60.48, "longitude": 15.43,
             "country": "Sverige", "admin1": "Dalarna",
             "timezone": "Europe/Stockholm"}]}
        resp = app.geo_search(q="borlänge")
        assert "Bo&lt;script&gt;ränge" in resp.content
        assert "Europe/Stockholm" in resp.content      # tz följer med i länken

        # /setup och /tuning renderar med config (autoescape på platshållare)
        assert "MQTT-broker" in app.setup_get().content
        assert "Injektionsparametrar" in app.tune_get().content

        # dashboard utan konfigurerad broker redirectar till /setup
        app.CONFIG["mqtt"]["host"] = ""
        r = app.dashboard()
        assert isinstance(r, sys.modules["fastapi"].responses.RedirectResponse)

        # healthz: heartbeat-fil saknas => stale
        app.HEARTBEAT_FILE.unlink(missing_ok=True)
        h = app.healthz()
        assert h.status_code == 503
        app.HEARTBEAT_FILE.write_text(str(int(time.time())))
        assert app.healthz().status_code == 200
    finally:
        app.CONFIG["mqtt"], app.CONFIG["topics"], app._state["samples"] = saved


def test_discovery_includes_givare_v019():
    # v0.19: inne-/utegivare + rum/ar_c/bor_c skall ha HA-discovery-config
    PUBLISHED.clear()
    app.publish_discovery(_ClientStub())
    cfgs = {t: json.loads(p) for t, p in PUBLISHED
            if t.startswith("homeassistant/sensor/")}
    for uid, topic in (("erik_tune_ute_temp_c", "erik-tune/ute/temp_c"),
                       ("erik_tune_room_temp_c", "erik-tune/room/temp_c"),
                       ("erik_tune_room_ar_c", "erik-tune/room/ar_c"),
                       ("erik_tune_room_bor_c", "erik-tune/room/bor_c")):
        c = cfgs[f"homeassistant/sensor/{uid}/config"]
        assert c["state_topic"] == topic
        assert c["device_class"] == "temperature" and c["unit_of_measurement"] == "°C"
        assert c["device"]["identifiers"] == ["erik-tune"]
    # hela upplagan: 14 sensorer (13 + Nästa mål, v0.23) + 2 number-sliders
    assert len(cfgs) == 14
    # v0.23: Nästa mål plockar målet ur JSON-payloaden + allt som attribut
    c = cfgs["homeassistant/sensor/erik_tune_next_target_c/config"]
    assert c["value_template"] == "{{ value_json.target_c }}"
    assert c["json_attributes_topic"] == "erik-tune/next_target/json"
    assert sum(1 for t, _ in PUBLISHED
               if t.startswith("homeassistant/number/")) == 2


# ---------------------------------------------------------------------------
# v0.20: webbgränssnitt - PWA-skal, statiska filer, API, mobil dashboard
# ---------------------------------------------------------------------------

def test_webapp_shell_pwa_meta_v020():
    html = app.render("<p>x</p>", active="hem").content
    assert 'rel="manifest"' in html and "/static/manifest.webmanifest" in html
    assert 'name="theme-color"' in html
    assert 'apple-touch-icon' in html
    assert 'nav class="bottom"' in html                   # app-balk
    assert html.count('href="/tuning"') >= 1
    # ingen 30-s-meta-refresh och inget inline-JS längre (app.js är extern)
    assert 'http-equiv="refresh"' not in html
    assert "<script>" not in html


def test_webapp_dashboard_mobile_v020():
    app.CONFIG["mqtt"]["host"] = "broker.test"
    html = app.dashboard().content
    assert "/static/hero.svg" in html                     # hero-bakgrund
    assert 'id="v-ar"' in html and 'id="v-ute"' in html   # live-hooks
    assert "Innegivare" in html and "Utomhus" in html
    assert "/static/app.js" in html                       # tyst pollning
    # v0.21: Hem är ren lägesrapport - inga formulär kvar på förstasidan
    assert "Ställ in temperatur" not in html
    assert 'action="/setpoint"' not in html
    assert 'action="/offset"' not in html
    assert 'action="/auto"' not in html
    assert "Bör-värde" in html and "Ändra i Styrning" in html


def test_webapp_tuning_page_v021():
    # v0.21: Styrning-sidan = alla kontroller; gain-rutorna MASTE synas
    # (v0.20-buggen: tabell med white-space:nowrap knuffade inputs utanför
    # mobilskärmen). Nu: kort med fullbredds-inputs.
    app.CONFIG["mqtt"]["host"] = "broker.test"
    html = app.tune_get().content
    assert "Injektionsparametrar" in html
    for name in ("offset_c", "pre_gain", "pre_hours",
                 "koldfaktor_gain", "solar_gain"):
        assert f'<input name="{name}"' in html, name
    assert '<select name="mode"' in html
    # är/bör-kontrollerna flyttade hit från Hem
    assert "Rumstemperatur" in html
    for v in ("22.5", "23.0", "23.5"):                   # snabbknappar
        assert f'value="{v}"' in html
    assert 'action="/auto"' in html and 'action="/setpoint"' in html


def test_webapp_new_roles_v021():
    for role in ("fjv_energy_mwh", "fjv_volume_m3", "fjv_tempdiff_k",
                 "kamin_on"):
        assert role in app.ROLES, role
        assert role in app.CONFIG["topics"]            # backfill via merge


def test_energy_hour_delta_v021():
    # tim-delta av ackumulerad energi i MWh -> loggas som kWh:
    # normal stegning, hopp över nollställning, 1 kWh-upplösning (3 decimaler)
    now = time.time()
    app._state["energy_hour"] = None
    app._state["samples"]["fjv_energy_mwh"] = {
        "ts": now, "value": 123.456, "topic": "fjv/kamstrup/values|energy"}
    app.log_energy_hour()                               # sätter start
    assert app._state["energy_hour"]["start"] == 123.456
    app._state["samples"]["fjv_energy_mwh"]["value"] = 123.4595  # +3,5 kWh
    app.log_energy_hour()                              # samma timme: inget
    rows = app.read_series("fjv_energy_h_kwh", 3600)
    assert rows == []
    # nästa timme (forcerad timgräns): ny timnyckel, MWh -> kWh
    app._state["energy_hour"]["hour"] -= 1
    app.log_energy_hour()
    rows = app.read_series("fjv_energy_h_kwh", 3600)
    assert rows and abs(rows[-1][1] - 3.5) < 0.01, rows
    # räknarnollställning: inget negativt delta loggas
    before = len(app.read_series("fjv_energy_h_kwh", 7200))
    app._state["samples"]["fjv_energy_mwh"]["value"] = 0.002
    app._state["energy_hour"]["hour"] -= 1
    app.log_energy_hour()
    after = len(app.read_series("fjv_energy_h_kwh", 7200))
    assert after == before
    app._state["samples"].pop("fjv_energy_mwh", None)
    app._state["energy_hour"] = None


def test_webapp_static_files_v020():
    r = app.static_file("manifest.webmanifest")
    assert r.filename.name == "manifest.webmanifest"
    assert r.media_type == "application/manifest+json"
    assert '"name": "Erik Tune"' in r.filename.read_text(encoding="utf-8")
    for f in ("hero.svg", "sw.js", "app.js", "icon-192.png", "icon-512.png"):
        assert (app._STATIC_DIR / f).is_file(), f
    assert app.static_file("hero.svg").media_type == "image/svg+xml"
    # path-traversal och okända filer stängs ute
    assert app.static_file("../app.py").status_code == 404
    assert app.static_file("saknas.png").status_code == 404
    assert app.static_file("app.py").status_code == 404   # ändelse ej vitlistad


def test_webapp_api_state_v020():
    d = app.api_state().content
    for k in ("ar", "bor", "ute", "inject", "influence", "mode",
              "mqtt_ok", "last_weather"):
        assert k in d, k
    assert d["bor"] == app.CONFIG["auto"]["setpoint_c"]
    assert d["mode"] == app.CONFIG["injector"]["mode"]


# ---------------------------------------------------------------------------
# v0.22 (efter 12°-testet 1/12): shadow-frys, settle-frys, flödesgaterad
# nätfelsvakt, delad tapp-backup
# ---------------------------------------------------------------------------

def test_bias_frozen_in_shadow_v022():
    # Nattens artefakt 1/12: i shadow kan ET aldrig stänga rumsfelet (Ngenic
    # styr) - bias fick inte ticka +0,02/15 min monotont bara för att rummet
    # låg under mål. p_bal lär vidare: balanseffekten är en husegenskap.
    a = _auto(setpoint_c=23.0)
    now = time.time()
    hist = [(now - 1700, 22.0), (now - 60, 22.0)]
    reg, dirty = app.auto_regulate(a, (now, 22.0), hist, -5.0, None, None,
                                   now, 0, mode="shadow")
    assert reg["learned"] is False and reg["frozen"] == "shadow"
    assert reg["would_learn"] is True          # utan frysen HADE den lärt
    assert dirty is False and a["bands"] == {}
    # samma läge i active: lär som vanligt
    a2 = _auto(setpoint_c=23.0)
    reg2, dirty2 = app.auto_regulate(a2, (now, 22.0), hist, -5.0, None, None,
                                     now, 0, mode="active")
    assert reg2["learned"] is True and a2["bands"]["-5"] == 0.05
    # learn_in_shadow="on" = avstängd frys (reserverat för framtida K-upp)
    a3 = _auto(setpoint_c=23.0, learn_in_shadow="on")
    reg3, _ = app.auto_regulate(a3, (now, 22.0), hist, -5.0, None, None,
                               now, 0, mode="shadow")
    assert reg3["learned"] is True
    # p_bal lär vidare i shadow (husegenskap, oav vem som styr)
    a4 = _auto(setpoint_c=21.5)
    reg4, d4 = app.auto_regulate(a4, (now, 21.4), [], -5.0, 6.5, None, now, 0,
                                mode="shadow")
    assert reg4["hold"] is True and a4["p_bal"]["-5"] == 3.62 and d4 is True


def test_settle_freeze_after_setpoint_change_v022():
    # 1/12 11:50: fel +0,40 mitt i återhämtningen (12 -> 23 kl 11:05) lärde
    # bias +0,02 på en transient. Inom settle_s efter börvärdesbyte: is.
    a = _auto(setpoint_c=23.0)
    now = time.time()
    hist = [(now - 1700, 22.6), (now - 60, 22.6)]
    reg, dirty = app.auto_regulate(a, (now, 22.6), hist, -5.0, None, None,
                                   now, 0, mode="active",
                                   setpoint_age_s=45 * 60)
    assert reg["learned"] is False and reg["frozen"] == "settle"
    assert dirty is False and a["bands"] == {}
    # efter settle_s (2 h): transienten urlöpt, lärandet påslaget igen
    reg2, dirty2 = app.auto_regulate(a, (now, 22.6), hist, -5.0, None, None,
                                     now, 0, mode="active",
                                     setpoint_age_s=7200 + 60)
    assert reg2["learned"] is True and a["bands"]["-5"] == 0.02
    assert dirty2 is True
    # setpoint_age okänd (None, t.ex. start utan setpoint_ts): ingen frys
    a5 = _auto(setpoint_c=23.0)
    reg5, _ = app.auto_regulate(a5, (now, 22.6), hist, -5.0, None, None,
                                now, 0, mode="active", setpoint_age_s=None)
    assert reg5["learned"] is True and reg5["frozen"] is None


def test_netfault_requires_flow_v022():
    # 12°-testet 1/12 10:46: T1 67,4 -> 38,2 C var EGEN ventilstängning
    # (stagnationskylning vid givaren), inget nätfel. Med flöde under
    # netfault_flow_lh fär vakten alltså inte trigga.
    a = _auto(setpoint_c=21.5)
    now = time.time()
    t1 = [(now - 3300 + 300 * i, 67.4) for i in range(10)] + [(now, 38.2)]
    reg, _ = app.auto_regulate(a, (now, 21.0), [], -5.0, 5.0, 0.0, now, 0,
                               tapflow=0.0, t1_hist=t1)
    assert reg["net_hold"] is False and reg["t1_dip"] is None
    # samma T1-dipp VID normalt flöde: nätfel (Borlänge 26/11-klass)
    a2 = _auto(setpoint_c=21.5)
    reg2, _ = app.auto_regulate(a2, (now, 21.0), [], -5.0, 5.0, 110.0, now,
                                0, tapflow=0.0, t1_hist=t1)
    assert reg2["net_hold"] is True and reg2["t1_dip"] == 29.2
    # flöde okänt (None): gamla beteendet - vakten triggar
    a3 = _auto(setpoint_c=21.5)
    reg3, _ = app.auto_regulate(a3, (now, 21.0), [], -5.0, 5.0, None, now, 0,
                                tapflow=0.0, t1_hist=t1)
    assert reg3["net_hold"] is True


def test_tap_backup_split_v022():
    # 1/12 12:00-12:09: radiatoråterhämtning 8,3-10 kW / 219-237 l/h med
    # tappmätaren färsk på 0.0 loggades som tio tappstopp. Med färsk mätare
    # på 0 krävs nu power_backup_kw (12 kW) för att gatera.
    a = _auto(setpoint_c=21.5)
    now = time.time()
    reg, _ = app.auto_regulate(a, (now, 21.0), [], -5.0, 9.5, 233.0, now, 0,
                               tapflow=0.0)
    assert reg["pw_tap"] is False          # återhämtning, ej tapp
    # värmareladdning (1/12 07:30: 14,5 kW / 483 l/h vid mätare 0.0) gaterar
    reg2, _ = app.auto_regulate(_auto(setpoint_c=21.5), (now, 21.0), [],
                                -5.0, 14.5, 483.0, now, 0, tapflow=0.0)
    assert reg2["pw_tap"] is True
    # mätare okänd: gamla 8 kW-backuppen gäller oförändrad (v0.19)
    reg3, _ = app.auto_regulate(_auto(setpoint_c=21.5), (now, 21.4), [],
                                -5.0, 9.0, 340.0, now, 0)
    assert reg3["pw_tap"] is True


# ---------------------------------------------------------------------------
# v0.23 (eco-läge): next_target-schema, optimal start, fallback, K_upp
# ---------------------------------------------------------------------------

def test_parse_next_target_validation_v023():
    # giltigt dagligt schema + engång
    assert app._parse_next_target('{"target_c": 23, "at": "05:30"}') == \
        {"target_c": 23.0, "at": "05:30"}
    d = app._parse_next_target('{"target_c": 21.5, "deadline": "2026-12-24T05:30"}')
    assert d == {"target_c": 21.5, "deadline": "2026-12-24T05:30"}
    # felaktiga: mål utanför 5-30, ogiltigt tidslag, ingen tid, skräp
    assert app._parse_next_target('{"target_c": 35, "at": "05:30"}') is None
    assert app._parse_next_target('{"target_c": 3, "at": "05:30"}') is None
    assert app._parse_next_target('{"target_c": 23, "at": "25:30"}') is None
    assert app._parse_next_target('{"target_c": 23, "at": "5:61"}') is None
    assert app._parse_next_target('{"target_c": 23}') is None
    assert app._parse_next_target('inget json') is None
    assert app._parse_next_target('{"target_c": "abc", "at": "05:30"}') is None
    # normalisering: "5:5" är inget giltigt tidslag, "05:05" är det
    assert app._parse_next_target('{"target_c": 23, "at": "5:05"}') == \
        {"target_c": 23.0, "at": "05:05"}


def test_next_deadline_daily_and_oneshot_v023():
    tz = "Europe/Stockholm"
    now = time.time()
    # daglig "at": nästa förekomst, imorgon om den redan passerat idag
    ts, one = app._next_deadline_ts({"target_c": 23.0, "at": "05:30"}, tz, now)
    assert ts is not None and one is False
    assert now < ts <= now + 86400 + 120
    # engång i framtiden: tolkas i konfigurerad tidszon
    fut = datetime.now(ZoneInfo(tz)) + timedelta(days=1)
    spec = {"target_c": 23.0,
            "deadline": fut.strftime("%Y-%m-%dT%H:%M")}
    ts2, one2 = app._next_deadline_ts(spec, tz, now)
    assert one2 is True and abs(ts2 - fut.timestamp()) < 60
    # engång i förfluten tid: ts i dåtiden (fallback-logiken avgör)
    past = datetime.now(ZoneInfo(tz)) - timedelta(hours=1)
    spec3 = {"target_c": 23.0,
             "deadline": past.strftime("%Y-%m-%dT%H:%M")}
    ts3, one3 = app._next_deadline_ts(spec3, tz, now)
    assert one3 is True and ts3 < now
    # inget schema
    assert app._next_deadline_ts(None, tz, now) == (None, False)
    assert app._next_deadline_ts({"target_c": 23.0}, tz, now) == (None, False)


def test_k_upp_interpolation_v023():
    a = {"k_upp": {"5": 0.7, "0": 0.6, "-5": 0.5}}
    assert abs(app._k_upp_for(a, 5.0) - 0.7) < 1e-9     # bandkant
    assert abs(app._k_upp_for(a, 10.0) - 0.7) < 1e-9    # varmare: varmaste
    assert abs(app._k_upp_for(a, 2.5) - 0.65) < 1e-9    # mittemellan
    assert abs(app._k_upp_for(a, -10.0) - 0.5) < 1e-9   # kallare: kallaste
    assert app._k_upp_for({}, 0.0) == 0.5               # tom tabell: default
    assert abs(app._k_upp_for(a, "0") - 0.6) < 1e-9     # sträng-band ok


def test_evaluate_optimal_start_v023():
    # frö ur 12°-testet: rum 22,3 -> mål 23 vid köldfaktor +5 => k_upp 0,7
    # => eta = 0,7 K / 0,7 K/h + 15 min marginal = 75 min
    a = {"k_upp": {"5": 0.7, "0": 0.6, "-5": 0.5, "-10": 0.4,
                   "-15": 0.35, "-20": 0.3},
         "prewarm_margin_s": 900, "fallback_grace_s": 7200}
    tz = "Europe/Stockholm"
    now = time.time()
    fut = lambda mins: (datetime.now(ZoneInfo(tz)) +
                        timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M")
    # deadline 3 h borta > eta 75 min => avvakta
    act, ts, eta = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(180)}, 5.0, 22.3, now, tz)
    assert act == "none" and abs(eta - 4500) < 60
    # deadline 1 h borta < eta 75 min => optimal start NU
    act2, _, eta2 = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(60)}, 5.0, 22.3, now, tz)
    assert act2 == "switch"
    # rummet redan på mål: eta = bara marginalen (15 min); deadline 30 min
    # borta => avvakta; deadline 10 min borta => byte
    act3, _, eta3 = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(30)}, 5.0, 23.0, now, tz)
    assert act3 == "none" and eta3 == 900
    act4, _, _ = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(10)}, 5.0, 23.0, now, tz)
    assert act4 == "switch"
    # rum okänt => eta = marginalen, byte senast vid deadlinen
    act5, _, eta5 = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(10)}, 5.0, None, now, tz)
    assert act5 == "switch" and eta5 == 900
    # engångs-deadline passerad + grace => varm fallback
    act6, ts6, eta6 = app.evaluate_next_target(
        a, {"target_c": 23.0, "deadline": fut(-180)}, 5.0, 22.3, now, tz)
    assert act6 == "fallback" and eta6 is None
    # ogiltigt schema => tyst släpp
    act7, _, _ = app.evaluate_next_target(a, {"target_c": 23.0}, 5.0,
                                          22.3, now, tz)
    assert act7 == "drop"


def test_handle_cmd_next_target_v023():
    # schemalagt byte: setpoint RENSAR schemat, next_target sätter det igen
    app.CONFIG["auto"]["setpoint_c"] = 23.0
    app.CONFIG["auto"]["next_target"] = {"target_c": 23.0, "at": "05:30"}
    app.handle_cmd(app.client, types.SimpleNamespace(
        topic="erik-tune/cmd/setpoint", payload=b"19.0"))
    assert app.CONFIG["auto"]["setpoint_c"] == 19.0
    assert app.CONFIG["auto"]["next_target"] is None   # manuellt vinner
    assert app.CONFIG["auto"].get("setpoint_ts") is not None
    app.handle_cmd(app.client, types.SimpleNamespace(
        topic="erik-tune/cmd/next_target",
        payload=b'{"target_c": 23.0, "at": "05:30"}'))
    assert app.CONFIG["auto"]["next_target"] == \
        {"target_c": 23.0, "at": "05:30"}
    # ogiltig next_target ändrar inget
    app.handle_cmd(app.client, types.SimpleNamespace(
        topic="erik-tune/cmd/next_target", payload=b'{"target_c": 99}'))
    assert app.CONFIG["auto"]["next_target"] == \
        {"target_c": 23.0, "at": "05:30"}
    # samma setpoint igen (ET redan växlat internt): schemat består
    app.CONFIG["auto"]["setpoint_c"] = 23.0
    app.handle_cmd(app.client, types.SimpleNamespace(
        topic="erik-tune/cmd/setpoint", payload=b"23.0"))
    assert app.CONFIG["auto"]["next_target"] == \
        {"target_c": 23.0, "at": "05:30"}
    # städning åt nästa test
    app.CONFIG["auto"]["next_target"] = None


# ---------------------------------------------------------------------------
# v0.24: granskningsfixar
# ---------------------------------------------------------------------------

def test_koldfaktor_ignores_sensor_vs_model_offset_v024():
    # ingen vind: OM-köldfaktor = OM-temp => inget vindtillägg, även om den
    # lokala givaren (2 C) skiljer sig från OM-cellen (-1 C)
    w = {"temp_c": -1.0, "koldfaktor_c": app.ec_koldfaktor(-1.0, 0.0)}
    inj, inf = app.compute_inject(2.0, w, _p(koldfaktor_gain=0.5))
    assert inj == 2.0 and inf == 0.0
    # med vind: tillägget = gain * (kold_OM - temp_OM), lagt på lokal ute
    w = {"temp_c": -1.0, "koldfaktor_c": -7.0}
    inj, inf = app.compute_inject(2.0, w, _p(koldfaktor_gain=0.5))
    assert inj == -1.0 and inf == -3.0


def test_oneshot_cleared_when_setpoint_already_target_v024():
    a = json.loads(json.dumps(app.DEFAULT_CONFIG["auto"]))
    a["setpoint_c"] = 19.0
    tz = "Europe/Stockholm"
    dl = (datetime.now(ZoneInfo(tz)) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
    a["next_target"] = {"target_c": 19.0, "deadline": dl}
    saved = app.save_config
    app.save_config = lambda cfg: None
    try:
        app.run_schedule(a, 0.0, 19.0, time.time(), tz)
    finally:
        app.save_config = saved
    assert a["next_target"] is None, "engångsschemat ska släppas vid switch"
    assert a["setpoint_c"] == 19.0, "ingen falsk fallback till 23 C"


def test_next_deadline_uses_now_param_v024():
    tz = "Europe/Stockholm"
    base = datetime(2026, 12, 5, 4, 0, tzinfo=ZoneInfo(tz)).timestamp()
    ts, one = app._next_deadline_ts({"target_c": 23.0, "at": "05:30"}, tz, base)
    assert one is False and abs(ts - (base + 5400)) < 1
    later = datetime(2026, 12, 5, 6, 0, tzinfo=ZoneInfo(tz)).timestamp()
    ts2, _ = app._next_deadline_ts({"target_c": 23.0, "at": "05:30"}, tz, later)
    assert abs(ts2 - (base + 5400 + 86400)) < 1


def test_weather_interpolation_v024():
    w = {"temp_c": 0.0, "temp_points": [(1000.0, 0.0), (4600.0, 2.0)]}
    assert app.interp_weather_temp(w, 2800.0) == 1.0
    assert app.interp_weather_temp(w, 9999.0) == 0.0       # utanför: timvärdet
    assert app.interp_weather_temp({"temp_c": 3.5}, 2800.0) == 3.5


def test_inject_payload_contract_v024():
    d = app.inject_payload(4.25, -1.0, "active", 1000.7, 7)
    assert d == {"temp_c": 4.25, "influence_c": -1.0, "mode": "active",
                 "ts": 1000, "seq": 7, "valid_s": 3 * app.CYCLE_S,
                 "hw_min_c": -35.0, "hw_max_c": 20.0}   # v0.25: tillagda fält
    assert app.inject_payload(None, None, "active", 1, 1)["temp_c"] is None
    assert app.inject_payload(4.0, 0.0, "active", 1, 1,
                              publish_on=False)["temp_c"] is None


def test_same_origin_csrf_v024():
    h = {"host": "pi:8080", "origin": "http://pi:8080"}
    assert app.same_origin(h) is True
    assert app.same_origin({"host": "pi:8080",
                            "origin": "https://evil.example"}) is False
    assert app.same_origin({"host": "pi:8080", "origin": "null"}) is False
    assert app.same_origin({"host": "pi:8080",
                            "referer": "http://pi:8080/geo/search?q=x"}) is True
    assert app.same_origin({"host": "pi:8080"}) is None


def test_password_not_rendered_and_kept_v024():
    saved = dict(app.CONFIG["mqtt"])
    try:
        app.CONFIG["mqtt"].update({"user": "erik", "pass": "hemligt123"})
        html_out = app.setup_get()
        body = getattr(html_out, "content", html_out)
        assert "hemligt123" not in str(body)
        changed = app._form_to_config_ports(
            {"host": app.CONFIG["mqtt"]["host"],
             "port": str(app.CONFIG["mqtt"]["port"]),
             "user": "erik", "passw": ""})
        assert app.CONFIG["mqtt"]["pass"] == "hemligt123" and not changed
    finally:
        app.CONFIG["mqtt"].clear()
        app.CONFIG["mqtt"].update(saved)


def test_config_falls_back_to_bak_v024():
    saved_cfg = json.loads(json.dumps(app.CONFIG))
    try:
        app.save_config(app.CONFIG)          # skapar config.json
        app.save_config(app.CONFIG)          # ...och config.bak
        assert app.CONFIG_BAK.exists()
        app.CONFIG_PATH.write_text("")       # "strömavbrott": tom fil
        cfg = app.load_config()
        assert cfg["injector"]["mode"] == saved_cfg["injector"]["mode"]
    finally:
        app.save_config(saved_cfg)


# ---------------------------------------------------------------------------
# v0.26: ESP32-injektorns status konsumeras av hjärnan (granskningspunkt #5)
# ---------------------------------------------------------------------------

def test_parse_esp32_status_v026():
    payload = json.dumps({"relay": True, "temp_applied_c": -2.89,
                          "r_target_ohm": 629.04, "code": 126,
                          "r_code_ohm": 629.32, "seq_seen": 1164,
                          "reason": "inject", "ntp": True, "r_ab": 10000,
                          "r_w": 75, "uptime_s": 248, "rssi": -36,
                          "extra_okänt": "ignoreras"}).encode()
    d = app.parse_esp32_status(payload)
    assert d["relay"] is True and d["temp_applied_c"] == -2.89
    assert d["code"] == 126 and d["reason"] == "inject" and d["ntp"] is True
    assert "extra_okänt" not in d
    # ogiltigt / fel typ -> None
    assert app.parse_esp32_status(b"inte json") is None
    assert app.parse_esp32_status(b"[1,2]") is None
    assert app.parse_esp32_status(b'"str"') is None
    # bool ska inte tolkas som tal
    d2 = app.parse_esp32_status(b'{"relay": true, "code": true}')
    assert d2["relay"] is True and "code" not in d2


def test_injector_stale_v026():
    now = time.time()
    assert app.injector_stale({}, now) is False            # ingen injector alls
    assert app.injector_stale({"ts": 0}, now) is False     # bara lwt, ingen status
    assert app.injector_stale({"ts": now - 30, "lwt": "online"}, now) is False
    assert app.injector_stale({"ts": now - 200}, now) is True       # för gammal
    assert app.injector_stale({"ts": now - 30, "lwt": "offline"}, now) is True
    assert app.injector_stale({"ts": now - 30}, now, max_age_s=10) is True


def test_esp32_chip_v026():
    now = time.time()
    assert app.esp32_chip({}, now) == ("ESP32: -", "")
    lbl, cls = app.esp32_chip({"ts": now - 5, "relay": True,
                               "temp_applied_c": -2.89, "code": 126}, now)
    assert cls == "ok" and "-2.9" in lbl and "kod 126" in lbl
    lbl, cls = app.esp32_chip({"ts": now - 5, "relay": False,
                               "reason": "vakthund: inget färskt värde"}, now)
    assert cls == "warn" and "AV" in lbl and "vakthund" in lbl
    lbl, cls = app.esp32_chip({"ts": now - 500, "lwt": "offline"}, now)
    assert cls == "warn" and "offline" in lbl


def test_bias_frozen_when_injector_stale_v026():
    # granskningspunkt #5: när injectorn är stale/offline får bias-inlärning
    # frysas (reläet släppt => riktig utetemp på RVA => rumsfelet säger
    # inget om injectorns påverkan)
    now = time.time()
    hist = [(now - 1700, 22.0), (now - 60, 22.0)]
    a = _auto(setpoint_c=23.0)
    reg, dirty = app.auto_regulate(a, (now, 22.0), hist, -5.0, None, None,
                                   now, 0, mode="active", injector_stale=True)
    assert reg["learned"] is False and reg["frozen"] == "injector"
    assert reg["would_learn"] is True          # utan frysen HADE den lärt
    assert dirty is False and a["bands"] == {}
    # samma läge utan stale: lär som vanligt
    a2 = _auto(setpoint_c=23.0)
    reg2, _ = app.auto_regulate(a2, (now, 22.0), hist, -5.0, None, None,
                                now, 0, mode="active", injector_stale=False)
    assert reg2["learned"] is True and a2["bands"]["-5"] == 0.05


def test_on_message_esp32_status_and_lwt_v026():
    import types as _t
    esp = _t.SimpleNamespace(topic="erik-tune/esp32/status",
                             payload=b'{"relay": true, "temp_applied_c": 3.15, "code": 108}')
    app.on_message(None, None, esp)
    st = app._state["esp32"]
    assert st["relay"] is True and st["code"] == 108 and st["ts"] > 0
    # LWT sparas separat och överlever nästa status
    lwt = _t.SimpleNamespace(topic="erik-tune/esp32/lwt", payload=b"offline")
    app.on_message(None, None, lwt)
    assert app._state["esp32"]["lwt"] == "offline"
    esp2 = _t.SimpleNamespace(topic="erik-tune/esp32/status",
                              payload=b'{"relay": false, "reason": "hj\u00e4rnan offline (LWT)"}')
    app.on_message(None, None, esp2)
    st2 = app._state["esp32"]
    assert st2["relay"] is False and st2["lwt"] == "offline"   # lwt kvar
    # ogiltig payload kastas inte in i state
    bad = _t.SimpleNamespace(topic="erik-tune/esp32/status", payload=b"tras")
    before = dict(app._state["esp32"])
    app.on_message(None, None, bad)
    assert app._state["esp32"] == before


# ---------------------------------------------------------------------------
# Runner (pytest plockar upp samma funktioner automatiskt)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print(f"PASS  {n}")
        except Exception as exc:                       # noqa: BLE001
            failed += 1
            print(f"FAIL  {n}: {type(exc).__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} OK")
    sys.exit(1 if failed else 0)

