/*
 * Before first paint: the theme (so dark mode never flashes light), the
 * language of <html>, and the last branding the gateway reported (so the
 * default brand never flashes: the product name as the title and on the
 * splash, the brand colours as custom properties, and an uploaded logo's
 * favicons, apple-touch icon and splash image). ThemeService,
 * LanguageService and BrandingService take over on boot; keep the storage
 * keys in sync with them (BRANDING_CACHE_KEY for 'polder.branding').
 *
 * The cache holds the logo's asset id, never a URL: the URLs are built here
 * from an id of exactly 32 lower-case hex digits, so a tampered cache cannot
 * point the page anywhere else. On the `ng serve` dev server (port 4200) the
 * gateway is on port 3000 of the same host, as environment.ts says.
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

  var api = '';
  if (
    (location.protocol === 'http:' || location.protocol === 'https:') &&
    location.port === '4200'
  ) {
    api = location.protocol + '//' + location.hostname + ':3000';
  }
  if (api !== '') {
    var manifest = document.querySelector('link[rel="manifest"]');
    if (manifest) manifest.setAttribute('href', api + '/api/branding/manifest.webmanifest');
  }

  // { name, vars, logoId? } as BrandingService caches it; anything malformed
  // is skipped, and without storage (blocked, private mode) the defaults of
  // index.html and tokens.css stay.
  var name = null;
  var logo = null;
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
      if (typeof cached.logoId === 'string' && /^[0-9a-f]{32}$/.test(cached.logoId)) {
        logo = cached.logoId;
      }
    }
  } catch (e) {}
  if (logo !== null) {
    // The links come before this script in index.html; the splash reads the
    // variable from its inline style, so nothing waits for the DOM.
    var assets = api + '/api/branding/assets/' + logo + '/';
    var icon = document.querySelector('link[rel="icon"]');
    if (icon) {
      icon.setAttribute('type', 'image/png');
      icon.setAttribute('sizes', '32x32');
      icon.setAttribute('href', assets + 'favicon-32.png');
      var small = document.createElement('link');
      small.setAttribute('rel', 'icon');
      small.setAttribute('type', 'image/png');
      small.setAttribute('sizes', '16x16');
      small.setAttribute('href', assets + 'favicon-16.png');
      icon.parentNode.insertBefore(small, icon);
    }
    var touch = document.querySelector('link[rel="apple-touch-icon"]');
    if (touch) touch.setAttribute('href', assets + 'apple-touch-icon.png');
    root.style.setProperty('--pl-splash-image', 'url("' + assets + 'icon-192.png")');
  }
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
