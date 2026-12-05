/* boot — the two things that must happen before the first paint.

   A classic script in <head>, not a module and not inline: the pages are
   served with `script-src 'self'`, which runs no inline script at all (so
   markup that reaches the page from a console line or a chat message stays
   text), and a module would run after the first paint, which is too late
   for the theme. */
(function () {
  // The theme, so a dark-mode user never sees a cream flash. Wrapped
  // because a browser set to block site data throws on the read itself
  // rather than returning null.
  try {
    var t = localStorage.getItem('bf.theme');
    if (t && t !== 'system') document.documentElement.setAttribute('data-theme', t);
  } catch (e) { /* the system theme it is */ }

  // The web fonts, loaded without blocking: their stylesheet is declared
  // for `print` so the browser fetches it without holding up the page, and
  // is switched to every medium once it has arrived.
  var links = document.querySelectorAll('link[data-late]');
  for (var i = 0; i < links.length; i++) {
    (function (link) {
      var on = function () { link.media = 'all'; };
      if (link.sheet) on();
      else link.addEventListener('load', on);
    })(links[i]);
  }
})();
