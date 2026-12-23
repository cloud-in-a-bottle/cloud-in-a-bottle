// ─── API Tokens ───

var TOKENS_URL = '/api/tokens';
var SCOPED_TOKENS_URL = '/api/scoped-tokens';

function formatGrant(grant) {
  return typeof grant === 'string' ? grant : JSON.stringify(grant);
}

// A grant is JSON (an object or list) or plain text.
function parseGrant(text) {
  try {
    var parsed = JSON.parse(text);
    if (parsed && typeof parsed === 'object') return parsed;
  } catch (e) { /* plain text */ }
  return text;
}

function scopedTokenAccess(t) {
  var lines = t.services.map(function(url) {
    var held = t.grants.filter(function(g) { return g.service_url === url; }).map(function(g) {
      return formatGrant(g.grant);
    });
    return dom.el('div', null, [dom.el('code', {text: url}), held.length ? ' (' + held.join(', ') + ')' : ' (no grants)']);
  });
  if (t.apps.length) lines.push(dom.el('div', {text: 'Opens as you: ' + t.apps.join(', ')}));
  return lines;
}

function tokenRow(t, access, onDelete) {
  return dom.el('tr', {class: t.expired ? 'is-expired' : null}, [
    dom.el('td', {text: t.name}),
    dom.el('td', null, access),
    dom.el('td', {text: t.created_at}),
    dom.el('td', null, t.expires_at
      ? (t.expired
          ? dom.el('span', {class: 'msg msg--error', text: 'Expired', title: t.expires_at})
          : t.expires_at)
      : dom.el('span', {class: 'muted', text: 'Never'})),
    dom.el('td', {class: 'col-actions'}, dom.iconButton('trash', 'Delete token ' + t.name, onDelete)),
  ]);
}

function renderTokens(tokens, scopedTokens) {
  var none = !tokens.length && !scopedTokens.length;
  document.getElementById('tokens-table-wrap').hidden = none;
  document.getElementById('no-tokens').hidden = !none;
  dom.replace(document.getElementById('tokens-body'), scopedTokens.map(function(t) {
    return tokenRow(t, scopedTokenAccess(t), function() { deleteToken(SCOPED_TOKENS_URL + '/' + t.token_id); });
  }).concat(tokens.map(function(t) {
    return tokenRow(t, 'Full access', function() { deleteToken(TOKENS_URL + '/' + t.id); });
  })));
}

function loadTokens() {
  return Promise.all([TOKENS_URL, SCOPED_TOKENS_URL].map(function(url) {
    return fetch(url, {credentials: 'same-origin'}).then(function(r) { return r.json(); });
  })).then(function(lists) { renderTokens(lists[0], lists[1]); });
}

// One checkbox per service here. Ticking it shows the grants already in use for it, and a box for any other.
function renderServiceChoices(providers, knownGrants) {
  var urls = providers.filter(function(p) { return !p.linked_instance; }).map(function(p) { return p.service_url; });
  urls = urls.filter(function(url, i) { return urls.indexOf(url) === i; }).sort();
  dom.replace(document.getElementById('token-services'), dom.el('fieldset', {class: 'check-list check-list--column'}, [
    dom.el('legend', {class: 'hint', text: 'Services to call'}),
    urls.length ? urls.map(function(url) { return serviceChoice(url, knownGrants); })
      : dom.muted('No services are registered.', 'span'),
  ]));
}

function serviceChoice(url, knownGrants) {
  var grants = knownGrants.filter(function(g) { return g.service_url === url; });
  var details = dom.el('div', {class: 'check-list', hidden: true}, [
    grants.map(function(g) {
      return dom.el('label', null, [
        dom.el('input', {type: 'checkbox', name: 'token-grant', value: formatGrant(g.grant)}), ' ',
        dom.el('code', {text: formatGrant(g.grant)}),
      ]);
    }),
    dom.el('input', {type: 'text', name: 'token-other-grant', placeholder: 'Other grant (text or JSON)',
                     'aria-label': 'Other grant for ' + url}),
  ]);
  var checkbox = dom.el('input', {type: 'checkbox', name: 'token-service', value: url,
                                  onchange: function() { details.hidden = !checkbox.checked; }});
  return dom.el('div', {class: 'token-service'}, [
    dom.el('label', null, [checkbox, ' ', dom.el('code', {text: url})]),
    details,
  ]);
}

function chosenServices() {
  return Array.from(document.querySelectorAll('.token-service')).filter(function(node) {
    return node.querySelector('[name="token-service"]').checked;
  }).map(function(node) {
    var grants = Array.from(node.querySelectorAll('[name="token-grant"]:checked')).map(function(el) { return el.value; });
    var other = node.querySelector('[name="token-other-grant"]').value.trim();
    if (other) grants.push(other);
    return {service_url: node.querySelector('[name="token-service"]').value, grants: grants.map(parseGrant)};
  });
}

function createToken() {
  var limited = document.getElementById('token-access').value === 'limited';
  var expiry = document.getElementById('token-no-expiry').checked ? null : document.getElementById('token-expiry').value;
  var name = document.getElementById('token-name').value;
  var body = limited
    ? {
        name: name,
        services: chosenServices(),
        app_ids: Array.from(document.querySelectorAll('[name="token-app"]:checked')).map(function(el) { return el.value; }),
        expiry_hours: expiry === null ? null : parseFloat(expiry),
      }
    : {name: name, expiry_hours: expiry === null ? 'never' : expiry};
  fetch(limited ? SCOPED_TOKENS_URL : TOKENS_URL, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
    .then(readJsonResponse)
    .then(function(res) {
      if (!res.ok) { alert(responseErrorMessage(res.data, 'Failed to create token')); return; }
      document.getElementById('token-value').textContent = res.data.token;
      document.getElementById('token-created').hidden = false;
      document.getElementById('token-name').value = '';
      loadTokens();
    });
}

function deleteToken(url) {
  if (!confirm('Delete this token? Any agents using it will lose access.')) return;
  fetch(url, {method: 'DELETE', credentials: 'same-origin'}).then(loadTokens);
}

(function() {
  var data = JSON.parse(document.getElementById('settings-data').textContent);
  renderTokens(data.tokens, data.scoped_tokens);
  renderServiceChoices(data.services, data.known_grants);
  document.getElementById('token-name').value = 'token-' + Math.random().toString(36).slice(2, 8);
})();
