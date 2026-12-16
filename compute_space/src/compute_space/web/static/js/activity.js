// Recurring page work (polling, live streams) runs only while someone is there: the tab is visible and there was
// input in the last few minutes. An open tab left alone shouldn't keep the space busy, or awake where it sleeps
// when idle.
(function (global) {
  var IDLE_MS = 5 * 60 * 1000;
  var lastInput = Date.now();
  var active = isActiveNow();
  var listeners = [];

  function isActiveNow() {
    return document.visibilityState === 'visible' && Date.now() - lastInput < IDLE_MS;
  }

  function update() {
    var now = isActiveNow();
    if (now === active) return;
    active = now;
    listeners.slice().forEach(function (fn) { fn(active); });
  }

  function onInput() {
    lastInput = Date.now();
    if (!active) update();
  }

  // Not 'scroll': log views scroll themselves as lines arrive, which would keep a watched log active forever.
  // A person scrolling shows up as wheel, keydown, pointer or touch input anyway.
  ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart'].forEach(function (ev) {
    window.addEventListener(ev, onInput, {capture: true, passive: true});
  });
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') lastInput = Date.now();
    update();
  });
  setInterval(update, 10 * 1000);

  // Calls fn(isActive) whenever that changes. Returns a function that unsubscribes.
  function onActiveChange(fn) {
    listeners.push(fn);
    return function () {
      var i = listeners.indexOf(fn);
      if (i !== -1) listeners.splice(i, 1);
    };
  }

  // Like setInterval, but paused while inactive; on becoming active again fn runs at once, so the page catches up.
  // Returns {stop}.
  function repeatWhenActive(fn, ms) {
    var timer = null;
    function start() { if (timer === null) timer = setInterval(fn, ms); }
    function pause() { clearInterval(timer); timer = null; }
    var unsubscribe = onActiveChange(function (isActive) {
      if (isActive) { fn(); start(); } else pause();
    });
    if (active) start();
    return {stop: function () { unsubscribe(); pause(); }};
  }

  // Like setTimeout, but if inactive when it's due, fn waits until active again.
  function doLaterWhenActive(fn, ms) {
    setTimeout(function () {
      if (active) { fn(); return; }
      var unsubscribe = onActiveChange(function (isActive) {
        if (!isActive) return;
        unsubscribe();
        fn();
      });
    }, ms);
  }

  global.activity = {
    isActive: function () { return active; },
    onActiveChange: onActiveChange,
    repeatWhenActive: repeatWhenActive,
    doLaterWhenActive: doLaterWhenActive,
  };
})(window);
