# Native synthetic fixtures — pending parent replay

Source inspection only. No product change, new browser result, timing measurement or gate closure.

## S6: denied audit, matching overview

`pui_final_update.spec.ts:449–474` denies the events GET (403). The complete handler sets `structured_closeout: accepted`, status `completed`, version 8 and returns a receipt with `metadata.closeout_id: 301`. In `closeoutFixtures.ts:78–93`, accepted.id is 301 and accepted.completed_at is `2026-10-19T09:00:00Z`. This is not the separate `09:17Z` audit-event case. The test does not set `actual_completed_at` on the update.

`useWorkRecordUpdate` keeps `recordedAt` null if the audit cannot be read; a matching receipt still confirms and triggers refetch. `FinalUpdateAction.tsx:67–85` prefers the audit time and falls back to the supplied completion time only for a matching closeout ID. It uses local `dayjs(value).format('DD MMM YYYY, HH:mm')`, not the browser's current instant. Verify the enclosing prop wiring in the mounted native view. The discriminating assertion is the positive `19 Oct 2026, 12:00`; the negative `Time not recorded` alone would not exclude the native `Time unavailable` label.

The original S6 and inherited S0 configs did not set `timezoneId`. At that instant UTC shows 09:00 and Asia/Riyadh shows 12:00. The literal requires UTC+03:00 on that date; it does not uniquely identify a city. Set the browser context in S6 only, preserving the S0 guards and both viewport projects. The S3 config and its original clock fixtures are unchanged. If the positive assertion still fails, check the confirmed receipt and the refetched overview/props before blaming formatting. Do not shift the product time, edit the accepted instant, or use the host clock as a correction.

## S3: panel readiness is not sample cadence

The S3 desktop and 390×844 projects inherit S0's 45 s whole-test budget; neither config sets an `expect` timeout. The reported 5 s assertion window is not the 5 s between synthetic samples. `openHealth` in `healthFixtures.ts` fixes the page date, installs independent summary/signals, batch `/trends/`, single `/trend/` and extent fixtures for machine 18, opens the native machine route and waits for the Signals heading. A heading is not a plotted curve. In `pui_health_native.spec.ts:53–68`, the phone opens Bypass flow details before the row sparkline check; both widths then require one `.recharts-area-curve` in the Parameter card. The selected full plot defaults to the first signal (Discharge flow), not the Bypass row. `MachineHealthPanel` selects a mapped binding; `SignalTrendChart` reads the default rolling 10-minute window without waiting for source extent and renders `TrendPlot` only for an available trend with more than one drawable sample. The area needs a laid-out container. The S3 summary fixture does not enable the companion stream by default.

Pending: at both widths keep the first failing locator and the retained trace, distinguish shell/mount, mapped rows, batch vs single request/fulfilment, plot width and SVG. No trace here identifies which stage exhausted 5 s. Don't extend the deadline, replace the curve with a loader, or change the REST polling interval.

## Phone: key activation, stream admission and display are separate

`phone.py:49–55` uses a 390×844 standalone panel. It first requires `0 Pa`, removes the synthetic audience and waits for empty, restores the audience and invalidates the service marker, then observes live 503. Its own/foreign REST series checks (200/404) are explicit fetches, not an automatically rendered fallback chart. The runner waits up to 35 s for Retry after native backoff, Tabs to it, confirms focus, restores the marker, calls `send(1)` (delivery acknowledged, 204), then dispatches Enter keyDown/keyUp. Only then does its default 18 s wait begin. The actual predicate is the first document `tbody tr`'s second cell equalling `1000 Pa`; it checks neither a `Fresh` label nor a stream response. The timeout is not proof that Enter was ignored, that no frame arrived, or that the reading was fresh on the server. The sample generator, server frames and failure trace are not in this slice.

The native Retry button increments the attempt and opens a new `followLatest` generation. Only an admitted target/cursor-valid frame exposes rows. A current GOOD reading before server expiry can display a value; a connected empty image, missing, expired, or bad row cannot establish recovery of that value. Automatic retry is bounded (six failures, jitter and Retry-After); don't override it, dispatch a second action, reorder the sample, or stretch its freshness to obtain a pass.

## Optional evidence helper (not loaded by product or frozen suites)

`src/frontend/playwright/health-fixture-probe.js` is an expression returning `{read, dispose}` for the local synthetic URLs only. It has no fetch, timers, DOM writes or key dispatch. The phone probe listens passively for trusted Enter and click on Retry. Install it before the native key sequence in a separately authorized diagnostic run; sample before Enter and on the original wait's success **or failure**, not as an extra wait. It returns fixed flags/counts, including first-row match vs scoped match with GOOD and Fresh on the same row. On S3, sample after navigation while still on the page, before teardown. A DOM flag isn't a visibility assertion. An observed click isn't HTTP admission. Keep the frozen result even if the diagnostic looks better.

Parent-side adapters (use the helper's source text as `source`):

- Playwright: `const probe = await page.evaluateHandle(source);` then `await probe.evaluate(p => p.read())`; in `finally`, call `probe.evaluate(p => p.dispose())` and `probe.dispose()`.
- The phone runner's CDP adapter: `obj = cmd('Runtime.evaluate', expression=source)['result']['objectId']`; sample with `cmd('Runtime.callFunctionOn', objectId=obj, functionDeclaration='function(){return this.read()}', returnByValue=True)['result']['value']`. In `finally`, invoke `function(){this.dispose()}` the same way and `cmd('Runtime.releaseObject', objectId=obj)`. Use a separate driver; don't edit `phone.py`. Record only the bounded sample, not a CDP dump, payload, session, or screenshot. Correlate with synthetic stream status/frame-kind and freshness evidence if available from the authorized parent harness.

The distinct focused 5 s failure in both widths is `pui_live_display.spec.ts:118`, before the chart assertion: it requires the Live level row to contain `0 m`. The fixture advertises a stream target in the summary and enqueues a GOOD/FRESH zero row. The optional probe records `liveZeroRow`; it does not authorize a substitute locator or extra wait. Keep the native dev, built, 5 s and 18 s results separate.
