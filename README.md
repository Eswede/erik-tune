# Erik Tune

A self-hosted, single-file "smart heating brain": a DIY alternative to commercial
smart heating controllers such as [Ngenic Tune](https://ngenic.se) for district
heating substations. Erik Tune computes a **faked outdoor temperature**
("Inject") from weather forecasts, wind chill and solar gain, publishes it over
MQTT, and logs everything to SQLite. In active use, an ESP32 + digital
potentiometer replaces the outdoor sensor signal of the heating controller
(that hardware lives in [`firmware/`](firmware/) (PlatformIO, ESP32-S3) and
[`kicad/`](kicad/) (schema/PCB); this repo is the brain).

> Not affiliated with Ngenic AB. "Erik Tune" is a personal hobby project
> inspired by how Ngenic Tune works.

## How it works

The injection brain runs one formula (all parameters tunable in the web UI):

```
Inject = outdoor
       + offset
       + windchill_gain * (windchill - outdoor)   # only when windchill is colder
       + solar_gain * radiation / 100             # W/m2, warms the signal
       + pre_gain * (forecast_temp(pre_hours) - outdoor)  # weather front lookahead
       clamped to [inject_min, inject_max]
```

With all gains at zero, Inject equals the real outdoor temperature and
Influence is 0: a safe starting point. Every term is visible in the UI so you
always know why the signal moves.

**Influence** = Inject minus real outdoor temperature, the same vocabulary as
Ngenic Tune, so both can run in parallel all winter for A/B comparison.

Optionally, a self-learning room controller (`auto`, off by default) nudges
Inject toward a target room temperature: a P-term on the filtered room error,
a learned bias per wind-chill band (slow integral), and a fast inner loop on
the measured district-heating power. **Sign convention (v0.18)**: a positive
correction means *increase heat demand* and is applied as `Inject − corr`,
because the substation's heating curve is falling: a higher faked outdoor
temperature means less heat. Balance learning and the power loop are paused
during tap-water stops. **DHW gate (v0.19)**: the primary tap indicator is
the wmbus tap-water meter (`auto.tapflow_skip_m3h`, radiator load reads 0);
the primary-flow test (`auto.flow_skip_lh`) is retired after deep-cold
radiator flow (300–340 l/h) caused an hour of false tap stops, and fjv power
> `auto.power_skip_kw` (17–33 kW peaks vs radiator p95 = 7.2 kW) remains as
backup. The inner power loop never opposes the room error (direction guard,
v0.19), and learning is paused during events the radiators cannot explain:
room-temperature slope beyond `auto.learn_slope_max_c_h` (open window /
fireplace) and district-heating network faults detected as a T1 dip beyond
`auto.netfault_drop_c` under the hourly median.

## Features

- **Single Python file** (`app.py`) with everything: MQTT, weather, brain, web UI, logging
- **MQTT with Home Assistant auto-discovery**: sensors appear under the device
  "Erik Tune": *Injected Outdoor*, *Influence*, *Köldfaktor* (wind chill now),
  *Köldfaktorprognos* (wind chill at horizon), *Solinstrålning*, *Prognostemp*,
  *Prognosändring*, *Mode*, plus the raw sensors *Utetemperatur*,
  *Rumstemperatur*, *Rumstemp filtrerad*, *Börvärde* and *Nästa mål*
  (the next scheduled target, v0.23; names in the UI are Swedish)
- **Eco schedule in the brain, not in HA (v0.23)**: HA sends *intent* (current
  setpoint + next target with a clock time), Erik Tune owns the execution:
  optimal start from a learned-per-band heating rate, and a fail-safe warm
  fallback if a one-shot deadline passes without a new target. The return
  from a night setback survives HA being down. See *Eco schedule & eco mode*
  below
- **Weather from [Open-Meteo](https://open-meteo.com)** (no API key), polled every
  30 minutes: temperature, wind, shortwave radiation, cloud cover
- **Wind chill (EC apparent temperature) computed internally**, both for now and
  for the whole forecast series: no weather API ships wind chill as a forecast
- **Built-in city search** (Open-Meteo geocoding): pick your position at
  `http://<host>:8080` and the forecast follows you, anywhere on the planet
- **SQLite logging** (every 60 s): outdoor, indoor, inject, influence, wind chill,
  solar, T1/T2, flow and power: your own regression data for heating-curve tuning
- **Shadow mode by default**: everything is published and logged, nothing is
  controlled. Switching to `active` mode is explicit, and the watchdog/failsafe
  lives on the ESP32 side (heartbeat timeout there parks the digipot at a fixed
  safe value)
- **Mobile-first web UI (v0.20)**: dark theme with gold accents, hero card with
  indoor/outdoor temperatures over a misty forest, setpoint quick buttons
  (22.5/23.0/23.5°), fixed bottom navigation (Hem/Styrning/Topics/Inställningar)
  and silent live updates every 15 s (`/api/state` + `static/app.js`): no page
  reloads, no flicker
- **Installable as an app (PWA)**: `static/manifest.webmanifest` + icons +
  service worker. iOS Safari: *Lägg till hemskärmen* works directly over HTTP
  on the LAN. Android Chrome shows the *Installera app* prompt only over
  HTTPS: see *HTTPS on the LAN* below

## HTTPS on the LAN (Android app install)

Chrome on Android requires a secure context before it offers the
"Installera app" banner. On plain `http://<pi>:8080` the manifest still makes
"Lägg till på startskärmen" available, but it opens as a shortcut. To get the
full prompt, serve the UI over HTTPS with a certificate your phone trusts:

1. Create a small CA and a certificate for the Pi's hostname (e.g. with
   `step-ca`, or `openssl` + your own CA)
2. Put a reverse proxy (caddy/nginx) in front that terminates TLS for
   `https://erik-tune.home.arpa` and proxies to `127.0.0.1:8080`, or pass
   `--ssl-certfile/--ssl-keyfile` to uvicorn
3. Install the CA certificate on the phone once
   (Settings → Security → Install certificate)
4. Open `https://…`, the padlock appears, and Chrome's menu offers
   *Installera app*

Everything stays on the LAN: the web UI has **no authentication**, so never
port-forward it and never expose the proxy publicly.

## MQTT contract

| Topic | Payload | Purpose |
|---|---|---|
| `erik-tune/inject/temp_c` | float, retain, QoS 1 | The faked outdoor temperature |
| `erik-tune/influence/c` | float, retain | Inject − real outdoor temperature |
| `erik-tune/mode` | `shadow` \| `active` | Publication-only marker |
| `erik-tune/heartbeat` | `online`/`offline` | Retained + MQTT LWT |
| `erik-tune/koldfaktor/c` | float | Wind chill right now |
| `erik-tune/forecast/koldfaktor_c` | float | Wind chill at horizon (+N h) |
| `erik-tune/weather/now` | JSON | Full weather: temp, wind, radiation, wind chill series |
| `erik-tune/solar/wm2` | int | Shortwave radiation |
| `erik-tune/inject/json` | JSON, retain, QoS 1 | ESP32-injektor-kontrakt (v0.24): `{"temp_c","influence_c","mode","ts","seq","valid_s"}`; `temp_c=null` = släpp reläet; `ts+valid_s < nu` = vakthund. Konsumeras av [`firmware/`](firmware/) |
| `erik-tune/esp32/status` | JSON, retain | Status från ESP32-firmware v2: `{relay, temp_applied_c, r_target_ohm, code, r_code_ohm, seq_seen, reason, ntp, r_ab, r_w, uptime_s, rssi}`. **Hjärnan konsumerar denna (v0.26)**: chip på dashboarden, `esp32` + `injector_stale` i `/api/state`, och bias-inlärningen fryses när injectorn är stale/offline |
| `erik-tune/esp32/lwt` | `online`/`offline`, retain, LWT | ESP32:ns egen anslutningsstatus |
| `erik-tune/esp32/cmd` | JSON, QoS 1 | Kommandon till ESP32: `{"r_ab": 9850, "r_w": 80}` kalibrerar digipoten (sparas i NVS); `{"test_code": 73}` ställer testkod (bara när reläet är AV) |
| `erik-tune/forecast/temp_c` | float | Forecast temperature at horizon |
| `erik-tune/forecast/drop_c` | float | Forecast temp − current temp |
| `erik-tune/ute/temp_c` | float, retain | Outdoor temp actually used (MQTT role or Open-Meteo fallback) |
| `erik-tune/room/temp_c` | float, retain | Raw indoor temp from the configured indoor role |
| `erik-tune/room/ar_c` | float, retain | Regulator's filtered room temp (30-min mean) |
| `erik-tune/room/bor_c` | float, retain | The setpoint the regulator aims at |
| `erik-tune/next_target/json` | JSON, retain | The active eco schedule: `{"target_c": 23.0, "at": "05:30", "eta_s": 4500, "deadline_iso": "..."}`; empty payload = no schedule |
| `erik-tune/inject/json` | JSON, retain, QoS 1, every cycle (v0.24) | **The ESP32 contract**: `{"temp_c": 4.25, "influence_c": -1.0, "mode": "active", "ts": 1796400000, "seq": 812, "valid_s": 180}`. `temp_c: null` = do not drive (no outdoor temperature, or publishing off) |

### ESP32 injector rules (v0.24)

The injector must only switch to the faked sensor when **all** of these hold,
and otherwise release the relay (real sensor connected):

1. a message on `erik-tune/inject/json` has been *received* within `valid_s`
   seconds (watchdog on arrival time; a retained value after a reboot does
   not count until a new `seq` arrives),
2. `mode == "active"`,
3. `temp_c` is not `null`,
4. `erik-tune/heartbeat` is not `offline` (LWT).

Clamp `temp_c` to the hardware range (the QAC31 injector covers +20 … −35 °C).
`heartbeat` is re-published every cycle since v0.24, so it also tracks a
stalled control loop, but the arrival-time watchdog above is the primary guard.

Command topics (from HA, a slider or `mosquitto_pub`; all retained on the Erik Tune side via saved config):

| Topic | Payload | Effect |
|---|---|---|
| `erik-tune/cmd/offset` | float | Manual Influence offset (Påverkan) |
| `erik-tune/cmd/mode` | `shadow` \| `active` | Publication-only marker |
| `erik-tune/cmd/setpoint` | float 5–30 | **Manual** target room temperature. Clears the schedule (manual wins) unless followed by `cmd/next_target` |
| `erik-tune/cmd/next_target` | JSON | The scheduled next target. `{"target_c": 23.0, "at": "05:30"}` recurs daily; `{"target_c": 23.0, "deadline": "2026-12-24T05:30"}` is one-shot. Invalid payloads are ignored, the previous schedule stands |

Subscribable roles (configured in the UI): outdoor temperature, indoor
temperature, heating supply/return (T1/T2), district heating flow (l/h), power
(kW), tap water flow (m3/h). Any role left empty simply stays unlogged, and if
the outdoor temperature topic is empty, Open-Meteo's current temperature is used.

## Eco schedule & eco mode (v0.23)

Eco mode is built on one principle: **HA sends intent, Erik Tune owns
execution and every failure mode.** HA never ramps a setpoint minute by
minute; it publishes the current target and, at every scheduled transition,
the next one. Erik Tune then:

1. **Waits** and regulates toward the current setpoint.
2. **Starts the recovery by itself** (optimal start): when
   `now + (gap / k_upp + margin) >= deadline` it switches the setpoint to the
   next target internally. `gap` is the room's distance to the next target,
   `k_upp` is the house's heating rate (K/h) for the current wind-chill band,
   `margin` is 15 min. No HA pulse is needed, so **the return from a night
   setback survives HA being down**.
3. **Fails warm**: a one-shot deadline that passed more than
   `fallback_grace_s` (2 h) ago without a new target drops the schedule and
   sets the setpoint to `fallback_target_c` (23°) with a loud log line. Daily
   `at`-times can never pass permanently, so "away/vacation without a
   schedule" is untouched.

### Failure modes

| Failure | Result | Protection |
|---|---|---|
| HA dies after "night 19°" | – | ET has `next_target 23@05:30` and recovers alone |
| HA dies, one-shot deadline passes | warm house | After 2 h grace: setpoint → `fallback_target_c` + log line |
| Eco with no pending deadline (vacation) | – | No pending deadline = no fallback: the low setpoint stands |
| MQTT broker / ET restart | – | Retained commands + config persistence restore everything |
| Invalid value (target 35°, bad JSON, past deadline format) | – | Clipped or ignored; the previous schedule stands |
| Manual slider / "away" in HA | wins | `cmd/setpoint` alone clears the schedule until the next scheduled transition |

### Home Assistant guide

At every **scheduled** transition, publish the new setpoint **and** the next
scheduled target, in that order (setpoint first, then next_target; a lone
setpoint clears the schedule):

```yaml
automation:
  # Weekday rhythm: home 05:30 -> job 08:00 -> home 16:30 -> night 23:00
  - alias: "ET hemma 05:30"
    trigger: [{ platform: time, at: "05:30:00" }]
    action:
      - service: mqtt.publish
        data: { topic: "erik-tune/cmd/setpoint", payload: "23.0" }
      - service: mqtt.publish
        data:
          topic: "erik-tune/cmd/next_target"
          payload: '{"target_c": 19.0, "at": "08:00"}'

  - alias: "ET jobb 08:00"
    trigger: [{ platform: time, at: "08:00:00" }]
    condition: [{ condition: time, weekday: ["mon","tue","wed","thu","fri"] }]
    action:
      - service: mqtt.publish
        data: { topic: "erik-tune/cmd/setpoint", payload: "19.0" }
      - service: mqtt.publish
        data:
          topic: "erik-tune/cmd/next_target"
          payload: '{"target_c": 23.0, "at": "16:30"}'

  - alias: "ET natt 23:00"
    trigger: [{ platform: time, at: "23:00:00" }]
    action:
      - service: mqtt.publish
        data: { topic: "erik-tune/cmd/setpoint", payload: "19.0" }
      - service: mqtt.publish
        data:
          topic: "erik-tune/cmd/next_target"
          payload: '{"target_c": 23.0, "at": "05:30"}'
```

For **manual** changes (leaving for a weekend, coming home early) publish
only `cmd/setpoint` — the schedule clears, the house follows your value
until the next scheduled transition sends a new pair:

```yaml
script:
  et_borta:
    sequence:
      - service: mqtt.publish
        data: { topic: "erik-tune/cmd/setpoint", payload: "19.0" }   # no next_target
  et_hemma:
    sequence:
      - service: mqtt.publish
        data: { topic: "erik-tune/cmd/setpoint", payload: "23.0" }
```

The *Erik Tune Nästa mål* sensor (auto-discovered) shows the pending target
with `eta_s` (estimated recovery time) and `deadline_iso` as attributes —
useful for a dashboard card and for an alert when a fallback fires.

### Configuration (`auto`)

| Key | Default | Meaning |
|---|---|---|
| `next_target` | `null` | The active schedule (`{"target_c", "at"}` or `{"target_c", "deadline"}`); set via MQTT, persisted |
| `fallback_target_c` | 23.0 | Fail-warm setpoint when a one-shot deadline passes without a new target |
| `fallback_grace_s` | 7200 | Grace before the fallback fires |
| `prewarm_margin_s` | 900 | Safety margin on the recovery-time estimate |
| `k_upp` | see below | Heating rate (K/h) per wind-chill band |

`k_upp` is seeded from the 2026-12-01 setback test (heating fully off at
+4 °C outdoors: house cooled 0.32–0.37 K/h, recovery at 9–10 kW ≈ 0.7–1.0
K/h): `{"5": 0.7, "0": 0.6, "-5": 0.5, "-10": 0.4, "-15": 0.35, "-20":
0.3}`, interpolated between bands and clamped conservatively outside the
table (colder = slower = earlier start). These are estimates: adjust in
`data/config.json` as measured recovery data accumulates. Learning `k_upp`
from observed recoveries is a v0.24 candidate.

### Migration notes

- v0.23 includes all of v0.22 (bias learning frozen in shadow, 2 h settle
  freeze after every setpoint change — which is what makes scheduled
  transitions safe for the bias memory, flow-gated T1 network-fault guard,
  split tap-stop backup threshold).
- If you previously pushed the setpoint every minute from HA: stop. Send
  transitions only. The old per-minute ramp is superseded by optimal start.
- Nothing here controls the substation while Erik Tune runs in `shadow`
  mode: the schedule is dry-run, but the log lines (`schemabyte`,
  `FELSAKER FALLBACK`) show exactly what it *would* do.

## Quick start (Docker)

```bash
git clone https://github.com/Eswede/erik-tune.git
cd erik-tune
docker compose up -d --build
```

Open `http://<host>:8080`: the setup page guides you through MQTT broker,
position (city search) and topic roles. Configuration is stored in
`data/config.json`, samples in `data/samples.db`.

Verify the flow with a broker on the LAN:

```bash
mosquitto_sub -h <broker> -t 'erik-tune/#' -v
```

Within a minute you should see `heartbeat`, `inject/temp_c`, `influence/c` and
the weather JSON on `erik-tune/weather/now`.

### Home Assistant

Sensors appear automatically via MQTT discovery. Home assistant entities that
lack an MQTT topic (SMHI outdoor temperature, template sensors, radiator
thermostats) can be streamed onto the bus with one automation: see
[`examples/ha_stream_automation.yaml`](examples/ha_stream_automation.yaml).
For eco/schedule control of the setpoint from HA (v0.23), see
*Eco schedule & eco mode* above.

## Development

The regulation brain is pure functions (`compute_inject`, `auto_regulate`,
`apply_regulation`) so it can be tested without a broker, web server or
network (heavy frameworks are stubbed automatically):

```bash
python3 tests/test_regulator.py    # or: pytest tests -q
```

`static/` holds the PWA assets (manifest, service worker, icons, hero image)
served by the `/static/{file}` route (extension allow-list, no path
traversal). `tests/vendor/` carries pure-Python jinja2/markupsafe so the
tests run on a bare Python with no extra packages.

## Security notes

- The web UI has **no authentication**: keep it LAN-only, never port-forward.
  Use a VPN (e.g. Tailscale/WireGuard) for remote access.
- **CSRF guard (v0.24)**: POSTs and `GET /geo/set` whose `Origin`/`Referer`
  does not match the `Host` header are rejected with 403, so a web page from
  the internet cannot change your heating through a browser on the LAN.
  Behind a reverse proxy, forward the original `Host` header
  (nginx: `proxy_set_header Host $host;`, Caddy does this by default).
- The MQTT password is no longer echoed into the `/setup` page; leave the
  field empty to keep the stored password.
- `shadow` is the default mode. Nothing controls your heating until the
  downstream hardware (and you) say so.

## License

[MIT](LICENSE)
