'use strict';
// Loaded in <head> before the stylesheets, without defer: the theme is set before the first paint.
// A file of its own because the content security policy allows no inline script.
(function () {
  const KEY = 'luxe-theme';
  const root = document.documentElement;
  let theme = 'dark';
  try { if (localStorage.getItem(KEY) === 'light') theme = 'light'; } catch (e) { /* no storage */ }
  root.setAttribute('data-theme', theme);
  root.classList.add('has-js');
  // On the document, because the button is not there yet.
  document.addEventListener('click', (event) => {
    if (!event.target.closest('#theme-toggle')) return;
    const next = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem(KEY, next); } catch (e) { /* not kept */ }
  });
})();
