import { expect, test } from '@playwright/test';
import { nativeBaseline } from '../s0/guards';
import { MACHINE, NOW, openHealth, trendCard } from './healthFixtures';

// Use the native machine route and its independent, intercepted REST history. Only SSE is a synthetic peer.
nativeBaseline();

test('live quality and freshness clear on disconnect; native chart reads REST again', async ({
  page
}, info) => {
  test.setTimeout(55_000);
  await page.addInitScript(
    ({ machine, now }) => {
      const original = window.fetch.bind(window);
      let outage = false;
      window.fetch = async (input, init) => {
        const url = new URL(
          input instanceof Request ? input.url : String(input),
          location.href
        );
        if (
          url.origin !== location.origin ||
          url.pathname !==
            `/api/machine-health/machines/${machine}/health/stream/`
        )
          return original(input, init);
        if (outage) return new Response(null, { status: 503 });
        let release = () => {};
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            let closed = false;
            const stop = () => {
              if (!closed) {
                closed = true;
                controller.close();
              }
              release();
            };
            const drop = () => {
              outage = true;
              stop();
            };
            release = () => {
              window.removeEventListener('fixture-live-disconnect', drop);
              init?.signal?.removeEventListener('abort', stop);
            };
            init?.signal?.addEventListener('abort', stop, { once: true });
            window.addEventListener('fixture-live-disconnect', drop, {
              once: true
            });
            const cursor = 'a'.repeat(64);
            const sample = {
              unit: 'm',
              observed_at: '2026-10-18T08:59:59.000001Z',
              seq: '9223372036854775807',
              expires_ms: now + 120000
            };
            const data = {
              v: 1,
              machine: String(machine),
              client: '1',
              cursor,
              previous: null,
              removed: [],
              server_ms: now,
              rows: [
                {
                  ...sample,
                  binding: '1',
                  label: 'Live level',
                  quality: 'GOOD',
                  freshness: 'FRESH',
                  value: 0
                },
                {
                  ...sample,
                  binding: '2',
                  label: 'Unreadable level',
                  quality: 'BAD',
                  freshness: 'FRESH',
                  value: null
                },
                {
                  binding: '3',
                  label: 'Expired level',
                  unit: 'm',
                  quality: null,
                  freshness: 'STALE',
                  value: null,
                  observed_at: null,
                  seq: null,
                  expires_ms: null
                }
              ]
            };
            controller.enqueue(
              new TextEncoder().encode(
                `id: ${cursor}\nevent: snapshot\ndata: ${JSON.stringify(data)}\n\n`
              )
            );
          },
          cancel() {
            release();
          }
        });
        return new Response(stream, {
          headers: { 'Content-Type': 'text/event-stream' }
        });
      };
    },
    { machine: MACHINE, now: NOW }
  );
  const requests = await openHealth(page, {
    summary: { live_display: { client: '1', machine: String(MACHINE) } }
  });
  const panel = page.getByRole('region', { name: 'Live sensor readings' });
  const rows = panel.getByRole('table', { name: 'Latest sensor observations' });
  await expect(rows.getByRole('row', { name: /Live level/ })).toContainText(
    '0 m'
  );
  await expect(rows.getByRole('row', { name: /Live level/ })).toContainText(
    'GOOD'
  );
  await expect(
    rows.getByRole('row', { name: /Unreadable level/ })
  ).toContainText('BAD');
  await expect(rows.getByRole('row', { name: /Expired level/ })).toContainText(
    'STALE'
  );
  await info.attach('live-quality', {
    body: await panel.screenshot(),
    contentType: 'image/png'
  });
  await expect(trendCard(page).locator('.recharts-area-curve')).toHaveCount(1);
  const baseline = requests.chart.length;
  await page.evaluate(() =>
    window.dispatchEvent(new Event('fixture-live-disconnect'))
  );
  await expect(panel.getByRole('status')).toHaveText('Reconnecting');
  await expect(rows).toHaveCount(0);
  await expect(trendCard(page).locator('.recharts-area-curve')).toHaveCount(1);
  await info.attach('rest-fallback', {
    body: await panel.screenshot(),
    contentType: 'image/png'
  });
  await expect
    .poll(() => requests.chart.length, { timeout: 25000 })
    .toBeGreaterThan(baseline);
});

test('unadvertised live surface makes no stream request and preserves the native chart', async ({
  page
}) => {
  const streams: string[] = [];
  await page.route('**/health/stream/', (route) => {
    streams.push(route.request().method());
    return route.abort();
  });
  await openHealth(page);
  await expect(
    page.getByRole('region', { name: 'Live sensor readings' })
  ).toHaveCount(0);
  await expect(trendCard(page).locator('.recharts-area-curve')).toHaveCount(1);
  expect(streams).toEqual([]);
});
