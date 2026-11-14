/*
 * Before first paint: the theme (so dark mode never flashes light) and the
 * language of <html>. ThemeService and LanguageService take over on boot;
 * keep the storage keys in sync with them.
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
})();
