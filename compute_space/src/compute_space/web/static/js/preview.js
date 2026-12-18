// Demo preview of the onboarding states (/dashboard?preview=<state>). Switches states by URL, fakes setup
// submit, the welcome tour's dismiss, and deploy progress in the browser, and never sends a write.
(function () {
  var STATES = ['setup', 'deploying', 'ready', 'failed', 'none', 'dismissed'];
  var LABELS = {
    setup: 'Setup', deploying: 'Deploying', ready: 'Ready', failed: 'Failed', none: 'No seed', dismissed: 'Dismissed'
  };
  var me = document.currentScript || document.querySelector('script[data-preview]');
  var state = me.getAttribute('data-preview');
  var params = new URLSearchParams(location.search);
  var controls = params.get('controls') !== '0';
  // ?view=original shows PR #541's onboarding and UI instead (see web/preview.py); every link here keeps it.
  var view = params.get('view') === 'original' ? 'original' : 'new';

  function url(next, opts) {
    opts = opts || {};
    var q = new URLSearchParams({ preview: next });
    if (opts.controls === false || !controls) q.set('controls', '0');
    if (opts.auto) q.set('auto', '1');
    if ((opts.view || view) === 'original') q.set('view', 'original');
    return '/dashboard?' + q.toString();
  }

  // Nothing in preview mode writes: the dismiss POST and the setup POST are swallowed here.
  var realFetch = window.fetch;
  window.fetch = function (input, init) {
    var method = ((init && init.method) || 'GET').toUpperCase();
    if (typeof input === 'string' && input.indexOf('/api/') === 0 && method !== 'GET') {
      return Promise.resolve(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
    }
    return realFetch.apply(this, arguments);
  };

  // The dashboard poll would overwrite the mocked seed-app state with the real apps.
  var cfg = document.getElementById('page-config');
  if (cfg) cfg.textContent = '{"apiAppsUrl": null}';

  // What dashboard.js does on a poll: the tour (welcome.js) follows data-state without losing its step.
  function setSeedState(next) {
    var tour = document.getElementById('welcome');
    var pill = document.querySelector('.tour-seed, .welcome-app');
    if (!tour || !pill) return;
    var s = next === 'ready' ? 'running' : 'installing';
    pill.dataset.state = s;
    tour.dataset.state = s;
    var row = document.querySelector('.app-row[data-app-name="mealie"]');
    if (row) {
      row.dataset.status = next === 'ready' ? 'running' : 'building';
      var st = row.querySelector('.app-row__status');
      if (st) st.textContent = row.dataset.status;
    }
    state = next;
    markBar();
    try { history.replaceState(null, '', url(next)); } catch (e) {}
  }
  function simulateReady(delay) { setTimeout(function () { setSeedState('ready'); }, delay); }

  // Setup: the fields are inert boxes; submitting goes on to the deploying dashboard instead of posting.
  var form = document.getElementById('setup-form');
  if (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      e.stopImmediatePropagation();
      var btn = document.getElementById('submit-btn');
      btn.disabled = true;
      btn.textContent = 'Setting up\u2026';
      setTimeout(function () { location.href = url('deploying', { auto: true }); }, 900);
    }, true);
  }

  // The tour: dismissing it (welcome.js, its POST swallowed above) shows the dismissed dashboard.
  document.addEventListener('welcome:dismissed', function () {
    setTimeout(function () { location.href = url('dismissed'); }, 180);
  });
  // The original panel's Dismiss button.
  var dismiss = document.getElementById('welcome-dismiss');
  if (dismiss) dismiss.addEventListener('click', function () { location.href = url('dismissed'); });
  document.addEventListener('click', function (e) {
    var a = e.target.closest('a[href]');
    if (!a) return;
    // Links to other pages or apps would leave the preview; keep the preview's own links working.
    var href = a.getAttribute('href');
    if (a.target === '_blank' || (href.charAt(0) === '/' && href.indexOf('/dashboard?preview=') !== 0)) {
      e.preventDefault();
    }
  });
  document.querySelectorAll('.nav form').forEach(function (f) {
    f.addEventListener('submit', function (e) { e.preventDefault(); });
  });

  // Arriving from the setup submit, deploy finishes by itself.
  if (state === 'deploying' && params.get('auto') === '1') simulateReady(2500);

  // Floating switcher.
  var bar = document.createElement('div');
  bar.className = 'pv-bar';
  bar.setAttribute('aria-label', 'Preview states');
  var views = document.createElement('span');
  views.className = 'pv-view';
  views.setAttribute('role', 'group');
  views.setAttribute('aria-label', 'Onboarding view');
  [['original', 'Original'], ['new', 'New']].forEach(function (v) {
    var b = document.createElement('button');
    b.type = 'button'; b.textContent = v[1]; b.title = 'Press V';
    b.setAttribute('aria-pressed', v[0] === view ? 'true' : 'false');
    b.addEventListener('click', function () { if (v[0] !== view) location.href = url(state, { view: v[0] }); });
    views.appendChild(b);
  });
  bar.appendChild(views);
  var viewSep = document.createElement('span'); viewSep.className = 'pv-sep'; bar.appendChild(viewSep);
  STATES.forEach(function (s, i) {
    var b = document.createElement('button');
    b.type = 'button';
    b.textContent = LABELS[s];
    b.dataset.state = s;
    b.title = 'Press ' + (i + 1);
    b.addEventListener('click', function () { location.href = url(s); });
    bar.appendChild(b);
  });
  var sep = document.createElement('span'); sep.className = 'pv-sep'; bar.appendChild(sep);
  var sim = document.createElement('button');
  sim.type = 'button'; sim.textContent = 'Simulate \u2192 Ready';
  sim.addEventListener('click', function () { simulateReady(1200); });
  sim.hidden = state !== 'deploying';
  bar.appendChild(sim);
  var hide = document.createElement('button');
  hide.type = 'button'; hide.textContent = 'Hide'; hide.title = 'Press H';
  hide.addEventListener('click', function () { bar.hidden = true; });
  bar.appendChild(hide);
  document.body.appendChild(bar);
  bar.hidden = !controls;

  function markBar() {
    bar.querySelectorAll('button[data-state]').forEach(function (b) {
      b.setAttribute('aria-current', b.dataset.state === state ? 'true' : 'false');
    });
    sim.hidden = state !== 'deploying';
  }
  markBar();

  document.addEventListener('keydown', function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA')) return;
    if (e.key === 'h' || e.key === 'H') { bar.hidden = !bar.hidden; return; }
    if (e.key === 'v' || e.key === 'V') { location.href = url(state, { view: view === 'original' ? 'new' : 'original' }); return; }
    var n = parseInt(e.key, 10);
    if (n >= 1 && n <= STATES.length) location.href = url(STATES[n - 1]);
  });
})();
