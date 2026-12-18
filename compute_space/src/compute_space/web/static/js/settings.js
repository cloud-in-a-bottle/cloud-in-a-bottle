let pageHidden = false;
window.addEventListener('pagehide', () => { pageHidden = true; });

function showError(msg) {
  // Deferred: navigating away aborts in-flight fetches, whose catch handlers
  // would otherwise flash this banner during page teardown. Timers don't run
  // once the page is gone, and pageHidden covers the bfcache edge.
  setTimeout(() => {
    if (pageHidden) return;
    dom.setMessage(document.getElementById('error'), msg, 'error');
  }, 100);
}
function clearError() { dom.hideMessage(document.getElementById('error')); }

function updateButton(label, onclick, variant) {
  return dom.el('button', {class: 'btn' + (variant ? ' btn--' + variant : ''), type: 'button', onclick: onclick, text: label});
}

// Paint the update status: a message (grey when it has no tone), optional error output under it, and a row of
// buttons.
function renderUpdateStatus(text, tone, detail, buttons) {
  dom.replace(document.getElementById('update-status'), [
    tone ? dom.message(text, tone) : dom.muted(text),
    detail ? dom.notice(detail, 'error') : null,
    buttons && buttons.length ? dom.el('div', {class: 'actions'}, buttons) : null,
  ]);
}

// Returns the fetched update state ({state, error}) so callers like setRemote
// can react to it, or null when the check itself failed.
async function checkForUpdates() {
  clearError();
  // Keeps the button row the result will have, so the panel holds its height while the check runs.
  const pending = updateButton('Check again');
  pending.disabled = true;
  renderUpdateStatus('Checking for updates\u2026', null, null, [pending]);

  try {
    const resp = await fetch('/api/settings/update');
    if (!resp.ok) {
      const err = await resp.json();
      const detail = responseErrorMessage(err, '');
      renderUpdateStatus('Repo is in an invalid state for updating (no .git perhaps?)', 'error', detail,
        [updateButton('Retry', checkForUpdates)]);
      return null;
    }
    const data = await resp.json();

    const checkAgain = () => updateButton('Check again', checkForUpdates);

    if (data.state === 'UP_TO_DATE') {
      renderUpdateStatus('Up to date.', 'ok', null, [checkAgain()]);
    } else if (data.state === 'UPDATE_AVAILABLE') {
      renderUpdateStatus('Updates available.', null, data.error,
        [updateButton('Update & restart', applyUpdate, 'primary'), checkAgain()]);
    } else if (data.state === 'ERROR') {
      renderUpdateStatus('Update check failed.', 'error', data.error || 'Unknown error', [checkAgain()]);
    }
    return data;
  } catch (e) {
    showError('Failed to check for updates: ' + e.message);
    dom.replace(document.getElementById('update-status'),
      dom.el('div', {class: 'actions'}, updateButton('Retry', checkForUpdates)));
    return null;
  }
}

async function applyUpdate() {
  clearError();
  renderUpdateStatus('Starting update\u2026');

  let token;
  try {
    // Kicks off the update in the background and returns a token that lets the
    // dedicated /updating page recognize this tab and stream live progress from
    // the detached updater across the (brief) compute_space restart.
    const resp = await fetch('/api/settings/update', {method: 'POST'});
    if (!resp.ok) {
      const err = await resp.json();
      renderUpdateStatus(responseErrorMessage(err, ''), 'error', null, [updateButton('Retry', checkForUpdates)]);
      return;
    }
    const data = await resp.json();
    token = data.token;
  } catch (e) {
    renderUpdateStatus('Update failed: ' + e.message, 'error', null, [updateButton('Retry', checkForUpdates)]);
    return;
  }

  // Navigate to the dedicated update page. It renders live progress and, once
  // the new instance is back, reloads into the dashboard. Carrying the token in
  // the URL is what lets the detached updater show *this* owner the logs.
  window.location.href = '/updating?token=' + encodeURIComponent(token || '');
}

function showRestartOverlay() {
  document.getElementById('restart-overlay').hidden = false;
  document.getElementById('update-status').hidden = true;
  document.getElementById('restart-status').innerHTML = '<strong>Waiting for shutdown&hellip;</strong>';
  pollShutdown();
}

function pollShutdown() {
  setTimeout(async () => {
    try {
      const resp = await fetch('/health', {signal: AbortSignal.timeout(3000)});
      if (resp.ok) { pollShutdown(); return; }
    } catch (e) { /* server is down — move to next phase */ }
    document.getElementById('restart-status').innerHTML = '<strong>Service stopped, waiting for restart&hellip;</strong>';
    pollRestart();
  }, 1000);
}

function pollRestart() {
  setTimeout(async () => {
    try {
      const resp = await fetch('/health', {signal: AbortSignal.timeout(3000)});
      if (resp.ok) { window.location.reload(); return; }
    } catch (e) { /* still down */ }
    pollRestart();
  }, 2500);
}

let savedRemote = '';
// Update channel of the saved remote ('tags', 'branch' or 'pinned'), null until loaded.
let savedChannel = null;
// Whether the owner opted in to release candidates, null until loaded.
let savedPrereleases = null;
let savedPrereleasesError = null;
// The saved auto-update settings, null until loaded.
let autoUpdate = null;
// The saved app auto-update setting and last run, null until loaded.
let appAutoUpdate = null;

const REMOTE_SCHEMES = ['http:', 'https:', 'ssh:', 'git:', 'file:'];

// Mirrors parse_remote in openhost_system_agent/update.py: <url> follows tags, <url>#branch follows a branch, and
// <url>@ref pins a tag or commit. Returns {channel, ref} or {error}.
function parseRemote(spec) {
  spec = spec.trim();
  if (/\s/.test(spec)) return {error: 'The remote must not contain spaces.'};
  let parsed = null;
  try { parsed = new URL(spec); } catch (e) { /* no scheme; retried with https below */ }
  if (!parsed || !REMOTE_SCHEMES.includes(parsed.protocol)) {
    try { parsed = new URL('https://' + spec); } catch (e) { return {error: 'Not a valid URL.'}; }
  }
  const branch = parsed.hash.slice(1);
  if (spec.includes('#') && !branch) return {error: "Missing branch name after '#'."};
  if (branch.includes('#')) return {error: "Only one '#branch' is allowed."};
  const at = parsed.pathname.split('@');
  if (at.length > 2) return {error: "Only one '@ref' is allowed."};
  const ref = at.length === 2 ? at[1] : null;
  if (ref === '') return {error: "Missing tag or commit after '@'."};
  if (branch && ref) return {error: "Use either '#branch' or '@ref', not both."};
  if (branch) return {channel: 'branch', ref: decodeRef(branch)};
  if (ref) return {channel: 'pinned', ref: decodeRef(ref)};
  return {channel: 'tags', ref: null};
}

function decodeRef(ref) {
  try { return decodeURIComponent(ref); } catch (e) { return ref; }
}

function remoteSpec(info) {
  const url = info.url || '';
  // On the tags channel info.ref is just the current tag, shown elsewhere; appending it here would make re-saving
  // silently pin the host to that tag.
  if (!url || info.channel === 'tags') return url;
  return url + (info.channel === 'branch' ? '#' : '@') + info.ref;
}

// True when saving `parsed` would move auto-updates from running to paused.
function pausesAutoUpdate(parsed) {
  return !parsed.error && parsed.channel !== 'tags' && savedChannel === 'tags'
    && autoUpdate !== null && autoUpdate.enabled;
}

function renderRemoteChannel() {
  const input = document.getElementById('remote-url');
  const btn = document.getElementById('set-remote-btn');
  const channel = document.getElementById('remote-channel');
  const warning = document.getElementById('remote-channel-warning');
  const value = input.value.trim();
  if (!value) {
    dom.hideMessage(channel);
    warning.hidden = true;
    btn.disabled = true;
    return;
  }
  const parsed = parseRemote(value);
  if (parsed.error) {
    dom.setMessage(channel, parsed.error, 'error');
  } else if (parsed.channel === 'tags') {
    dom.setMessage(channel, 'Updating will fetch the latest tagged release.');
  } else if (parsed.channel === 'branch') {
    dom.setMessage(channel, 'Updating will fetch the latest commit on the ' + parsed.ref + ' branch.');
  } else {
    dom.setMessage(channel, 'Pinned to ' + parsed.ref + '; will not update.');
  }
  warning.hidden = !pausesAutoUpdate(parsed);
  btn.disabled = Boolean(parsed.error) || value === savedRemote;
}

async function loadRemote() {
  const input = document.getElementById('remote-url');
  try {
    const resp = await fetch('/api/settings/get-remote');
    if (!resp.ok) throw new Error('failed to load remote');
    const data = await resp.json();
    savedRemote = remoteSpec(data);
    savedChannel = data.channel;
    savedPrereleases = data.prereleases;
    savedPrereleasesError = data.prereleases_error || null;
    input.value = savedRemote;
    input.placeholder = 'https://github.com/user/repo';
    input.disabled = false;
    input.addEventListener('input', renderRemoteChannel);
    renderRemoteChannel();
    renderPrereleases();
    renderAutoUpdate();
  } catch (e) {
    input.placeholder = '';
    dom.hideMessage(document.getElementById('remote-channel'));
    document.getElementById('prereleases-field').hidden = true;
    const msg = document.getElementById('remote-msg');
    dom.setMessage(msg, 'Failed to load current remote. Reload the page to retry.', 'error');
  }
}

async function setRemote() {
  clearError();
  const input = document.getElementById('remote-url');
  const btn = document.getElementById('set-remote-btn');
  const msg = document.getElementById('remote-msg');
  const url = input.value.trim();
  if (!url) return;
  const parsed = parseRemote(url);
  if (parsed.error) return;
  if (pausesAutoUpdate(parsed) && !confirm(
    'This will pause automatic updates, because they only run when following tagged releases. Save anyway?')) {
    return;
  }

  btn.disabled = true;
  dom.hideMessage(msg);

  try {
    const resp = await fetch('/api/settings/set-remote', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url}),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to set remote'));
    }
    // Re-baseline from the normalized RemoteInfo so the button stays greyed
    // out until the operator edits again.
    const saved = await resp.json();
    savedRemote = remoteSpec(saved);
    savedChannel = saved.channel;
    savedPrereleases = saved.prereleases;
    savedPrereleasesError = saved.prereleases_error || null;
    input.value = savedRemote;
    renderRemoteChannel();
    renderPrereleases();
    renderAutoUpdate();
    dom.setMessage(msg, 'Remote saved.', 'ok');
    // set-remote only records the pin; moving to it is the update walk's job
    // (checkout+migrate+install+restart, in order). Kick the walk off now when
    // the pin resolves to different code than HEAD — but not on a dirty tree
    // (surfaced as UPDATE_AVAILABLE with a notice), which the walk refuses.
    const status = await checkForUpdates();
    if (status && status.state === 'UPDATE_AVAILABLE' && !status.error) {
      await applyUpdate();
    }
  } catch (e) {
    dom.setMessage(msg, e.message, 'error');
    btn.disabled = false;
  }
}

// Release candidates are only walked on the tags channel, so the option is hidden on a branch or pin.
function renderPrereleases() {
  if (savedChannel === null) return;
  document.getElementById('prereleases-field').hidden = savedChannel !== 'tags';
  document.getElementById('prereleases-enabled').checked = savedPrereleases;
  document.getElementById('prereleases-enabled').disabled = false;
  document.getElementById('prereleases-enabled').indeterminate = Boolean(savedPrereleasesError);
  const msg = document.getElementById('prereleases-msg');
  if (savedPrereleasesError) {
    dom.setMessage(msg, savedPrereleasesError + ' Choose whether to receive candidates to repair this setting.', 'error');
  } else {
    dom.hideMessage(msg);
  }
}

async function savePrereleases() {
  const box = document.getElementById('prereleases-enabled');
  const msg = document.getElementById('prereleases-msg');
  box.disabled = true;
  dom.hideMessage(msg);
  try {
    const resp = await fetch('/api/settings/set-prereleases', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: box.checked}),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to save'));
    }
    const saved = await resp.json();
    savedPrereleases = saved.prereleases;
    savedPrereleasesError = saved.prereleases_error || null;
    renderPrereleases();
    // Only refresh the status: like automatic updates, this changes what an update installs, not when it runs.
    await checkForUpdates();
  } catch (e) {
    box.checked = savedPrereleases;
    box.indeterminate = Boolean(savedPrereleasesError);
    dom.setMessage(msg, e.message, 'error');
  } finally {
    box.disabled = false;
  }
}

// The schedule is a time on the clock of an IANA timezone, saved as is: the server keeps it at that local time across
// daylight saving time changes.
function browserTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch (e) {
    return null;
  }
}

// Every zone the browser knows, plus UTC (which Chromium leaves out), the browser's own, and the saved one, which
// this browser may list under another name (Asia/Kolkata and Asia/Calcutta) or not at all.
function fillTimeZones(select, saved) {
  let zones = [];
  try {
    zones = Intl.supportedValuesOf('timeZone');
  } catch (e) {
    zones = [];
  }
  const own = browserTimeZone();
  const all = new Set(zones.concat(['UTC', saved], own ? [own] : []));
  select.replaceChildren.apply(select, Array.from(all).sort().map(function(zone) {
    return new Option(zone === own ? zone + ' (this browser)' : zone, zone);
  }));
}

function renderAutoUpdate() {
  if (autoUpdate === null || savedChannel === null) return;
  const enabled = document.getElementById('auto-update-enabled');
  const time = document.getElementById('auto-update-time');
  const zone = document.getElementById('auto-update-zone');
  const paused = savedChannel !== 'tags';
  enabled.checked = autoUpdate.enabled;
  enabled.disabled = paused;
  if (paused) {
    enabled.setAttribute('aria-describedby', 'auto-update-paused');
  } else {
    enabled.removeAttribute('aria-describedby');
  }
  time.value = autoUpdate.time;
  // App updates run at the same time, so the schedule stays editable while they're on.
  const appsOn = appAutoUpdate !== null && appAutoUpdate.enabled;
  time.disabled = !appsOn && (paused || !autoUpdate.enabled);
  if (!Array.from(zone.options).some(function(o) { return o.value === autoUpdate.timezone; })) {
    fillTimeZones(zone, autoUpdate.timezone);
  }
  zone.value = autoUpdate.timezone;
  zone.disabled = time.disabled;
  document.getElementById('auto-update-paused').hidden = !paused;
  document.getElementById('auto-update-row').classList.toggle('field-row--disabled', paused && !appsOn);
  renderAutoUpdateLastRun();
}

// Separate from renderAutoUpdate, which waits for the remote too: the last run only needs the auto-update settings.
function renderAutoUpdateLastRun() {
  if (autoUpdate === null) return;
  const last = document.getElementById('auto-update-last');
  if (autoUpdate.last_run_at) {
    const at = new Date(autoUpdate.last_run_at);
    let when;
    try {
      when = at.toLocaleString(undefined, {timeZone: autoUpdate.timezone, timeZoneName: 'short'});
    } catch (e) {
      when = at.toLocaleString(undefined, {timeZoneName: 'short'});
    }
    last.textContent = 'Last automatic update: ' + when + '. ' + autoUpdate.last_run_message;
    last.hidden = false;
  } else {
    last.hidden = true;
  }
}

function renderAppAutoUpdate() {
  if (appAutoUpdate === null) return;
  const enabled = document.getElementById('app-auto-update-enabled');
  enabled.checked = appAutoUpdate.enabled;
  enabled.disabled = false;
  const last = document.getElementById('app-auto-update-last');
  if (!appAutoUpdate.last_run_at) {
    last.hidden = true;
    return;
  }
  const results = appAutoUpdate.last_run_results;
  const count = (outcome) => results.filter((r) => r.outcome === outcome).length;
  const listOf = (outcome, heading) => {
    const items = results.filter((r) => r.outcome === outcome);
    if (items.length === 0) return null;
    return [dom.el('p', {text: heading}), dom.el('ul', null, items.map((r) => dom.el('li', null, [
      dom.el('a', {href: '/app_detail/' + encodeURIComponent(r.app_name), text: r.app_name}),
      r.detail ? ': ' + r.detail : null,
    ])))];
  };
  dom.setMessage(last, [
    dom.el('p', {text: 'Last automatic app update: ' + new Date(appAutoUpdate.last_run_at).toLocaleString()
      + '. ' + count('updated') + ' updated, ' + count('up_to_date') + ' up to date, '
      + count('skipped') + ' skipped.'}),
    listOf('needs_approval', 'Needs your approval (open the app and update it):'),
    listOf('failed', 'Failed:'),
  ]);
}

async function saveAppAutoUpdate() {
  const msg = document.getElementById('app-auto-update-msg');
  dom.hideMessage(msg);
  try {
    const resp = await fetch('/api/settings/app-auto-update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: document.getElementById('app-auto-update-enabled').checked}),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to save'));
    }
    appAutoUpdate = await resp.json();
    dom.setMessage(msg, 'Saved.', 'ok');
  } catch (e) {
    dom.setMessage(msg, 'Failed to save automatic app update settings: ' + e.message, 'error');
  }
  renderAppAutoUpdate();
  renderAutoUpdate();
}

async function saveAutoUpdate() {
  const msg = document.getElementById('auto-update-msg');
  const time = document.getElementById('auto-update-time');
  if (!time.value) return;
  dom.hideMessage(msg);
  try {
    const resp = await fetch('/api/settings/auto-update', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        enabled: document.getElementById('auto-update-enabled').checked,
        time: time.value,
        timezone: document.getElementById('auto-update-zone').value,
      }),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to save'));
    }
    autoUpdate = await resp.json();
    dom.setMessage(msg, 'Saved.', 'ok');
  } catch (e) {
    dom.setMessage(msg, 'Failed to save automatic update settings: ' + e.message, 'error');
  }
  renderAutoUpdate();
}

async function restartComputeSpace() {
  let resp;
  try {
    resp = await fetch('/api/settings/restart_compute_space', {method: 'POST'});
  } catch (e) {
    // Expected — server may die before responding
    showRestartOverlay();
    return;
  }
  if (!resp.ok) {
    const data = await resp.json().catch(function() { return {}; });
    const msg = document.getElementById('restart-msg');
    dom.setMessage(msg, responseErrorMessage(data, 'Failed to prepare the restart.'), 'error');
    return;
  }
  showRestartOverlay();
}

async function changePassword() {
  clearError();
  const msg = document.getElementById('pw-msg');
  const data = {
    current_password: document.getElementById('current-pw').value,
    new_password: document.getElementById('new-pw').value,
    confirm_password: document.getElementById('confirm-pw').value,
  };
  try {
    const resp = await fetch('/api/settings/change_password', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(data),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to change password'));
    }
    dom.setMessage(msg, 'Password changed successfully', 'ok');
    document.getElementById('current-pw').value = '';
    document.getElementById('new-pw').value = '';
    document.getElementById('confirm-pw').value = '';
  } catch (e) {
    dom.setMessage(msg, e.message, 'error');
  }
}

let savedUsername = '';

// Live client-side username validation lives in the shared
// /static/js/username-validation.js module (mirrors the server-side
// validate_owner_username rule). Empty is treated as "no input yet"
// (not an error) so we don't nag before the operator types; the Save
// button is independently gated on emptiness, and the server rejects
// empty values authoritatively.
const usernameError = window.OpenHostUsername.usernameError;

// The page renders the saved username into the input. defaultValue, since a browser may have restored unsaved text
// into it.
function initOwnerUsername() {
  const input = document.getElementById('username-input');
  const btn = document.getElementById('set-username-btn');
  const msg = document.getElementById('username-msg');
  savedUsername = input.defaultValue;
  input.value = savedUsername;
  input.addEventListener('input', () => {
    const v = input.value.trim();
    const err = usernameError(v);
    if (err) {
      dom.setMessage(msg, err, 'error');
    } else {
      dom.hideMessage(msg);
    }
    // Save stays disabled when the value matches what's stored,
    // is empty, OR fails client-side validation.  Server-side
    // rejects all of those too; this is the friendlier guard so
    // the operator doesn't round-trip a bound-to-fail request.
    btn.disabled = v === savedUsername || v === '' || err !== '';
  });
}

async function setOwnerUsername() {
  clearError();
  const input = document.getElementById('username-input');
  const btn = document.getElementById('set-username-btn');
  const msg = document.getElementById('username-msg');
  const username = input.value.trim();
  if (!username) return;

  const clientErr = usernameError(username);
  if (clientErr) {
    dom.setMessage(msg, clientErr, 'error');
    return;
  }

  btn.disabled = true;
  dom.hideMessage(msg);

  try {
    const resp = await fetch('/api/settings/owner_username', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username}),
    });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to save'));
    }
    const data = await resp.json();
    savedUsername = data.username;
    dom.setMessage(msg, 'Saved.', 'ok');
    setTimeout(() => { dom.hideMessage(msg); }, 4000);
  } catch (e) {
    dom.setMessage(msg, e.message, 'error');
    btn.disabled = false;
  }
}

let savedSpaceName = '';

function initSpaceName() {
  const input = document.getElementById('space-name-input');
  savedSpaceName = input.defaultValue;
  input.value = savedSpaceName;
  input.addEventListener('input', () => {
    document.getElementById('set-space-name-btn').disabled = input.value.trim() === savedSpaceName;
  });
}

async function setSpaceName() {
  const input = document.getElementById('space-name-input');
  const btn = document.getElementById('set-space-name-btn');
  const msg = document.getElementById('space-name-msg');
  btn.disabled = true;
  dom.hideMessage(msg);
  try {
    const resp = await fetch('/api/settings/space_name', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: input.value}),
    });
    const result = await readJsonResponse(resp);
    if (!result.ok) throw new Error(responseErrorMessage(result.data, 'failed to save'));
    savedSpaceName = result.data.name;
    input.value = savedSpaceName;
    // The title starts with the heading's name, so swap both without a reload.
    const heading = document.querySelector('.masthead__name');
    const shown = savedSpaceName || input.placeholder;
    document.title = shown + document.title.slice(heading.textContent.length);
    heading.textContent = shown;
    dom.setMessage(msg, 'Saved.', 'ok');
    setTimeout(() => { dom.hideMessage(msg); }, 4000);
  } catch (e) {
    dom.setMessage(msg, e.message, 'error');
    btn.disabled = false;
  }
}

function escSettingsHtml(s) {
  return (s == null ? '' : String(s))
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatBytes(bytes) {
  if (bytes >= 1099511627776) return (bytes / 1099511627776).toFixed(1) + ' TiB';
  if (bytes >= 1073741824) return (bytes / 1073741824).toFixed(1) + ' GiB';
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + ' MiB';
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + ' KiB';
  return bytes + ' B';
}

// ─── Build cache ───

function dropBuildCache() {
  if (!confirm(
    'Drop container build cache?\n\n' +
    'Running containers will not be stopped, but images for stopped apps will be removed and rebuilt on next deploy.'
  )) return;

  var btn = document.getElementById('drop-build-cache-btn');
  var msg = document.getElementById('drop-build-cache-msg');
  btn.disabled = true;
  dom.setMuted(msg, 'Dropping cache…');

  fetch('/api/drop-docker-cache', {method: 'POST', credentials: 'same-origin'})
    .then(readJsonResponse)
    .then(function(res) {
      if (!res.ok) {
        dom.setMessage(msg, 'Drop failed: ' + responseErrorMessage(res.data, 'unknown error'), 'error');
        return;
      }
      var data = res.data;
      var reclaimed = '';
      if (data.output) {
        var match = data.output.match(/Total reclaimed space:\s*(.+)/i);
        if (match && match[1]) {
          reclaimed = ' Freed ' + match[1] + '.';
        }
      }
      dom.setMessage(msg, 'Build cache dropped.' + reclaimed, 'ok');
    })
    .catch(function() {
      dom.setMessage(msg, 'Drop failed: request error', 'error');
    })
    .then(function() {
      btn.disabled = false;
    });
}

// ─── SSH Toggle ───

function updateSshStatus() {
  fetch('/api/ssh-status', {credentials: 'same-origin'})
    .then(function(r) { return r.json(); })
    .then(function(data) {
      var btn = document.getElementById('ssh-btn');
      var status = document.getElementById('ssh-status');
      btn.disabled = false;
      if (data.ssh_enabled) {
        btn.textContent = 'Disable SSH';
        btn.className = 'btn btn--danger';
        dom.setMessage(status, 'SSH active', 'error');
      } else {
        btn.textContent = 'Enable SSH';
        btn.className = 'btn';
        dom.setMuted(status, 'SSH disabled');
      }
    });
}

function toggleSsh() {
  var btn = document.getElementById('ssh-btn');
  btn.disabled = true;
  btn.textContent = '...';
  fetch('/toggle-ssh', {method: 'POST', credentials: 'same-origin'})
    .then(function(r) { return r.json(); })
    .then(function() {
      updateSshStatus();
    });
}

// ─── Archive Backend ───

// metaDumpsPending: state comes from the page, which doesn't list the S3 bucket's metadata dumps; loadArchiveBackend
// fetches them.
function renderArchiveBackend(state, metaDumpsPending) {
  var el = document.getElementById('archive-backend-status');
  var rows = '';
  if (state.backend === 's3') {
    rows += '<tr><th>Backend</th>'
      + '<td><span class="msg msg--ok">S3 (JuiceFS)</span>'
      + (state.state_message ? ' <span class="msg msg--error">' + escSettingsHtml(state.state_message) + '</span>' : '')
      + '</td></tr>';
    var bucketLine = escSettingsHtml(state.s3_bucket || '?')
      + (state.s3_prefix ? '/' + escSettingsHtml(state.s3_prefix) : '')
      + (state.s3_region ? ' <span class="hint">(' + escSettingsHtml(state.s3_region) + ')</span>' : '');
    rows += '<tr><th>S3 bucket</th><td><code>' + bucketLine + '</code></td></tr>';
    if (state.s3_access_key_id) {
      rows += '<tr><th>Access key</th><td><code>' + escSettingsHtml(state.s3_access_key_id.slice(0, 4)) + '…</code></td></tr>';
    }
    if (state.archive_dir) {
      rows += '<tr><th>Host path</th><td><code>' + escSettingsHtml(state.archive_dir) + '</code></td></tr>';
    }
    if (state.meta_db_path) {
      rows += '<tr><th>Metadata DB</th><td><code>' + escSettingsHtml(state.meta_db_path) + '</code>'
        + ' <span class="msg msg--error">(must back up to survive disk loss)</span></td></tr>';
    }
    var dumps = state.meta_dumps;
    var dumpLine;
    if (metaDumpsPending) {
      dumpLine = '<span class="muted">Checking\u2026</span>';
    } else if (dumps && dumps.count > 0) {
      dumpLine = '<code>' + escSettingsHtml(dumps.latest_at || '?') + '</code> <span class="hint">(' + escSettingsHtml(dumps.count) + ' listed, hourly default interval)</span>';
    } else if (dumps && dumps.count === 0) {
      dumpLine = '<span class="msg msg--error">No metadata dumps in bucket yet.</span> <span class="hint">JuiceFS attempts metadata backups on an hourly interval by default.</span>';
    } else {
      dumpLine = '<span class="hint">unavailable; could not list <code>'
        + escSettingsHtml((state.juicefs_volume_name ? state.juicefs_volume_name + '/' : '') + 'meta/')
        + '</code></span>';
    }
    rows += '<tr><th>Latest meta dump</th><td>' + dumpLine + '</td></tr>';
  } else if (state.backend === 'local') {
    rows += '<tr><th>Backend</th>'
      + '<td>Local disk (JuiceFS)'
      + (state.state_message ? ' <span class="msg msg--error">' + escSettingsHtml(state.state_message) + '</span>' : '')
      + '</td></tr>';
    if (state.archive_dir) {
      rows += '<tr><th>Host path</th><td><code>' + escSettingsHtml(state.archive_dir) + '</code></td></tr>';
    }
    rows += '<tr><th>Durability</th><td><span class="msg msg--warn">Local disk only</span> '
      + 'The archive is a JuiceFS volume whose objects live only on this instance\u2019s local disk. '
      + 'The bundled backup app excludes this data. Configure S3 below to store archive objects off the instance; recovery also requires JuiceFS metadata.</td></tr>';
    var apps = state.local_archive_apps || [];
    if (apps.length) {
      rows += '<tr><th>Apps with local archive data</th><td>'
        + apps.map(function(a){ return '<code>' + escSettingsHtml(a) + '</code>'; }).join(', ')
        + '<div class="hint">Configuring S3 will migrate these apps\u2019 archive data into the bucket.</div></td></tr>';
    }
  } else {
    // Legacy pre-v12 'disabled' state (no archive tier).
    rows += '<tr><th>Backend</th>'
      + '<td><span class="muted">Not configured</span></td></tr>';
  }

  var experimentalNote = '';
  if (state.backend === 's3') {
    experimentalNote = '<p class="desc"><strong class="msg msg--error">Experimental:</strong> the S3 archive backend is best-effort durable. '
      + 'Filename-to-S3-chunk mappings live in a SQLite metadata DB on this zone’s local disk; '
      + 'recovery after the local disk is wiped requires the latest meta dump in S3 plus a manual <code>juicefs load</code>.</p>';
  }
  // S3 can be configured from the default 'local' backend (data is migrated
  // into the bucket), a legacy 'disabled' zone (fresh format), or an existing
  // 's3' backend (data is migrated to a new bucket/provider).
  var configureBtn = '';
  if (state.backend === 'local') {
    configureBtn = '<div class="action-bar"><button class="btn" id="archive-backend-configure-btn">Upgrade to S3 backend…</button></div>';
  } else if (state.backend === 'disabled') {
    configureBtn = '<div class="action-bar"><button class="btn" id="archive-backend-configure-btn">Configure S3 backend…</button></div>';
  } else if (state.backend === 's3') {
    configureBtn = '<div class="action-bar"><button class="btn" id="archive-backend-configure-btn">Migrate to a new bucket…</button></div>';
  }

  el.innerHTML = '<table id="archive-backend-table" class="form-table"><tbody>' + rows + '</tbody></table>'
    + experimentalNote
    + configureBtn
    + '<div id="archive-backend-form" hidden></div>';
  if (state.backend === 'local' || state.backend === 'disabled' || state.backend === 's3') {
    document.getElementById('archive-backend-configure-btn').onclick = function() { showConfigureForm(state); };
  }
}

function showConfigureForm(state) {
  state = state || {};
  var formEl = document.getElementById('archive-backend-form');
  var migrateNote = '';
  var localApps = (state.local_archive_apps || []);
  if (state.backend === 'local') {
    var appsLine = localApps.length
      ? ' Apps whose archive data will be migrated: ' + localApps.map(function(a){ return '<code>' + escSettingsHtml(a) + '</code>'; }).join(', ') + '.'
      : ' There is no local archive data yet, so nothing will be migrated.';
    migrateNote = '<p class="notice notice--warn"><strong>This migrates your existing LOCAL archive data into S3.</strong> '
      + 'JuiceFS copies the archive objects into the bucket (verified with <code>--check-all</code>) and re-points the volume; if anything fails the switch is aborted and your local data is left intact (fail-open). '
      + 'After a successful migration the local copy is removed and the switch to S3 is <strong>one-way</strong>.'
      + appsLine + '</p>';
  } else if (state.backend === 's3') {
    migrateNote = '<p class="notice notice--warn"><strong>This migrates your archive from the current bucket (<code>'
      + escSettingsHtml(state.s3_bucket || '?') + '</code>) to the NEW bucket below.</strong> '
      + 'JuiceFS copies every archive object to the new bucket (verified with <code>--check-all</code>) and re-points the volume; if anything fails the switch is aborted and your current bucket is left intact (fail-open). '
      + 'After a successful migration the old bucket\u2019s objects (under this zone\u2019s prefix only) are reclaimed.</p>';
  }
  formEl.innerHTML = '<p><strong>Configure S3 archive storage.</strong> JuiceFS will format the bucket and mount it locally; this is a one-time operation.</p>'
    + migrateNote
    + '<p class="notice notice--warn"><strong>Experimental.</strong> Filename-to-S3-chunk mappings live in a SQLite metadata DB on this zone’s local disk, not in the bucket. If the local disk is wiped, the bucket bytes can be recovered only from JuiceFS\'s periodic meta dumps in S3 (replayed via <code>juicefs load</code>).</p>'
    + '<p class="desc">By default, JuiceFS attempts an hourly metadata backup to <code>&lt;bucket&gt;/&lt;volume&gt;/meta/dump-*.json.gz</code>. Check Latest meta dump above to confirm one is available. Recovering the archive on a new instance also requires loading that metadata.</p>'
    + '<table class="form-table"><tbody>'
    + '<tr><th><label for="ab-bucket">S3 bucket</label></th><td><input id="ab-bucket" type="text" placeholder="my-openhost-archive"></td></tr>'
    + '<tr><th><label for="ab-region">Region</label></th><td><input id="ab-region" type="text" value="us-east-1"></td></tr>'
    + '<tr><th><label for="ab-endpoint">Endpoint</label></th><td><input id="ab-endpoint" type="text" placeholder="https://..."> <span class="hint">optional, non-AWS</span></td></tr>'
    // On an s3->s3 migration the volume name (object prefix) is fixed by the
    // existing volume and cannot change, so the Prefix input is omitted; it is
    // only meaningful when first choosing a volume name (local/disabled).
    + (state.backend === 's3'
        ? ''
        : '<tr><th><label for="ab-prefix">Prefix</label></th><td><input id="ab-prefix" type="text" placeholder="andrew-3"> <span class="hint">optional single-segment name; lets multiple zones share one bucket &mdash; also used as the JuiceFS volume name</span></td></tr>')
    + '<tr><th><label for="ab-access-key">Access key ID</label></th><td><input id="ab-access-key" type="text"></td></tr>'
    + '<tr><th><label for="ab-secret-key">Secret access key</label></th><td><input id="ab-secret-key" type="password"></td></tr>'
    + '</tbody></table>'
    + '<p><label class="field--check"><input type="checkbox" id="ab-confirm"><span> I understand the S3 archive backend is experimental'
    + (state.backend === 'local'
        ? ' and that my existing local archive data will be migrated into S3.'
        : state.backend === 's3'
        ? ' and that my archive will be migrated to the new bucket and the old bucket reclaimed.'
        : ' and that this configures S3 for the archive tier.')
    + '</span></label></p>'
    + '<div class="action-bar">'
    + '<button class="btn" id="ab-test-btn">Test connection</button>'
    + '<button class="btn btn--primary" id="ab-submit-btn">Configure</button>'
    + '<button class="btn" id="ab-cancel-btn">Cancel</button>'
    + '<span id="ab-msg" class="msg" role="status" hidden></span>'
    + '</div>';
  formEl.hidden = false;
  document.getElementById('ab-cancel-btn').onclick = function() {
    formEl.hidden = true;
    formEl.innerHTML = '';
  };
  document.getElementById('ab-test-btn').onclick = testArchiveConnection;
  document.getElementById('ab-submit-btn').onclick = submitConfigure;
}

function _archiveBackendBody() {
  var prefixEl = document.getElementById('ab-prefix');
  return {
    s3_bucket: document.getElementById('ab-bucket').value,
    s3_region: document.getElementById('ab-region').value,
    s3_endpoint: document.getElementById('ab-endpoint').value,
    // The Prefix input is omitted on an s3->s3 migration (volume name fixed).
    s3_prefix: prefixEl ? prefixEl.value : '',
    s3_access_key_id: document.getElementById('ab-access-key').value,
    s3_secret_access_key: document.getElementById('ab-secret-key').value,
    // Ticking the confirmation checkbox (checked in submitConfigure)
    // acknowledges the one-way local->S3 migration AND the s3->s3 bucket
    // migration; the server ignores whichever flag doesn't apply to the
    // current backend.
    confirm_migrate_local: true,
    confirm_migrate_s3: true,
  };
}

function testArchiveConnection() {
  var msg = document.getElementById('ab-msg');
  dom.setMuted(msg, 'Testing…');
  fetch('/api/storage/archive_backend/test_connection', {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(_archiveBackendBody()),
  })
    .then(readJsonResponse)
    .then(function(res) {
      if (res.ok) dom.setMessage(msg, 'Bucket reachable', 'ok');
      else dom.setMessage(msg, 'Failed: ' + responseErrorMessage(res.data, ''), 'error');
    })
    .catch(function(err) {
      dom.setMessage(msg, 'Network error: ' + err, 'error');
    });
}

function submitConfigure() {
  var msg = document.getElementById('ab-msg');
  if (!document.getElementById('ab-confirm').checked) {
    dom.setMessage(msg, 'Tick the confirmation checkbox first.', 'error');
    return;
  }
  dom.setMuted(msg, 'Configuring (may take 10-30s)…');
  document.getElementById('ab-submit-btn').disabled = true;
  fetch('/api/storage/archive_backend/configure', {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(_archiveBackendBody()),
  })
    .then(readJsonResponse)
    .then(function(res) {
      if (res.ok) {
        loadArchiveBackend();
      } else {
        dom.setMessage(msg, 'Failed: ' + responseErrorMessage(res.data, ''), 'error');
        document.getElementById('ab-submit-btn').disabled = false;
      }
    })
    .catch(function(err) {
      dom.setMessage(msg, 'Network error: ' + err, 'error');
      document.getElementById('ab-submit-btn').disabled = false;
    });
}

function loadArchiveBackend() {
  return fetch('/api/storage/archive_backend', {credentials: 'same-origin'})
    .then(function(r) {
      if (!r.ok) {
        throw new Error('HTTP ' + r.status);
      }
      return r.json();
    })
    .then(function(data) {
      renderArchiveBackend(data);
      return data;
    })
    .catch(function(err) {
      var el = document.getElementById('archive-backend-status');
      if (el) {
        dom.replace(el, dom.notice([
          dom.el('strong', {text: 'Archive backend status unavailable.'}), ' ', String(err),
        ], 'error'));
      }
    });
}

// --- Connect to Imbue -------------------------------------------------------

async function connectImbue() {
  clearError();
  const btn = document.getElementById('connect-imbue-btn');
  const msg = document.getElementById('connect-imbue-msg');
  btn.disabled = true;
  try {
    const resp = await fetch('/api/settings/connect-imbue/start', { method: 'POST' });
    if (!resp.ok) {
      const err = await resp.json();
      throw new Error(responseErrorMessage(err, 'failed to start'));
    }
    const data = await resp.json();
    // Hand off to Imbue to authorize; it returns to this instance's callback,
    // which stores the credential.
    window.location.href = data.redirect_url;
  } catch (e) {
    btn.disabled = false;
    dom.setMessage(msg, 'Could not start connect: ' + e.message, 'error');
  }
}

// Surface the ?connect=ok|error result of a completed callback round-trip.
(function showConnectResult() {
  const params = new URLSearchParams(window.location.search);
  const result = params.get('connect');
  if (!result) return;
  const msg = document.getElementById('connect-imbue-msg');
  if (!msg) return;
  if (result === 'ok') {
    dom.setMessage(msg, 'Connected to Imbue.', 'ok');
  } else {
    dom.setMessage(msg, 'Connecting to Imbue failed. Please try again.', 'error');
  }
})();

const settingsData = JSON.parse(document.getElementById('settings-data').textContent);
autoUpdate = settingsData.auto_update;
appAutoUpdate = settingsData.app_auto_update;
initOwnerUsername();
initSpaceName();
renderAppAutoUpdate();
renderAutoUpdateLastRun();
renderArchiveBackend(settingsData.archive_backend, settingsData.archive_backend.backend === 's3');
if (settingsData.archive_backend.backend === 's3') loadArchiveBackend();
loadRemote();
checkForUpdates();
updateSshStatus();
setInterval(updateSshStatus, 5000);
