/* boot — the one thing that must happen before the first paint.

   A classic script in <head>, not a module and not inline: the pages are
   served with `script-src 'self'`, which runs no inline script at all (so
   markup that reaches the page from a console line or a chat message stays
   text), and a module would run after the first paint, which is too late
   for the theme. */
(function () {
  // The theme, so nobody sees the wrong one flash. `data-theme` is always
  // the theme being SHOWN: "dark" (the designed look, and what a first visit
  // gets) or "light". "As my device" is worked out here, and again by
  // applyTheme in core.js when the device changes its mind.
  // A page whose <html> carries data-theme-lock keeps the one it was
  // written with (the home page is drawn for the dark only).
  var root = document.documentElement;
  if (root.hasAttribute('data-theme-lock')) return;
  var want = 'dark';
  // Wrapped because a browser set to block site data throws on the read
  // itself rather than returning null.
  try { want = localStorage.getItem('bf.theme') || 'dark'; } catch (e) { /* dark it is */ }
  if (want === 'system') {
    var light = false;
    try { light = window.matchMedia('(prefers-color-scheme: light)').matches; } catch (e) { /* dark */ }
    want = light ? 'light' : 'dark';
  }
  root.setAttribute('data-theme', want === 'light' ? 'light' : 'dark');
})();
