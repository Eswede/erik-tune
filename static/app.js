/* Erik Tune v0.20 - tyst live-uppdatering av dashboarden.
 * Pollar /api/state var 15:e sekund och skriver om hero-värden och
 * statusrutor på plats: ingen sidomladdning, ingen blink, scrollen står kvar.
 * Registrerar även service workern (fungerar bara över HTTPS/localhost;
 * på HTTP i LAN misslyckas det tyst och gränssnittet kör som vanlig sida). */
(function () {
  'use strict';

  try {
    if ('serviceWorker' in navigator &&
        (location.protocol === 'https:' || ['localhost', '127.0.0.1']
          .indexOf(location.hostname) >= 0)) {
      navigator.serviceWorker.register('/static/sw.js').catch(function () {});
    }
  } catch (e) { /* ignoreera: SW är en förbättring, inget krav */ }

  function set(id, text) {
    var el = document.getElementById(id);
    if (el && text !== undefined && text !== null) el.textContent = text;
  }

  function tick() {
    fetch('/api/state', {cache: 'no-store'})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        set('v-ar', d.ar);
        set('v-ute', d.ute);
        set('v-inject', d.inject + ' \u00b0C');
        set('v-influence', d.influence + ' \u00b0C');
        var dot = document.getElementById('d-mqtt');
        if (dot) dot.className = 'dot ' + (d.mqtt_ok ? 'ok' : 'warn');
        // v0.26: ESP32-injektorns chip (granskningspunkt #5)
        var chip = document.getElementById('chip-esp32');
        if (chip && d.esp32) {
          var e = d.esp32, lbl = 'ESP32: -', cls = '';
          var age = (d.esp32_age_s !== null && d.esp32_age_s !== undefined)
                    ? d.esp32_age_s : null;
          if (age === null) { lbl = 'ESP32: -'; }
          else if (d.injector_stale) {
            lbl = 'ESP32: offline/stale' + (e.lwt ? ' (' + e.lwt + ')' : '');
            cls = 'warn';
          } else if (e.relay) {
            lbl = 'ESP32: P\u00c5 ' + Number(e.temp_applied_c).toFixed(1) +
                  ' \u00b0C' + (e.code !== undefined ? ' kod ' + e.code : '');
            cls = 'ok';
          } else {
            lbl = 'ESP32: AV (' + (e.reason || 'AV') + ')';
            cls = 'warn';
          }
          chip.textContent = lbl;
          chip.className = 'chip ' + cls;
        }
      })
      .catch(function () { /* nätverk borta: behåll gamla värden */ });
  }

  setInterval(tick, 15000);
  tick();
})();
