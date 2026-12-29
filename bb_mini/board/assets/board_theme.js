(() => {
  const root = document.documentElement;
  const storageKey = 'bb-mini-theme';
  // Boards on other ports share cookies but not storage; an exported snapshot has only storage.
  const saved = () => {
    const cookie = /(?:^|; )bb-mini-theme=(light|dark)/.exec(document.cookie);
    return cookie ? cookie[1] : localStorage.getItem(storageKey);
  };
  try {
    if (saved() === 'light') root.dataset.theme = 'light';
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
        document.cookie = `${storageKey}=${theme}; path=/; max-age=31536000; samesite=strict`;
        localStorage.setItem(storageKey, theme);
      } catch {
        // Keep the selected theme for the current page.
      }
    });
  });
})();
