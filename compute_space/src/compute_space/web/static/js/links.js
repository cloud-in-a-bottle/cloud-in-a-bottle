// ─── Linked instances ───

var LINKS_URL = '/api/links';

function linkRequest(method, path, body) {
  return fetch(LINKS_URL + path, {
    method: method,
    credentials: 'same-origin',
    headers: body ? {'Content-Type': 'application/json'} : {},
    body: body ? JSON.stringify(body) : undefined,
  }).then(function(response) {
    if (response.status === 204) return null;
    return readJsonResponse(response).then(function(res) {
      if (!res.ok) throw new Error(responseErrorMessage(res.data, 'Request failed'));
      return res.data;
    });
  });
}

function showLinkError(e) {
  dom.setMessage(document.getElementById('link-msg'), e.message, 'error');
}

function loadLinks() {
  return linkRequest('GET', '').then(renderLinks).catch(showLinkError);
}

function renderLinks(links) {
  document.getElementById('no-links').hidden = !!links.length;
  dom.replace(document.getElementById('links'), links.map(renderLink));
}

function providerChoice(link, p) {
  var grants = p.grants.map(formatGrant).join(', ');
  var checkbox = dom.el('input', {type: 'checkbox', dataset: {service: p.service_url, app: p.app_id},
                                  onchange: function() { saveLinkProviders(link, checkbox.closest('fieldset')); }});
  checkbox.checked = p.enabled;
  return dom.el('label', null, [
    checkbox, ' ' + p.app_name + ': ', dom.el('code', {text: p.service_url}), grants ? ' (' + grants + ')' : '',
    p.status === 'running' ? null : dom.muted(' ' + p.status, 'span'),
  ]);
}

function renderLink(link) {
  return dom.el('fieldset', {class: 'check-list check-list--column'}, [
    dom.el('legend', null, [
      dom.el('strong', {text: link.name}), ' ', dom.muted(link.base_url, 'span'), ' ',
      dom.el('button', {class: 'btn', type: 'button', text: 'Refresh', 'aria-label': 'Refresh ' + link.name,
                        onclick: function() { refreshLink(link); }}), ' ',
      dom.iconButton('trash', 'Remove link ' + link.name, function() { deleteLink(link); }),
    ]),
    link.error ? dom.message(link.error, 'error') : null,
    link.providers.length
      ? link.providers.map(function(p) { return providerChoice(link, p); })
      : dom.muted('The token has no access to any services.', 'span'),
  ]);
}

function createLink() {
  var btn = document.getElementById('link-btn');
  var tokenInput = document.getElementById('link-token');
  btn.disabled = true;
  dom.setMuted(document.getElementById('link-msg'), 'Connecting…');
  linkRequest('POST', '', {
    name: document.getElementById('link-name').value,
    url: document.getElementById('link-url').value,
    token: tokenInput.value,
  }).then(function() {
    tokenInput.value = '';
    dom.setMessage(document.getElementById('link-msg'), 'Linked. Tick the services apps here may use.', 'ok');
    return loadLinks();
  }).catch(showLinkError).finally(function() { btn.disabled = false; });
}

function saveLinkProviders(link, fieldset) {
  var enabled = Array.from(fieldset.querySelectorAll('input:checked')).map(function(el) {
    return {service_url: el.dataset.service, app_id: el.dataset.app};
  });
  linkRequest('PUT', '/' + link.link_id + '/providers', {enabled: enabled})
    .catch(function(e) { return loadLinks().then(function() { showLinkError(e); }); });
}

function refreshLink(link) {
  linkRequest('POST', '/' + link.link_id + '/refresh').then(loadLinks).catch(showLinkError);
}

function deleteLink(link) {
  if (!confirm('Remove the link to ' + link.name + '? Apps here lose access to its services.')) return;
  linkRequest('DELETE', '/' + link.link_id).then(loadLinks).catch(showLinkError);
}

renderLinks(JSON.parse(document.getElementById('settings-data').textContent).links);
