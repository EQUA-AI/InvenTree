"""Development-only receiver for Palantir Foundry SHADOW threshold-candidate notices.

A Foundry producer pushes recorded-data threshold-candidate summaries; this app
authenticates the producer, validates the frozen contract, resolves the machine
and binding on the server, persists the event once per (producer, event_id) and
places it in the existing per-user notification feed (bell) only.

Nothing here opens, updates or resolves machine anomalies, repair packets, work
orders or work packages, and nothing invokes AI or maintenance automation. The
receiver is off unless ``AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED`` is set.
"""
