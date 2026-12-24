// The manual page: every copy control is a plain link to the markdown it copies; this upgrades them in place.
// Without a clipboard API (insecure context, old browser) they stay plain links.
if (navigator.clipboard) {
  document.addEventListener('click', function (event) {
    var button = event.target.closest('a.copy-md');
    if (!button) return;
    event.preventDefault();
    fetch(button.href, { headers: { 'Accept': 'text/plain' } })
      .then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.text();
      })
      .then(function (text) { return navigator.clipboard.writeText(text); })
      .then(function () { flash(button); })
      .catch(function () { window.location.href = button.href; });
  });
}

function flash(button) {
  var glyph = button.querySelector('use');
  clearTimeout(button.resetTimer);
  glyph.setAttribute('href', '#i-check');
  button.classList.add('copied');
  button.resetTimer = setTimeout(function () {
    glyph.setAttribute('href', '#i-copy');
    button.classList.remove('copied');
  }, 1500);
}
