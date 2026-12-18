// Demo preview of the onboarding states (/dashboard?preview=<state>). Switches states by URL, fakes the
// hosted-spaces steps, setup submit, the welcome tour's dismiss, open and retry, and deploy progress in the
// browser, and never sends a write.
(function () {
  var STATES = ['signup', 'configure', 'provisioning', 'setup', 'deploying', 'ready', 'failed', 'none', 'dismissed'];
  var LABELS = {
    signup: 'Sign up', configure: 'Configure', provisioning: 'Provisioning', setup: 'Setup',
    deploying: 'Deploying', ready: 'Ready', failed: 'Failed', none: 'No seed', dismissed: 'Dismissed'
  };
  var me = document.currentScript || document.querySelector('script[data-preview]');
  var state = me.getAttribute('data-preview');
  var params = new URLSearchParams(location.search);
  var controls = params.get('controls') !== '0';

  function url(next, opts) {
    opts = opts || {};
    var q = new URLSearchParams({ preview: next });
    if (opts.controls === false || !controls) q.set('controls', '0');
    if (opts.auto) q.set('auto', '1');
    if (opts.play) q.set('play', '1');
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
    var pill = document.querySelector('.tour-seed');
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

  // Hosted-spaces steps: a form's submit, or the "Open your space" link, moves to the next state.
  document.querySelectorAll('form[data-next]').forEach(function (f) {
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      location.href = url(f.dataset.next, { play: flowing() === state });
    });
  });
  document.querySelectorAll('a[data-next]').forEach(function (a) {
    a.addEventListener('click', function (e) {
      e.preventDefault();
      location.href = url(a.dataset.next, { play: flowing() === 'provisioning' });
    });
  });
  // Provisioning finishes after a few seconds, as the real page reloads into "Finish setup".
  function finishProvisioning() {
    document.getElementById('provisioning-panel').hidden = true;
    document.getElementById('stop-provisioning').hidden = true;
    document.getElementById('finish-setup').hidden = false;
    document.getElementById('space-details').hidden = false;
    document.getElementById('delete-space').hidden = false;
    document.getElementById('running-badge').hidden = false;
  }
  if (state === 'provisioning') {
    setTimeout(function () {
      finishProvisioning();
      if (flowing() === 'provisioning') {
        flow('setup');
        setTimeout(function () { location.href = url('setup', { play: true }); }, 2500);
      }
    }, params.get('play') === '1' || flowing() === 'provisioning' ? 4000 : 5000);
  }

  // Setup: the fields are inert boxes; submitting goes on to the deploying dashboard instead of posting.
  var form = document.getElementById('setup-form');
  function fillPasswords() {
    document.getElementById('password').textContent = '\u2022'.repeat(12);
    document.getElementById('confirm-password').textContent = '\u2022'.repeat(12);
  }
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

  // The tour: dismissing it (welcome.js, its POST swallowed above) shows the dismissed dashboard. "Retry
  // install" goes back to installing in place.
  document.addEventListener('welcome:dismissed', function () {
    setTimeout(function () { location.href = url('dismissed'); }, 180);
  });
  document.addEventListener('click', function (e) {
    var a = e.target.closest('a[href]');
    if (!a || a.hasAttribute('data-next')) return;
    if (a.getAttribute('data-tour') === 'retry') setSeedState('deploying');
    // Links to other pages or apps would leave the preview; keep the preview's own links working.
    var href = a.getAttribute('href');
    if (a.target === '_blank' || (href.charAt(0) === '/' && href.indexOf('/dashboard?preview=') !== 0)) {
      e.preventDefault();
    }
  });
  document.querySelectorAll('.nav form, #stop-provisioning form, #delete-space form').forEach(function (f) {
    f.addEventListener('submit', function (e) { e.preventDefault(); });
  });

  // Auto-play walks the tour's cards; a demo that is only watching deploy finishes sooner.
  var touring = state === 'deploying' && params.get('auto') === '1' && flowing() === 'deploying';
  if (state === 'deploying' && params.get('auto') === '1') simulateReady(touring ? 4200 : 2500);
  function tourTo(i, delay) {
    setTimeout(function () { if (window.welcomeTour) window.welcomeTour.go(i); }, delay);
  }

  // Floating switcher.
  var bar = document.createElement('div');
  bar.className = 'pv-bar';
  bar.setAttribute('aria-label', 'Preview states');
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
  var play = document.createElement('button');
  play.type = 'button'; play.className = 'pv-auto'; play.textContent = '\u25b6 Auto-play flow';
  play.title = 'Sign up \u2192 configure \u2192 provisioning \u2192 setup \u2192 deploying \u2192 ready \u2192 failed \u2192 no seed \u2192 dismissed';
  play.addEventListener('click', function () {
    if (state !== 'signup') { location.href = url('signup', { play: true }); return; }
    startFlow();
  });
  bar.appendChild(play);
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

  // Auto-play: signup -> configure -> provisioning -> setup fills itself in and submits,
  // deploying becomes ready, then failed, no seed and dismissed.
  function flow(step) { try { sessionStorage.setItem('pv-flow', step); } catch (e) {} }
  function flowing() { try { return sessionStorage.getItem('pv-flow'); } catch (e) { return null; } }
  function startFlow() {
    flow('signup');
    var email = document.getElementById('email');
    email.textContent = 'sam@example.com';
    email.classList.remove('placeholder');
    setTimeout(function () { flow('configure'); location.href = url('configure', { play: true }); }, 1400);
  }
  if (state === 'signup' && params.get('play') === '1') startFlow();
  if (state === 'configure' && (params.get('play') === '1' || flowing() === 'configure')) {
    setTimeout(function () { flow('provisioning'); location.href = url('provisioning', { play: true }); }, 2600);
  }
  if (state === 'provisioning' && params.get('play') === '1') flow('provisioning');
  if (state === 'setup' && (params.get('play') === '1' || flowing() === 'setup')) {
    setTimeout(function () {
      fillPasswords();
      flow('deploying');
      form.requestSubmit();
    }, 2200);
  }
  // Deploying: welcome, then Mealie's card while it turns ready (above), the catalog, "+ New", the default
  // apps and the last card, on Mealie's row.
  if (touring) {
    flow('ready');
    tourTo(1, 2200);
    tourTo(2, 6400);
    tourTo(3, 8800);
    tourTo(4, 11000);
    tourTo(5, 13200);
    // Then on through the rest of the pill, left to right: ready -> failed -> none -> dismissed.
    setTimeout(function () { if (state === 'ready') location.href = url('failed', { play: true }); }, 16000);
  }

  if (state === 'failed' && params.get('play') === '1') {
    setTimeout(function () { location.href = url('none', { play: true }); }, 3500);
  }
  if (state === 'none' && params.get('play') === '1') {
    tourTo(1, 2200);
    tourTo(2, 4600);
    tourTo(3, 7000);
    setTimeout(function () { location.href = url('dismissed'); }, 9600);
  }

  document.addEventListener('keydown', function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA')) return;
    if (e.key === 'h' || e.key === 'H') { bar.hidden = !bar.hidden; return; }
    var n = parseInt(e.key, 10);
    if (n >= 1 && n <= STATES.length) location.href = url(STATES[n - 1]);
  });
})();
