// ─── Guests and invites ───

var INVITES_URL = '/api/invites';
var GUESTS_URL = '/api/guests';

function renderInvites(invites) {
  document.getElementById('invites-table-wrap').hidden = !invites.length;
  dom.replace(document.getElementById('invites-body'), invites.map(function(inv) {
    return dom.el('tr', {class: inv.expired ? 'is-expired' : null}, [
      dom.el('td', {text: inv.name}),
      dom.el('td', {text: inv.apps.join(', ')}),
      dom.el('td', null, inv.expired
        ? dom.el('span', {class: 'msg msg--error', text: 'Expired'})
        : new Date(inv.expires_at).toLocaleString()),
      dom.el('td', {class: 'col-actions'},
        dom.iconButton('trash', 'Delete invite ' + inv.name, function() { deleteInvite(inv); })),
    ]);
  }));
}

function renderGuests(guests) {
  document.getElementById('guests-table-wrap').hidden = !guests.length;
  document.getElementById('no-guests').hidden = !!guests.length;
  dom.replace(document.getElementById('guests-body'), guests.map(function(g) {
    return dom.el('tr', null, [
      dom.el('td', {text: g.username}),
      dom.el('td', null, g.apps.length ? g.apps.join(', ') : dom.muted('None', 'span')),
      dom.el('td', {text: g.created_at}),
      dom.el('td', {class: 'col-actions'},
        dom.iconButton('trash', 'Delete guest ' + g.username, function() { deleteGuest(g); })),
    ]);
  }));
}

function loadGuests() {
  fetch(INVITES_URL, {credentials: 'same-origin'}).then(function(r) { return r.json(); }).then(renderInvites);
  fetch(GUESTS_URL, {credentials: 'same-origin'}).then(function(r) { return r.json(); }).then(renderGuests);
}

function createInvite() {
  var appIds = Array.prototype.map.call(
    document.querySelectorAll('input[name="invite-app"]:checked'), function(el) { return el.value; });
  fetch(INVITES_URL, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name: document.getElementById('invite-name').value,
      app_ids: appIds,
      expiry_hours: parseFloat(document.getElementById('invite-expiry').value),
    }),
  })
    .then(readJsonResponse)
    .then(function(res) {
      if (!res.ok) { alert(responseErrorMessage(res.data, 'Failed to create invite')); return; }
      document.getElementById('invite-url').textContent = res.data.url;
      document.getElementById('invite-created').hidden = false;
      document.getElementById('invite-name').value = '';
      loadGuests();
    });
}

function deleteInvite(inv) {
  if (!confirm('Delete the invite ' + inv.name + '? Its link stops working.')) return;
  fetch(INVITES_URL + '/' + inv.id, {method: 'DELETE', credentials: 'same-origin'}).then(loadGuests);
}

function deleteGuest(g) {
  if (!confirm('Delete guest ' + g.username + '? They lose access to every app.')) return;
  fetch(GUESTS_URL + '/' + g.user_id, {method: 'DELETE', credentials: 'same-origin'}).then(loadGuests);
}

loadGuests();
