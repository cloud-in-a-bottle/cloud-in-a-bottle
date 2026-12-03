// Settings ▸ Services: let the owner choose the default provider app for each
// registered service. Backend: GET /api/services/v2 (providers, each carrying
// is_default), POST/DELETE /api/services/v2/defaults.

// Escape for both text and double-quoted attribute contexts (service_url and
// app_id are interpolated into data-service="…" / value="…").
function escServiceHtml(s) {
  return (s == null ? '' : String(s))
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Group provider rows by service_url, then collapse multiple versions of the
// same app into one option (defaults are keyed by app_id, not version).
function groupProviders(providers) {
  var byService = {};
  providers.forEach(function(p) {
    var svc = byService[p.service_url] || (byService[p.service_url] = {});
    var app = svc[p.app_id] || (svc[p.app_id] = {app_id: p.app_id, app_name: p.app_name, versions: []});
    if (p.service_version && app.versions.indexOf(p.service_version) === -1) {
      app.versions.push(p.service_version);
    }
  });
  return byService;
}

function renderServices(providers) {
  var el = document.getElementById('services-status');
  if (!el) return;

  var byService = groupProviders(providers);
  var defaultByService = {};
  providers.forEach(function(p) {
    if (p.is_default) defaultByService[p.service_url] = p.app_id;
  });

  el.removeAttribute('aria-busy');
  var serviceUrls = Object.keys(byService).sort();
  if (serviceUrls.length === 0) {
    el.innerHTML = '<p class="muted">No services are registered. Services appear here once an installed '
      + 'app declares one in its manifest.</p>';
    return;
  }

  var rows = '';
  serviceUrls.forEach(function(svc) {
    var apps = byService[svc];
    var current = defaultByService[svc] || '';
    var options = '<option value="">(no default — use highest version)</option>';
    Object.keys(apps).sort().forEach(function(appId) {
      var app = apps[appId];
      var label = app.app_name;
      if (app.versions.length) label += ' (' + app.versions.sort().join(', ') + ')';
      var selected = appId === current ? ' selected' : '';
      options += '<option value="' + escServiceHtml(appId) + '"' + selected + '>' + escServiceHtml(label) + '</option>';
    });
    rows += '<tr>'
      + '<td><code>' + escServiceHtml(svc) + '</code></td>'
      + '<td><select aria-label="Default provider for ' + escServiceHtml(svc)
      + '" data-service="' + escServiceHtml(svc) + '">' + options + '</select></td>'
      + '<td style="white-space:nowrap;">'
      + '<button class="btn btn--primary" onclick="saveDefaultProvider(this)">Save</button> '
      + '<span class="msg default-msg" role="status" hidden></span>'
      + '</td>'
      + '</tr>';
  });

  el.innerHTML = '<div class="table-scroll"><table>'
    + '<thead><tr><th>Service</th><th>Default provider</th><th></th></tr></thead>'
    + '<tbody>' + rows + '</tbody></table></div>';
}

function saveDefaultProvider(btn) {
  var row = btn.closest('tr');
  var select = row.querySelector('select[data-service]');
  var msg = row.querySelector('.default-msg');
  var serviceUrl = select.getAttribute('data-service');
  var appId = select.value;
  btn.disabled = true;
  dom.setMuted(msg, 'Saving\u2026');

  var request = appId
    ? fetch('/api/services/v2/defaults', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({service_url: serviceUrl, app_id: appId}),
      })
    : fetch('/api/services/v2/defaults', {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({service_url: serviceUrl}),
      });

  request
    .then(function(r) {
      if (!r.ok) return r.text().then(function(t) { throw new Error(t || ('HTTP ' + r.status)); });
      dom.setMessage(msg, 'Saved.', 'ok');
      setTimeout(function() { dom.hideMessage(msg); }, 2000);
    })
    .catch(function(e) { dom.setMessage(msg, 'Failed: ' + e.message, 'error'); })
    .finally(function() { btn.disabled = false; });
}

function loadServices() {
  var el = document.getElementById('services-status');
  fetch('/api/services/v2', {credentials: 'same-origin'})
    .then(function(r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    })
    .then(renderServices)
    .catch(function(err) {
      if (el) el.removeAttribute('aria-busy');
      if (el) dom.replace(el, dom.notice([dom.el('strong', {text: 'Services unavailable.'}), ' ', String(err)], 'error'));
    });
}

loadServices();
