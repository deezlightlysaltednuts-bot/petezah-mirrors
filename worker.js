if (navigator.userAgent.includes('Firefox')) {
  Object.defineProperty(globalThis, 'crossOriginIsolated', {
    value: true,
    writable: false
  });
}

var _p = ['/q', '9vx/'].join('');
var _f = ['sj', '.all', '.js'].join('');
try {
  importScripts(_p + _f);
} catch (e) {}

var _lw = ['$', 'volt', 'edge', 'Load', 'Worker'].join('');
var _sw = ['Volt', 'edge', 'Service', 'Worker'].join('');
var _hook = self[_lw];
if (!_hook) {
  /* engine missing */
} else {
  var _setup = _hook();
  var worker_engine = new _setup[_sw]();

  async function handle_ev(event) {
    try {
      await worker_engine.loadConfig();
      if (worker_engine.route(event)) {
        return await worker_engine.fetch(event);
      }
    } catch (err) {}
    return fetch(event.request);
  }

  self.addEventListener('fetch', function (ev) {
    try {
      var u = new URL(ev.request.url);
      if (u.origin === self.location.origin) {
        var p = u.pathname;
        // Let games, first-party CDN relay, static assets, and UI bypass the SW completely so iPad WebKit never stalls or hits IDB per-chunk
        if (
          p.indexOf('/api/') === 0 ||
          p.indexOf('/games/') === 0 ||
          p.indexOf('/storage/') === 0 ||
          p.indexOf('/assets/') === 0 ||
          p.indexOf('/firefox-wasm/') === 0 ||
          p.indexOf('/vendor/') === 0 ||
          p.indexOf('/fx/') === 0 ||
          p === '/' ||
          p === '/index.html'
        ) {
          return;
        }
      } else {
        return;
      }
    } catch (e) {
      return;
    }
    ev.respondWith(handle_ev(ev));
  });
}
