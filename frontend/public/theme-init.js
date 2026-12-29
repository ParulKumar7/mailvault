(function () {
  try {
    var pref = localStorage.getItem('mailvault.theme');
    if (pref !== 'light' && pref !== 'dark') pref = 'system';
    var dark = pref === 'dark' || (pref === 'system' && matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    document.documentElement.dataset.themePref = pref;
  } catch (e) { document.documentElement.dataset.theme = 'light'; }
})();
