/*
 * Before first paint: the theme (so dark mode never flashes light), the
 * language of <html>, and the last branding the gateway reported (so the
 * default brand never flashes: the product name as the title and on the
 * splash, and the brand colours as custom properties). ThemeService,
 * LanguageService and BrandingService take over on boot; keep the storage
 * keys in sync with them (BRANDING_CACHE_KEY for 'polder.branding').
 *
 * A file rather than an inline script, so the Content-Security-Policy the
 * gateway sends can stay at script-src 'self'. index.html loads it
 * synchronously in <head>, before anything is painted.
 */
(function () {
  var root = document.documentElement;
  var theme = null;
  var lang = null;
  try {
    theme = localStorage.getItem('polder.theme');
    lang = localStorage.getItem('polder.lang');
  } catch (e) {}
  if (theme !== 'light' && theme !== 'dark') {
    var dark = window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches;
    theme = dark ? 'dark' : 'light';
  }
  root.dataset.theme = theme;
  root.style.colorScheme = theme;
  if (lang !== 'en' && lang !== 'nl') {
    var langs = navigator.languages || [navigator.language || ''];
    lang = 'en';
    for (var i = 0; i < langs.length; i++) {
      var base = String(langs[i]).toLowerCase().split('-')[0];
      if (base === 'en' || base === 'nl') {
        lang = base;
        break;
      }
    }
  }
  root.lang = lang;

  // { name, vars } as BrandingService caches it; anything malformed is skipped,
  // and without storage (blocked, private mode) the defaults of index.html and
  // tokens.css stay.
  var name = null;
  try {
    var cached = JSON.parse(localStorage.getItem('polder.branding') || 'null');
    if (cached && typeof cached === 'object') {
      var vars = cached.vars;
      if (vars && typeof vars === 'object') {
        for (var key in vars) {
          if (
            Object.prototype.hasOwnProperty.call(vars, key) &&
            /^--pl-brand-[a-z-]{1,40}$/.test(key) &&
            /^#[0-9a-fA-F]{6}$/.test(vars[key])
          ) {
            root.style.setProperty(key, vars[key]);
          }
        }
      }
      if (typeof cached.name === 'string' && cached.name.trim() !== '') {
        name = cached.name.trim().slice(0, 60);
        document.title = name;
      }
    }
  } catch (e) {}
  if (name !== null) {
    // The splash comes after this script in index.html.
    document.addEventListener(
      'DOMContentLoaded',
      function () {
        var splash = document.getElementById('splash-screen');
        if (splash) splash.setAttribute('aria-label', name);
      },
      { once: true },
    );
  }
})();
