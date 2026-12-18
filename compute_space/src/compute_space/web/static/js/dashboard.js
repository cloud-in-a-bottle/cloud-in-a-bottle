var config = JSON.parse(document.getElementById('page-config').textContent);

// ─── App List ───
//
// Keep the server-rendered status in sync. Apps can be opened during startup;
// their own URL shows a waiting page. Deleted apps stay hidden until reload.

function refreshApps() {
  if (!config.apiAppsUrl) return;
  fetch(config.apiAppsUrl)
    .then(function(r) { return r.json(); })
    .then(updateApps)
    .catch(function() {});
}

function updateApps(apps) {
  // /api/apps returns a list of {app_id, name, status, error_message}.
  var byId = {};
  apps.forEach(function(a) { byId[a.app_id] = a; });
  document.querySelectorAll('.app-row[data-app-id]').forEach(function(row) {
    var info = byId[row.getAttribute('data-app-id')];
    if (!info) {
      row.dataset.gone = '1';
      return;
    }
    delete row.dataset.gone;
    // The dot colour is driven off data-status in CSS, so this one assignment
    // both restyles the row and records the state for anything else reading it.
    row.dataset.status = info.status;
    var statusEl = row.querySelector('.app-row__status');
    if (statusEl) statusEl.textContent = info.status;
  });
  applyFilter();
  updateWelcome(byId);
}

// ─── Welcome tour ───
//
// The tour shows the apps the instance was provisioned with. Their state is rendered into data-state (see
// _components/welcome.html for the states); this keeps it current so "installing" turns into "ready" while
// the owner watches, and welcome.js follows. An app without a row yet (still cloning) keeps the state the
// server rendered.

var STATE_FOR_STATUS = {
  building: 'installing', starting: 'installing', running: 'running', error: 'failed',
  stopped: 'stopped', removing: 'stopped'
};

function updateWelcome(byId) {
  var panel = document.getElementById('welcome');
  if (!panel) return;
  var states = [];
  panel.querySelectorAll('.tour-seed').forEach(function (el) {
    var info = byId[el.getAttribute('data-app-id')];
    if (info && STATE_FOR_STATUS[info.status]) el.dataset.state = STATE_FOR_STATUS[info.status];
    states.push(el.dataset.state);
  });
  if (!states.length) return;
  var overall = states.indexOf('failed') !== -1 ? 'failed'
    : states.indexOf('installing') !== -1 ? 'installing'
    : states.indexOf('stopped') !== -1 ? 'stopped' : 'running';
  panel.dataset.state = overall;
}

// ─── Name filter ───

// Visibility has two independent inputs — whether the app still exists
// (data-gone, set by the poll loop) and whether it matches the filter — so
// both are resolved here rather than each writing `hidden` on its own.
function applyFilter() {
  var input = document.getElementById('app-filter');
  var term = input ? input.value.trim().toLowerCase() : '';
  var matches = 0;
  document.querySelectorAll('.app-row[data-app-name]').forEach(function(row) {
    var hit = !term || row.getAttribute('data-app-name').toLowerCase().indexOf(term) !== -1;
    row.hidden = !hit || row.dataset.gone === '1';
    if (!row.hidden) matches++;
  });
  document.querySelectorAll('.app-group').forEach(function(group) {
    group.hidden = !group.querySelector('.app-row:not([hidden])');
  });
  var empty = document.getElementById('no-matches');
  if (empty) empty.hidden = !term || matches > 0;
}

var filterInput = document.getElementById('app-filter');
if (filterInput) filterInput.addEventListener('input', applyFilter);

if (config.apiAppsUrl) {
  refreshApps();
  setInterval(refreshApps, 3000);
}
