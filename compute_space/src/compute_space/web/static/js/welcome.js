// The dashboard's welcome panel: dismissing it, and the spotlight its links put on the page's own controls.

var welcome = document.getElementById('welcome');

// ─── Dismiss ───
//
// Recorded on the instance, so the panel stays away on every browser the owner uses. The panel goes at once;
// if the request fails it comes back with the next page load, which is the right amount of fuss.

var dismiss = document.getElementById('welcome-dismiss');
if (dismiss) {
  dismiss.addEventListener('click', function () {
    welcome.remove();
    fetch('/api/welcome/dismiss', { method: 'POST', credentials: 'same-origin' }).catch(function () {});
  });
}

// ─── Spotlight ───
//
// A link with data-spotlight="<selectors>" dims the page and lifts the matching controls above the dimming,
// pointing at them. Any click or Escape clears it. Without scripting the links are ordinary links.

var overlay = null;
var targets = [];

function clearSpotlight() {
  if (overlay) { overlay.remove(); overlay = null; }
  targets.forEach(function (t) { t.classList.remove('spotlight-target'); });
  targets = [];
  document.removeEventListener('click', clearSpotlight, true);
  document.removeEventListener('keydown', onSpotlightKey, true);
}

function onSpotlightKey(e) {
  if (e.key === 'Escape') clearSpotlight();
}

function showSpotlight(selectors) {
  clearSpotlight();
  targets = Array.prototype.slice.call(document.querySelectorAll(selectors));
  if (!targets.length) return false;
  overlay = document.createElement('div');
  overlay.className = 'spotlight-overlay';
  // Inside .layout, which is its own stacking context: an overlay on body could never sit under the targets.
  (document.querySelector('.layout') || document.body).appendChild(overlay);
  targets.forEach(function (t) { t.classList.add('spotlight-target'); });
  targets[0].scrollIntoView({ block: 'center', behavior: 'smooth' });
  // Listen from the next tick so the click that opened this does not also close it.
  setTimeout(function () {
    document.addEventListener('click', clearSpotlight, true);
    document.addEventListener('keydown', onSpotlightKey, true);
  }, 0);
  return true;
}

if (welcome) {
  welcome.addEventListener('click', function (e) {
    var link = e.target.closest('[data-spotlight]');
    if (!link) return;
    // A control that is not on the page (the catalog row before the catalog exists) leaves the link a link.
    if (showSpotlight(link.getAttribute('data-spotlight'))) e.preventDefault();
  });
}
