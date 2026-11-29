"""The Foundry SHADOW receiver: authentication, contract, scope, idempotency, feed."""

import hashlib
import json
import time
from unittest.mock import patch

from django.apps import apps
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from common.models import InvenTreeUserSetting, NotificationMessage
from foundry_notifications.models import FeedStatus, FoundryShadowNotification
from foundry_notifications.services import CATEGORY
from InvenTree.unit_test import PluginRegistryMixin
from users.models import ApiToken

from .fixtures import (
    NEXT_REF,
    NEXT_SECRET,
    PRODUCER,
    SECRET,
    SECRET_REF,
    URL,
    ReceiverFixtureMixin,
)

#: Models whose rows this receiver must never create or change.
SIDE_EFFECT_MODELS = (
    ('assets', 'MachineAnomaly'),
    ('assets', 'MachineSignalState'),
    ('tasks', 'WorkOrder'),
    ('repair', 'RepairPacket'),
    ('aichat', 'ChatThread'),
    ('aichat', 'ChatTurn'),
)


class ReceiverTestBase(ReceiverFixtureMixin, PluginRegistryMixin, TestCase):
    """Shared setup: real delivery plugins, explicit fixtures."""

    def setUp(self):
        """Load the real notification methods against this database."""
        super().setUp()
        self.ensurePluginsLoaded(force=True)
        self.build_fixture()

    def feed(self, username=None):
        """Feed entries of this channel, optionally for one user."""
        rows = NotificationMessage.objects.filter(category=CATEGORY)
        if username:
            rows = rows.filter(user__username=username)
        return rows

    def assertError(self, response, status, code, field=None):
        """One error shape, with a correlation id and no echoed values."""
        self.assertEqual(response.status_code, status, response.content)
        body = response.json()
        self.assertEqual(body['code'], code)
        self.assertRegex(body['correlation_id'], r'^[0-9a-f]{32}$')
        self.assertEqual(response['X-Correlation-ID'], body['correlation_id'])
        if field is not None:
            self.assertEqual(body.get('field'), field)
        text = response.content.decode()
        self.assertNotIn(SECRET, text)
        self.assertNotIn('Motor winding', text)
        self.assertEqual(FoundryShadowNotification.objects.count(), 0)


class AcceptanceTest(ReceiverTestBase):
    """A valid event is stored once and reaches exactly the authorized feed."""

    def test_valid_event_is_accepted_and_placed_in_the_feed(self):
        """201 after durable commit; one unread bell entry for the operator only."""
        payload = self.event()
        response = self.send(payload)
        self.assertEqual(response.status_code, 201, response.content)
        receipt = FoundryShadowNotification.objects.get()
        self.assertEqual(
            response.json(),
            {
                'event_id': payload['event_id'],
                'notification_id': str(receipt.public_id),
                'status': 'accepted',
            },
        )
        self.assertRegex(response['X-Correlation-ID'], r'^[0-9a-f]{32}$')
        self.assertEqual(receipt.machine, self.pump)
        self.assertEqual(receipt.client, self.tenant)
        self.assertEqual(receipt.binding, self.binding)
        self.assertEqual(receipt.feed_status, FeedStatus.PLACED)
        self.assertEqual(receipt.feed_recipient_count, 1)
        # The historical window is kept as observed, never replaced by receipt time.
        self.assertEqual(
            receipt.observed_start.strftime('%Y-%m-%d %H:%M'), '2025-07-12 00:01'
        )

        [entry] = self.feed()
        self.assertEqual(entry.user, self.operator)
        self.assertFalse(entry.read)
        self.assertTrue(entry.name.startswith('SHADOW · Recorded telemetry · '))
        self.assertIn('Critical candidate', entry.name)
        self.assertIn(self.pump.name, entry.name)
        self.assertNotIn('alarm', entry.name.lower())
        self.assertIn(
            'Historical recording 2025-07-12 00:01 to 2025-07-12 08:57 UTC',
            entry.message,
        )
        self.assertIn('42 readings, 101.5 to 131.25 degC', entry.message)
        self.assertIn('Not a confirmed fault', entry.message)
        self.assertTrue(entry.link.endswith(f'/machines/machine/{self.pump.pk}/health'))
        self.assertEqual(entry.target_object, receipt)

    def test_no_email_and_no_operational_side_effects(self):
        """Bell only: no mail, no anomaly, work order, repair, AI or state rows."""
        before = {m: apps.get_model(*m).objects.count() for m in SIDE_EFFECT_MODELS}
        with (
            patch(
                'plugin.builtin.integration.core_notifications.'
                'InvenTreeEmailNotifications.send_notification'
            ) as email,
            patch('machine_health.services.anomalies.evaluate_thresholds') as evaluate,
            patch('common.notifications.trigger_notification') as trigger,
        ):
            self.assertEqual(self.send().status_code, 201)
        email.assert_not_called()
        evaluate.assert_not_called()
        trigger.assert_not_called()
        self.assertEqual(mail.outbox, [])
        after = {m: apps.get_model(*m).objects.count() for m in SIDE_EFFECT_MODELS}
        self.assertEqual(before, after)

    def test_html_in_untrusted_text_is_stored_as_plain_text(self):
        """Markup is data: kept verbatim in the payload and feed text, never rendered here."""
        markup = '<img src=x onerror=alert(1)>'
        payload = self.event(
            signal={
                'external_key': self.binding.external_key,
                'display_name': '<script>alert(1)</script>',
                'unit': markup,
            }
        )
        self.assertEqual(self.send(payload).status_code, 201)
        receipt = FoundryShadowNotification.objects.get()
        [entry] = self.feed()
        # The title uses the trusted server-side binding name, not body text.
        self.assertIn('Motor winding temperature', entry.name)
        self.assertNotIn('<script>', entry.name)
        # The unit labels the numbers, so it is shown - as text, unescaped in
        # storage (escaping is the renderer's job; React renders text nodes).
        self.assertIn(markup, entry.message)
        self.assertEqual(
            receipt.payload['signal']['display_name'], '<script>alert(1)</script>'
        )
        self.client.force_login(self.operator)
        [listed] = self.client.get('/api/notifications/', {'category': CATEGORY}).json()
        self.assertIn(markup, listed['message'])
        self.assertEqual(listed['category'], CATEGORY)

    def test_control_and_bidi_characters_are_rejected(self):
        """Text that cannot be displayed honestly is refused, not sanitized."""
        for text in ('Temp\u202eevil', 'Temp\x00', 'Temp\x1b[31m'):
            payload = self.event(
                signal={
                    'external_key': self.binding.external_key,
                    'display_name': text,
                    'unit': 'degC',
                }
            )
            self.assertError(
                self.send(payload), 422, 'UNSAFE_TEXT', 'signal.display_name'
            )


class IdempotencyTest(ReceiverTestBase):
    """Retries of the frozen payload are answered, not repeated."""

    def test_identical_retry_is_a_duplicate(self):
        """Same frozen body, fresh attempt headers: 200, same id, no second entry."""
        payload = self.event()
        first = self.send(payload).json()
        retry = self.send(payload)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(
            retry.json(),
            {
                'event_id': payload['event_id'],
                'notification_id': first['notification_id'],
                'status': 'duplicate',
            },
        )
        receipt = FoundryShadowNotification.objects.get()
        self.assertEqual(receipt.duplicate_receipts, 1)
        self.assertEqual(self.feed().count(), 1)

    def test_retry_after_the_user_read_it_does_not_resurface(self):
        """Read state is the user's; a retry neither re-sends nor resets it."""
        payload = self.event()
        self.send(payload)
        self.feed().update(read=True)
        self.assertEqual(self.send(payload).status_code, 200)
        self.assertEqual(list(self.feed().values_list('read', flat=True)), [True])

    def test_key_order_and_whitespace_do_not_make_a_conflict(self):
        """Canonical comparison: a re-serialized identical event is a duplicate."""
        payload = self.event()
        self.send(payload)
        reordered = json.dumps(dict(reversed(list(payload.items()))), indent=2)
        response = self.send(payload, body=reordered.encode())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'duplicate')

    def test_reused_event_id_with_different_payload_conflicts(self):
        """409; the original receipt and feed are untouched."""
        payload = self.event()
        self.send(payload)
        changed = self.event(
            measurement_summary={'count': 43, 'min': 101.5, 'max': 131.25}
        )
        response = self.send(changed)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'EVENT_ID_CONFLICT')
        self.assertEqual(FoundryShadowNotification.objects.get().payload, payload)
        self.assertEqual(self.feed().count(), 1)

    def test_database_enforces_producer_event_uniqueness(self):
        """The constraint, not the pre-check, is what guarantees one receipt."""
        from django.db import IntegrityError, transaction

        self.send()
        receipt = FoundryShadowNotification.objects.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            FoundryShadowNotification.objects.create(
                producer=receipt.producer,
                event_id=receipt.event_id,
                payload_sha256='0' * 64,
                payload={},
                schema_version='1.0',
                event_type=receipt.event_type,
                severity=receipt.severity,
                client=receipt.client,
                machine=receipt.machine,
                binding=receipt.binding,
                signal_display_name='x',
                observed_start=receipt.observed_start,
                observed_end=receipt.observed_end,
                generated_at=receipt.generated_at,
                first_delivery_id='x' * 8,
                correlation_id='x',
                feed_status=FeedStatus.NO_RECIPIENTS,
            )

    def test_lost_insert_race_is_answered_as_duplicate(self):
        """If the pre-check misses a concurrent winner, the constraint decides."""
        payload = self.event()
        self.send(payload)
        with patch(
            'foundry_notifications.services.FoundryShadowNotification.objects.filter'
        ) as filtered:
            # Pretend the pre-check saw nothing, as a concurrent loser would.
            filtered.return_value.exists.return_value = False
            filtered.return_value.update.return_value = 1
            response = self.send(payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'duplicate')
        self.assertEqual(FoundryShadowNotification.objects.count(), 1)
        self.assertEqual(self.feed().count(), 1)


class AuthenticationTest(ReceiverTestBase):
    """Only a signed, configured, active producer gets past authentication."""

    def post_raw(self, headers, body=None):
        """POST without producer signing."""
        body = body if body is not None else json.dumps(self.event()).encode()
        return self.client.generic('POST', URL, body, 'application/json', **headers)

    def test_missing_signature_is_401_with_challenge(self):
        """No credentials: 401 and the scheme in WWW-Authenticate."""
        response = self.post_raw({})
        self.assertError(response, 401, 'SIGNATURE_MISSING')
        self.assertIn('AIMMS-HMAC-SHA256', response['WWW-Authenticate'])

    def test_wrong_secret_unknown_producer_and_stale_time_are_401(self):
        """Each failure is a terse 401 with no hint of which secret was tried."""
        body = json.dumps(self.event()).encode()
        cases = [
            (self.signed_headers(body, secret='w' * 48), 'SIGNATURE_INVALID'),
            (self.signed_headers(body, producer='someone-else'), 'SIGNATURE_INVALID'),
            (
                self.signed_headers(body, timestamp=str(int(time.time()) - 301)),
                'TIMESTAMP_OUT_OF_WINDOW',
            ),
        ]
        tampered = self.signed_headers(body)
        cases.append((tampered, 'SIGNATURE_INVALID'))
        for headers, code in cases[:-1]:
            self.assertError(self.post_raw(headers, body), 401, code)
        # Same signature over a different body.
        self.assertError(self.post_raw(tampered, body + b' '), 401, 'SIGNATURE_INVALID')

    def test_unconfigured_secret_or_inactive_producer_fail_closed(self):
        """A ref missing from deployment config, or a disabled producer, is 401."""
        with override_settings(AIMMS_FOUNDRY_NOTIFICATION_SECRETS={}):
            self.assertError(self.send(), 401, 'SIGNATURE_INVALID')
        with override_settings(
            AIMMS_FOUNDRY_NOTIFICATION_SECRETS={SECRET_REF: 'short'}
        ):
            self.assertError(self.send(), 401, 'SIGNATURE_INVALID')
        self.producer.active = False
        self.producer.save()
        self.assertError(self.send(), 401, 'SIGNATURE_INVALID')

    def test_rotation_accepts_either_configured_secret(self):
        """Two refs may be valid at once; dropping the old one retires it."""
        self.producer.secret_refs = [SECRET_REF, NEXT_REF]
        self.producer.save()
        self.assertEqual(
            self.send(self.event(seed='a'), secret=NEXT_SECRET).status_code, 201
        )
        self.assertEqual(
            self.send(self.event(seed='b'), secret=SECRET).status_code, 201
        )
        self.producer.secret_refs = [NEXT_REF]
        self.producer.save()
        retired = self.send(self.event(seed='c'), secret=SECRET)
        self.assertEqual(retired.status_code, 401)
        self.assertEqual(retired.json()['code'], 'SIGNATURE_INVALID')

    def test_admin_session_cookie_is_not_a_credential(self):
        """A logged-in superuser browser session cannot post here."""
        self.client.force_login(self.operator)
        response = self.post_raw({})
        self.assertError(response, 401, 'SIGNATURE_MISSING')

    def test_user_api_token_is_not_a_credential(self):
        """A user API token is not accepted by this endpoint."""
        token = ApiToken.objects.create(user=self.operator, name='fixture')
        response = self.post_raw({'HTTP_AUTHORIZATION': f'Token {token.key}'})
        self.assertError(response, 401, 'SIGNATURE_MISSING')

    def test_producer_principal_reaches_no_other_endpoint(self):
        """Producer headers mean nothing to the rest of the API."""
        body = b''
        headers = self.signed_headers(body)
        response = self.client.get('/api/notifications/', **headers)
        self.assertIn(response.status_code, (401, 403))

    def test_flag_off_is_404_before_any_work(self):
        """Off: indistinguishable from a missing route, even with a valid signature."""
        with override_settings(AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED=False):
            response = self.send()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(FoundryShadowNotification.objects.count(), 0)

    def test_rate_limit_answers_429_with_retry_after(self):
        """The producer's own per-minute budget, keyed by identity."""
        self.producer.rate_limit_per_minute = 2
        self.producer.save()
        self.assertEqual(self.send(self.event(seed='r1')).status_code, 201)
        self.assertEqual(self.send(self.event(seed='r2')).status_code, 201)
        response = self.send(self.event(seed='r3'))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()['code'], 'RATE_LIMITED')
        self.assertGreater(int(response['Retry-After']), 0)


class ScopeTest(ReceiverTestBase):
    """Identifiers in the body select rows; they never grant access."""

    def test_relationships_are_verified_server_side(self):
        """Wrong client, machine, binding or tag: one undifferentiated 403."""
        cases = {
            'client of another tenant': self.event(client_id=self.other_tenant.pk),
            'machine not allowed': self.event(
                machine_id=self.sibling.pk,
                binding_id=self.sibling_binding.pk,
                signal={
                    'external_key': self.sibling_binding.external_key,
                    'display_name': 'x',
                    'unit': 'degC',
                },
            ),
            'machine of another client': self.event(
                machine_id=self.foreign.pk,
                client_id=self.other_tenant.pk,
                binding_id=self.foreign_binding.pk,
                signal={
                    'external_key': self.foreign_binding.external_key,
                    'display_name': 'x',
                    'unit': 'degC',
                },
            ),
            'binding of another machine': self.event(
                binding_id=self.sibling_binding.pk
            ),
            'unknown machine': self.event(machine_id=2_000_000_000),
            'tag does not match binding': self.event(
                signal={
                    'external_key': 'SOMETHING.ELSE',
                    'display_name': 'x',
                    'unit': 'degC',
                }
            ),
        }
        for label, payload in cases.items():
            with self.subTest(label):
                self.assertError(self.send(payload), 403, 'SCOPE_DENIED')
        self.assertEqual(self.feed().count(), 0)

    def test_inactive_binding_is_denied(self):
        """A retired channel cannot receive new candidates."""
        self.binding.active = False
        self.binding.save()
        self.assertError(self.send(), 403, 'SCOPE_DENIED')

    def test_body_producer_must_match_authenticated_producer(self):
        """The JSON producer field is checked against the signature, not trusted."""
        self.assertError(
            self.send(self.event(producer='foundry-other')),
            403,
            'PRODUCER_MISMATCH',
            'producer',
        )


class ContractTest(ReceiverTestBase):
    """Exactly contract 1.0, as a JSON object, within bounds."""

    def test_body_must_be_a_json_object(self):
        """Malformed JSON, a quoted JSON string, or an array: 400."""
        event = json.dumps(self.event())
        for body, code in [
            (b'{"schema_version": ', 'MALFORMED_BODY'),
            (json.dumps(event).encode(), 'BODY_NOT_OBJECT'),
            (b'[]', 'BODY_NOT_OBJECT'),
            (b'{"a": NaN}', 'MALFORMED_BODY'),
            (b'{"a": 1, "a": 2}', 'MALFORMED_BODY'),
        ]:
            with self.subTest(body=body[:20]):
                self.assertError(
                    self.send(None, body=body, idempotency_key='x'), 400, code
                )

    def test_wrapped_payload_is_rejected(self):
        """{"payload": "..."} is not the contract."""
        body = json.dumps({'payload': json.dumps(self.event())}).encode()
        self.assertError(
            self.send(None, body=body, idempotency_key='x'), 422, 'MISSING_FIELD'
        )

    def test_oversized_body_is_413_before_verification(self):
        """Bounded before it is read for the signature."""
        body = b'{"pad": "' + b'x' * 20_000 + b'"}'
        self.assertError(
            self.send(None, body=body, idempotency_key='x'), 413, 'BODY_TOO_LARGE'
        )

    def test_content_type_must_be_json(self):
        """Signed but not JSON-typed: 415."""
        self.assertError(
            self.send(self.event(), content_type='text/plain'),
            415,
            'UNSUPPORTED_MEDIA_TYPE',
        )

    def test_idempotency_key_must_equal_event_id(self):
        """Missing or different Idempotency-Key: 400."""
        payload = self.event()
        response = self.client.generic(
            'POST',
            URL,
            json.dumps(payload).encode(),
            'application/json',
            **self.signed_headers(json.dumps(payload).encode()),
        )
        self.assertError(response, 400, 'IDEMPOTENCY_KEY_REQUIRED')
        self.assertError(
            self.send(payload, idempotency_key='f' * 64),
            400,
            'IDEMPOTENCY_KEY_MISMATCH',
        )

    def test_invalid_fields_are_422(self):
        """Enums, constants, types, finiteness, ordering, time zones, unknown keys."""
        event = self.event()
        thresholds = dict(event['thresholds'], warn_max=1e400)
        cases = [
            ({'schema_version': '2.0'}, 'UNSUPPORTED_SCHEMA_VERSION', 'schema_version'),
            ({'mode': 'LIVE'}, 'INVALID_VALUE', 'mode'),
            ({'recorded': 1}, 'INVALID_VALUE', 'recorded'),
            ({'event_type': 'alarm'}, 'INVALID_VALUE', 'event_type'),
            ({'severity': 'critical'}, 'INVALID_VALUE', 'severity'),
            ({'event_id': 'A' * 64}, 'INVALID_EVENT_ID', 'event_id'),
            ({'machine_id': True}, 'INVALID_IDENTIFIER', 'machine_id'),
            ({'machine_id': '102'}, 'INVALID_IDENTIFIER', 'machine_id'),
            ({'extra': 1}, 'UNKNOWN_FIELD', 'extra'),
            (
                {
                    'observed_window': {
                        'start': '2025-07-12T08:00:00Z',
                        'end': '2025-07-12T07:00:00Z',
                    }
                },
                'WINDOW_ORDER',
                'observed_window',
            ),
            (
                {
                    'observed_window': {
                        'start': '2025-07-12T08:00:00',
                        'end': '2025-07-12T09:00:00Z',
                    }
                },
                'INVALID_TIMESTAMP',
                'observed_window.start',
            ),
            (
                {'measurement_summary': {'count': 0, 'min': 1, 'max': 2}},
                'INVALID_COUNT',
                'measurement_summary.count',
            ),
            (
                {'measurement_summary': {'count': 1, 'min': 3, 'max': 2}},
                'SUMMARY_ORDER',
                'measurement_summary',
            ),
            ({'thresholds': thresholds}, 'INVALID_NUMBER', 'thresholds.warn_max'),
            (
                {
                    'evidence_limits': dict(
                        event['evidence_limits'], confirmed_fault=True
                    )
                },
                'INVALID_VALUE',
                'evidence_limits.confirmed_fault',
            ),
            (
                {
                    'evidence_limits': dict(
                        event['evidence_limits'], voting_confirmed=False
                    )
                },
                'INVALID_VALUE',
                'evidence_limits.voting_confirmed',
            ),
            (
                {'generated_at': '2999-01-01T00:00:00Z'},
                'GENERATED_IN_FUTURE',
                'generated_at',
            ),
            (
                {'signal': dict(event['signal'], display_name='x' * 201)},
                'FIELD_TOO_LONG',
                'signal.display_name',
            ),
        ]
        for overrides, code, field in cases:
            with self.subTest(field=field, code=code):
                payload = self.event(**overrides)
                body = json.dumps(payload).encode()
                if b'Infinity' in body:
                    # json.dumps writes 1e400 as Infinity, which is not JSON.
                    self.assertError(
                        self.send(payload, body=body), 400, 'MALFORMED_BODY'
                    )
                    continue
                self.assertError(self.send(payload, body=body), 422, code, field)

    def test_historical_window_is_not_an_auth_freshness_check(self):
        """A window years old is accepted; only the attempt timestamp is bounded."""
        payload = self.event(
            observed_window={
                'start': '2019-01-01T00:00:00Z',
                'end': '2019-01-01T01:00:00Z',
            }
        )
        self.assertEqual(self.send(payload).status_code, 201)


class FeedPermissionTest(ReceiverTestBase):
    """Who sees it, and that read/dismiss stay inside normal permissions."""

    def test_only_role_and_client_grant_receive_it(self):
        """The operator only; not another client's user, not a role-less user."""
        self.send()
        self.assertEqual(
            list(self.feed().values_list('user__username', flat=True)), ['operator']
        )
        for user, expected in (
            (self.operator, 1),
            (self.elsewhere, 0),
            (self.visitor, 0),
        ):
            self.client.force_login(user)
            listed = self.client.get(
                '/api/notifications/', {'category': CATEGORY}
            ).json()
            self.assertEqual(len(listed), expected, user.username)

    def test_read_and_delete_are_the_owners_alone(self):
        """Another user cannot read-mark or delete the operator's entry."""
        self.send()
        entry = self.feed().get()
        self.client.force_login(self.elsewhere)
        url = f'/api/notifications/{entry.pk}/'
        self.assertEqual(
            self.client.patch(
                url, {'read': True}, content_type='application/json'
            ).status_code,
            404,
        )
        entry.refresh_from_db()
        self.assertFalse(entry.read)
        self.client.force_login(self.operator)
        self.assertEqual(
            self.client.patch(
                url, {'read': True}, content_type='application/json'
            ).status_code,
            200,
        )
        entry.refresh_from_db()
        self.assertTrue(entry.read)
        # Reading it changes nothing about what was accepted.
        self.assertEqual(
            FoundryShadowNotification.objects.get().feed_recipient_count, 1
        )

    def test_own_opt_out_is_separate_from_alarm_notifications(self):
        """Silencing alarms does not silence this channel, and vice versa."""
        InvenTreeUserSetting.set_setting(
            'NOTIFY_MACHINE_ALARMS', False, user=self.operator
        )
        self.assertEqual(self.send(self.event(seed='x1')).status_code, 201)
        self.assertEqual(self.feed('operator').count(), 1)
        InvenTreeUserSetting.set_setting(
            'NOTIFY_FOUNDRY_SHADOW_CANDIDATES', False, user=self.operator
        )
        self.assertEqual(self.send(self.event(seed='x2')).status_code, 201)
        self.assertEqual(self.feed('operator').count(), 1)
        receipt = FoundryShadowNotification.objects.get(
            event_id=hashlib.sha256(b'x2').hexdigest()
        )
        # Accepted and durable, but honestly recorded as reaching nobody.
        self.assertEqual(receipt.feed_status, FeedStatus.NO_RECIPIENTS)
        self.assertEqual(receipt.feed_recipient_count, 0)

    def test_feed_method_unavailable_commits_nothing(self):
        """No acknowledgement without the feed write: 503, retryable, no receipt."""
        from plugin import registry

        with patch.object(registry, 'get_plugin', return_value=None):
            response = self.send()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'FEED_UNAVAILABLE')
        self.assertEqual(response['Retry-After'], '30')
        self.assertEqual(FoundryShadowNotification.objects.count(), 0)
        self.assertEqual(self.send().status_code, 201)


class ProducerCommandTest(ReceiverTestBase):
    """Producer setup never handles secret values and keeps scope consistent."""

    def test_command_scopes_a_producer_and_reports_resolution_only(self):
        """Machines must belong to the client; output never contains a secret."""
        from io import StringIO

        out = StringIO()
        call_command(
            'foundry_notification_producer',
            'second-producer',
            '--client-code',
            self.tenant.code,
            '--machine',
            str(self.pump.pk),
            '--secret-ref',
            SECRET_REF,
            stdout=out,
        )
        text = out.getvalue()
        self.assertIn(f'secret_ref: {SECRET_REF} resolves=True', text)
        self.assertNotIn(SECRET, text)
        with self.assertRaises(CommandError):
            call_command(
                'foundry_notification_producer',
                'third-producer',
                '--client-code',
                self.tenant.code,
                '--machine',
                str(self.foreign.pk),
                '--secret-ref',
                SECRET_REF,
                stdout=StringIO(),
            )
        with override_settings(AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED=False):
            with self.assertRaises(CommandError):
                call_command('foundry_notification_producer', PRODUCER, '--show')
