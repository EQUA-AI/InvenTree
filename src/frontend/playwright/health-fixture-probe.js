// Optional expression for an owned synthetic page. Keep the returned handle in
// the runner; read() samples the DOM, dispose() removes the passive listeners.
(() => {
  const phone = location.origin === 'https://127.0.0.1:18443' && location.pathname === '/panel';
  const chart = location.protocol === 'http:' && location.hostname === '127.0.0.1' &&
    location.pathname === '/playwright/s0-native.html' &&
    ['machine', 'machine-shell'].includes(new URLSearchParams(location.search).get('surface'));
  if (!phone && !chart) throw new Error('Expected a local synthetic Health fixture');

  const start = performance.now();
  const elapsed = () => Math.round(performance.now() - start);
  const text = (el) => el?.textContent?.trim();
  const isRetry = (el) => text(el?.closest?.('button')) === 'Retry live readings';
  const listeners = new AbortController();
  let enterMs = null;
  let clickMs = null;
  if (phone) {
    const options = { capture: true, passive: true, signal: listeners.signal };
    document.addEventListener('keydown', (e) => {
      if (e.isTrusted && isRetry(e.target) && e.key === 'Enter') enterMs ??= elapsed();
    }, options);
    document.addEventListener('click', (e) => {
      if (e.isTrusted && isRetry(e.target)) clickMs ??= elapsed();
    }, options);
  }

  return {
    dispose: () => listeners.abort(),
    read() {
      const sample = { elapsedMs: elapsed(), width: innerWidth };
      if (chart) {
        const panel = document.querySelector('[data-testid="pump-health"]');
        const table = panel?.querySelector('table[aria-label="Mapped signal readings"]');
        const plot = panel?.querySelector('[data-testid="health-trend-plot"]');
        return {
          ...sample,
          panelMounted: !!panel,
          liveZeroRow: [...document.querySelectorAll('table[aria-label="Latest sensor observations"] tbody tr')].some(
            (row) => text(row.children[0]) === 'Live level' && text(row.children[1]) === '0 m' && text(row.children[2]) === 'GOOD'
          ),
          signalsHeading: !!panel && [...panel.querySelectorAll('h4')].some((h) => text(h) === 'Signals'),
          tableMounted: !!table,
          bypassSparkInDom: !!table?.querySelector('svg[aria-label="Recent trend for Bypass flow"]'),
          readingHistory: !!panel?.querySelector('[aria-label="Reading signal history"]'),
          plotMounted: !!plot,
          plotWidth: plot?.clientWidth ?? null,
          curveInDom: !!plot?.querySelector('.recharts-area-curve')
        };
      }

      const panel = [...document.querySelectorAll('section[aria-labelledby]')].find(
        (s) => text(document.getElementById(s.getAttribute('aria-labelledby'))) === 'Live sensor readings'
      );
      const status = text(panel?.querySelector('[role="status"]'));
      const rows = [...(panel?.querySelectorAll('table[aria-label="Latest sensor observations"] tbody tr') ?? [])];
      // Compare the frozen first-row oracle with the scoped row(s). Never emit
      // arbitrary DOM text, labels, readings, actors or request details.
      const expectedCell = (row) => text(row?.children[1]) === '1000 Pa';
      return {
        ...sample, enterMs, clickMs,
        retryFocused: isRetry(document.activeElement),
        liveStatus: ['Connected', 'Connecting', 'Reconnecting', 'Unavailable', 'Access changed'].includes(status) ? status : null,
        liveRows: rows.length,
        frozenFirstCellMatches: expectedCell(document.querySelector('tbody tr')),
        scopedCellMatches: rows.some(expectedCell),
        scopedCellGoodAndFresh: rows.some((row) => expectedCell(row) && text(row.children[2]) === 'GOOD' &&
          [...(row.children[3]?.children ?? [])].some((el) => text(el) === 'Fresh'))
      };
    }
  };
})()
