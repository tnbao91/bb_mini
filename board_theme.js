(() => {
  const root = document.documentElement;
  const storageKey = 'bb-mini-theme';
  try {
    if (localStorage.getItem(storageKey) === 'light') root.dataset.theme = 'light';
  } catch {
    // The theme still works for this page when browser storage is unavailable.
  }

  document.addEventListener('DOMContentLoaded', () => {
    const button = document.querySelector('[data-theme-toggle]');
    const themeColor = document.querySelector('meta[name="theme-color"]');
    const apply = (theme) => {
      root.dataset.theme = theme;
      button.setAttribute('aria-pressed', String(theme === 'dark'));
      themeColor.content = getComputedStyle(root).getPropertyValue('--surface').trim();
    };
    apply(root.dataset.theme || 'dark');
    button.hidden = false;
    button.addEventListener('click', () => {
      const theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
      apply(theme);
      try {
        localStorage.setItem(storageKey, theme);
      } catch {
        // Keep the selected theme for the current page.
      }
    });
  });
})();
