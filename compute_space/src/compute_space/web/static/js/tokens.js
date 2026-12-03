// ─── API Tokens ───

var TOKENS_URL = '/api/tokens';

function deleteTokenButton(t) {
  return dom.iconButton('trash', 'Delete token ' + t.name, function() { deleteToken(t.id); });
}

function loadTokens() {
  fetch(TOKENS_URL, {credentials: 'same-origin'})
    .then(function(r) { return r.json(); })
    .then(function(tokens) {
      var tbody = document.getElementById('tokens-body');
      var wrap = document.getElementById('tokens-table-wrap');
      var noTokens = document.getElementById('no-tokens');
      wrap.removeAttribute('aria-busy');
      if (!tokens.length) { wrap.hidden = true; noTokens.hidden = false; return; }
      wrap.hidden = false;
      noTokens.hidden = true;
      dom.replace(tbody, tokens.map(function(t) {
        return dom.el('tr', {class: t.expired ? 'is-expired' : null}, [
          dom.el('td', {text: t.name}),
          dom.el('td', {text: t.created_at}),
          dom.el('td', null, t.expires_at
            ? (t.expired
                ? dom.el('span', {class: 'msg msg--error', text: 'Expired', title: t.expires_at})
                : t.expires_at)
            : dom.el('span', {class: 'muted', text: 'Never'})),
          dom.el('td', {class: 'col-actions'}, deleteTokenButton(t)),
        ]);
      }));
    })
    .catch(function() {
      var wrap = document.getElementById('tokens-table-wrap');
      if (!wrap.hasAttribute('aria-busy')) return;
      wrap.removeAttribute('aria-busy');
      dom.replace(document.getElementById('tokens-body'), dom.el('tr', null,
        dom.el('td', {colspan: 4, class: 'msg msg--error', text: 'Could not load tokens. Reload the page to retry.'})));
    });
}

function createToken() {
  var body = {name: document.getElementById('token-name').value};
  if (document.getElementById('token-no-expiry').checked) {
    body.expiry_hours = 'never';
  } else {
    body.expiry_hours = document.getElementById('token-expiry').value;
  }
  fetch(TOKENS_URL, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  })
    .then(readJsonResponse)
    .then(function(res) {
      if (!res.ok) { alert(responseErrorMessage(res.data, 'Failed to create token')); return; }
      var data = res.data;
      document.getElementById('token-value').textContent = data.token;
      document.getElementById('token-created').hidden = false;
      document.getElementById('token-name').value = '';
      loadTokens();
    });
}

function deleteToken(id) {
  if (!confirm('Delete this token? Any agents using it will lose access.')) return;
  fetch(TOKENS_URL + '/' + id, {method: 'DELETE', credentials: 'same-origin'})
    .then(function() { loadTokens(); });
}

loadTokens();
document.getElementById('token-name').value = 'token-' + Math.random().toString(36).slice(2, 8);
