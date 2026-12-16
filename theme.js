// Minimal News: light/dark theme. Load it with a plain <script src> in <head>, before any
// stylesheet paints, so the saved or system theme is set before the first frame (no flash).
// Any element with data-theme-toggle becomes a toggle; images with data-wx="<icon>" follow the theme.
(function () {
  var KEY = 'mn-theme', root = document.documentElement;
  var mq = window.matchMedia ? matchMedia('(prefers-color-scheme: dark)') : null;
  var ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 1.5a6.5 6.5 0 0 1 0 13z" fill="currentColor"/></svg>';

  function saved() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function system() { return mq && mq.matches ? 'dark' : 'light'; }
  function get() { return root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'; }
  function icon(k) { return 'icons/' + (get() === 'dark' ? 'dark/' : '') + k + '.svg'; }

  function sync() {
    var dark = get() === 'dark';
    var btns = document.querySelectorAll('[data-theme-toggle]');
    for (var i = 0; i < btns.length; i++) {
      var b = btns[i];
      b.innerHTML = ICON;
      b.setAttribute('aria-label', 'Dark mode');
      b.setAttribute('aria-pressed', dark ? 'true' : 'false');
      b.title = dark ? 'Switch to light mode' : 'Switch to dark mode';
    }
    var imgs = document.querySelectorAll('img[data-wx]');
    for (var j = 0; j < imgs.length; j++) imgs[j].src = icon(imgs[j].getAttribute('data-wx'));
  }
  // The browser's own top bar (theme-color) matches the solid status bar in theme.css.
  function tint(t) {
    var m = document.querySelector('meta[name="theme-color"]');
    if (!m) { m = document.createElement('meta'); m.name = 'theme-color'; document.head.appendChild(m); }
    m.content = t === 'dark' ? '#000000' : '#FFFFFF';
  }
  function apply(t) { root.setAttribute('data-theme', t); tint(t); sync(); }
  function set(t) { try { localStorage.setItem(KEY, t); } catch (e) {} apply(t); }

  apply(saved() || system());

  if (mq) {
    var onSys = function () { if (!saved()) apply(system()); };
    mq.addEventListener ? mq.addEventListener('change', onSys) : mq.addListener(onSys);
  }
  window.addEventListener('storage', function (e) { if (e.key === KEY) apply(saved() || system()); });
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-theme-toggle]');
    if (b) set(get() === 'dark' ? 'light' : 'dark');
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', sync); else sync();

  window.mnTheme = { get: get, set: set, icon: icon };
})();
