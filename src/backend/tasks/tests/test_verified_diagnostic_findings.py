"""Native closeout / retained audit witnesses. Only run on the joined synthetic DB."""

from datetime import timedelta

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from tasks.diagnostic_policy import audit_policy, authorized_until
from tasks.tests.closeout_fixtures import CloseoutEnvMixin


class DarkEndpoints(SimpleTestCase):
    def test_dark_before_auth_or_database(self):
        client = APIClient()
        for url in (
            '/api/tasks/work-orders/888/closeout/verified-findings/',
            '/api/tasks/diagnostic-audits/turn-synthetic/',
        ):
            for method in ('get', 'post'):
                self.assertEqual(getattr(client, method)(url).status_code, 404)


class AgreementTests(SimpleTestCase):
    @override_settings(
        AIMMS_DIAGNOSTIC_AUDIT_ENABLED=True,
        AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED=True,
        AIMMS_DIAGNOSTIC_AUDIT_POLICIES='{"7":{"version":"synthetic-v1","seconds":90,"valid_until":"2099-01-01T00:00:00Z"}}',
    )
    def test_only_selected_client_and_shorter_clock(self):
        start = timezone.now()
        policy = audit_policy(7)
        self.assertIsNone(audit_policy(8))
        self.assertEqual(
            authorized_until(start, start + timedelta(seconds=200), policy),
            start + timedelta(seconds=90),
        )
        self.assertEqual(
            authorized_until(start, start + timedelta(seconds=30), policy),
            start + timedelta(seconds=30),
        )
        with self.settings(AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED=False):
            self.assertIsNone(audit_policy(7))


class FindingBoundaryTests(CloseoutEnvMixin, TestCase):
    @override_settings(
        AIMMS_WORK_ORDERS_ENABLED=True,
        AIMMS_CLOSEOUT_WIZARD_ENABLED=True,
        AIMMS_VERIFIED_FINDINGS_ENABLED=True,
    )
    def test_anonymous_then_shared_work_does_not_grant_machine(self):
        self.build_env()
        outsider = self.make_scoped_user(
            'synthetic-other', permissions=('verify_closeout',)
        )
        url = f'/api/tasks/work-orders/{self.work_order.pk}/closeout/verified-findings/'
        c = APIClient()
        self.assertIn(c.get(url).status_code, (401, 403))
        c.force_login(outsider)
        with self.settings(AIMMS_MAINTENANCE_SCOPE_RESOLVER=None):
            self.assertEqual(c.get(url).status_code, 404)
            self.assertEqual(
                c.post(url, {'verified_by': outsider.pk}, format='json').status_code,
                404,
            )


@override_settings(
    AIMMS_WORK_ORDERS_ENABLED=True,
    AIMMS_CLOSEOUT_WIZARD_ENABLED=True,
    AIMMS_VERIFIED_FINDINGS_ENABLED=True,
    AIMMS_CLOSEOUT_VERIFY_POLICY='supervisor',
    AIMMS_CLOSEOUT_VERIFY_SEPARATION=True,
    AIMMS_DIAGNOSTIC_CAPABILITY_RESOLVER='repair.diagnostic_scope.single_site_diagnostic_capability_resolver',
    AIMMS_MACHINE_AI_READ_ENABLED=True,
    AIMMS_MAINTENANCE_SCOPE_RESOLVER='tasks.scope.granted_client_scope_resolver',
)
class NativeProvenanceTests(CloseoutEnvMixin, TestCase):
    def setUp(self):
        import time
        from types import SimpleNamespace as NS
        from unittest.mock import patch
        from ai.core.auth import principal_for_user
        from ai.core.config import get_settings
        from ai.core.integrations.foundry import (
            evidence_client,
            evidence_scope,
            evidence_transport,
        )
        from ai.core.integrations.foundry.diagnostic_provenance import issue_link
        from ai.core.integrations.foundry.evidence_view import RAIL, reference
        from aichat.models import ChatMessage, ChatThread, ChatTurn, TurnState
        from aichat.services.threads import scope_fingerprint
        from assets.health_models import MachineAnomaly
        from assets.models import ClientScopeGrant
        from tasks.workorder_models import WorkOrderCloseout

        self.build_env(lifecycle='completed')
        self.verifier = self.make_scoped_user(
            'synthetic-diagnostic-verifier', permissions=('verify_closeout',)
        )
        ClientScopeGrant.objects.create(user=self.verifier, client=self.tenant)
        self.assertNotEqual(self.verifier.pk, self.actor.pk)
        self.closure = WorkOrderCloseout.objects.create(
            work_order=self.work_order,
            completed_by=self.actor,
            completed_at=timezone.now(),
            action='Inspected',
            result='Observed',
            verification_summary='Synthetic closeout',
            content_hash='a' * 64,
        )
        self.anomaly = MachineAnomaly.objects.create(
            machine=self.machine,
            work_order=self.work_order,
            title='Synthetic diagnostic',
            fingerprint='synthetic-diagnostic',
            first_observed_at=timezone.now(),
            last_observed_at=timezone.now(),
        )
        cfg = get_settings().model_copy(
            update={
                'single_site_policy_key': 'synthetic-site',
                'foundry_diagnostic_evidence_enabled': True,
                'feature_wf1_diagnostics': True,
                'evidence_gate_mode': 'enforce',
                'foundry_diagnostic_payload_retention_enabled': False,
                'foundry_diagnostic_inventory_environment': 'synthetic',
                'foundry_diagnostic_binding_namespace': 'synthetic',
            }
        )
        self.enterContext(patch('ai.core.config.get_settings', return_value=cfg))
        self.p = principal_for_user(self.verifier, method='django_session')
        thread = ChatThread.objects.create(
            owner=self.verifier,
            scope_key=self.p.scope,
            scope_hash=scope_fingerprint(self.p.scope),
        )
        selection = evidence_scope.Selection(
            thread.pk,
            self.machine.pk,
            self.anomaly.pk,
            self.machine.updated_at.isoformat(),
            0,
            0,
            False,
        )
        self.root = evidence_scope._domain_root(self.p, selection)
        expires = int(time.time()) + 180
        self.turn_id = 'synthetic-provenance-turn'
        ref = {
            'v': 1,
            'ref': reference(self.root, thread.pk, self.turn_id, expires),
            'expires': expires,
        }
        chats = [
            ChatMessage.objects.create(
                thread=thread,
                sequence=seq,
                role=role,
                content='Synthetic reference only',
            )
            for seq, role in enumerate(('user', 'assistant'), 1)
        ]
        from uuid import uuid4

        self.correlation = str(uuid4())
        self.turn = ChatTurn.objects.create(
            id=self.turn_id,
            correlation_id=self.correlation,
            thread=thread,
            input_message=chats[0],
            output_message=chats[1],
            modality='text',
            request_fingerprint='f' * 64,
            idempotency_key='synthetic',
            state=TurnState.COMPLETE,
            completed_at=timezone.now(),
            canonical_result={'workflow_used': RAIL, '_diagnostic_read_ref': ref},
        )
        grant = NS(
            subject=self.p.subject,
            endpoint='synthetic',
            revision='r',
            cut='c',
            credential_epoch='e',
            history=None,
            pre_breach=None,
            bindings=frozenset(),
            signals=frozenset(),
            series=frozenset(),
            orders=frozenset(),
            priors=frozenset(),
            expires=expires,
        )
        self.grant = grant
        self.enterContext(
            patch.object(evidence_transport, 'delegation', return_value=grant)
        )
        self.remote = NS(
            root=self.root,
            authority=evidence_client._key(grant),
            grant_expires=expires,
            projection=NS(package='a' * 64, expires_ns=expires * 10**9),
        )
        link = issue_link(self.p, self.root, self.turn_id, ref, self.remote)
        self.url = (
            f'/api/tasks/work-orders/{self.work_order.pk}/closeout/verified-findings/'
        )
        self.audit_url = f'/api/tasks/diagnostic-audits/{self.turn_id}/'
        self.payload = {
            'confirmed_cause': 'Test fixture misaligned',
            'corrective_action': 'Aligned the fixture',
            'outcome': 'Alignment confirmed',
            'evidence_reference': link['reference'],
            'closeout_id': self.closure.pk,
            'expected_version': self.work_order.lifecycle_version,
        }
        self.api = APIClient()
        self.api.force_login(self.verifier)

    def test_human_record_then_scoped_diagnostic_prior_without_work_effects(self):
        from ai.core.reasoning.diagnostic_context import verified_history_context
        from tasks.diagnostic_models import (
            DiagnosticTurnAudit,
            VerifiedTechnicianFinding,
        )

        self.assertTrue(self.api.get(self.url).data['may_verify'])
        before = (self.work_order.lifecycle_version, self.work_order.events.count())
        self.assertEqual(
            self.api.post(self.url, self.payload, format='json').status_code, 201
        )
        self.assertEqual(
            self.api.post(self.url, self.payload, format='json').status_code, 200
        )
        self.assertEqual(
            self.api.post(
                self.url,
                {**self.payload, 'outcome': 'A different account'},
                format='json',
            ).status_code,
            409,
        )
        saved = VerifiedTechnicianFinding.objects.get()
        self.assertEqual(
            (saved.anomaly_id, saved.evidence_package_id, saved.verified_by_id),
            (self.anomaly.pk, 'a' * 64, self.verifier.pk),
        )
        self.assertIsNotNone(saved.verified_at)
        ctx = verified_history_context(self.p, self.root, self.verifier, set(), ())
        self.assertEqual(
            [f.confirmed_cause for f in ctx.verified_prior_findings],
            [self.payload['confirmed_cause']],
        )
        self.assertFalse(DiagnosticTurnAudit.objects.exists())
        self.work_order.refresh_from_db()
        self.assertEqual(
            (self.work_order.lifecycle_version, self.work_order.events.count()), before
        )
        self.closure.refresh_from_db()
        self.assertIsNone(self.closure.verified_by_id)

    def test_revoked_grant_and_unreviewed_work_version_do_not_write(self):
        from tasks.diagnostic_models import VerifiedTechnicianFinding

        self.assertEqual(
            self.api.post(
                self.url,
                {
                    **self.payload,
                    'expected_version': self.work_order.lifecycle_version + 1,
                },
                format='json',
            ).status_code,
            409,
        )
        self.grant.credential_epoch = 'rotated'
        self.assertEqual(
            self.api.post(self.url, self.payload, format='json').status_code, 404
        )
        self.assertFalse(VerifiedTechnicianFinding.objects.exists())

    def test_later_occurrence_requires_both_confirmed_history_parents(self):
        from dataclasses import replace

        from ai.core.integrations.foundry.evidence_scope import _domain_root
        from ai.core.reasoning.diagnostic_context import verified_history_context
        from assets.health_models import MachineAnomaly

        self.assertEqual(
            self.api.post(self.url, self.payload, format='json').status_code, 201
        )
        later = MachineAnomaly.objects.create(
            machine=self.machine,
            title='Later synthetic occurrence',
            fingerprint='synthetic-later',
            first_observed_at=timezone.now(),
            last_observed_at=timezone.now(),
        )
        root = _domain_root(self.p, replace(self.root.selection, anomaly_id=later.pk))
        self.assertIsNone(root.linked_order)
        work_ids, anomaly_ids = {self.work_order.pk}, {self.anomaly.pk}
        for orders, priors in ((work_ids, set()), (set(), anomaly_ids)):
            self.assertIsNone(
                verified_history_context(self.p, root, self.verifier, orders, priors)
            )
        ctx = verified_history_context(
            self.p, root, self.verifier, work_ids, anomaly_ids
        )
        self.assertEqual(
            [
                (f.work_order_id, f.anomaly_id, f.evidence_package_id, f.outcome)
                for f in ctx.verified_prior_findings
            ],
            [(self.work_order.pk, self.anomaly.pk, 'a' * 64, self.payload['outcome'])],
        )

    def test_audit_minimization_first_render_feedback_scope_then_expiry(self):
        import json, time
        from dataclasses import replace
        from unittest.mock import patch
        from ai.core.integrations.foundry.evidence_claims import OBS, Claim
        from ai.core.integrations.foundry.evidence_view import View
        from django.contrib.auth.models import Permission
        from tasks.diagnostic_models import DiagnosticTurnAudit
        from tasks.services.diagnostic_audit import begin, purge, seal

        package = self.remote.projection.package
        claim = Claim(
            OBS, 'synthetic private label', package + '#/trigger_measurements/0/value'
        )
        view = View(
            'AVAILABLE',
            'synthetic private response',
            int((time.time() + 15) * 1000),
            (claim,),
            package,
        )
        policies = json.dumps(
            {
                str(self.tenant.pk): {
                    'version': 'exercise-v1',
                    'seconds': 60,
                    'valid_until': '2099-01-01T00:00:00Z',
                }
            }
        )
        with self.settings(
            AIMMS_DIAGNOSTIC_AUDIT_POLICIES=policies,
            AIMMS_DIAGNOSTIC_AUDIT_ENABLED=True,
            AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED=True,
        ):
            # Only the request lifetime and remote grant are injected. ORM, native parent checks,
            # real session transport on audit/feedback, expiry and deletion are not mocks.
            with patch('ai.core.auth.current_ai_read_active', return_value=True):
                begin(self.p, self.root, self.turn_id)
                ref = seal(
                    self.p,
                    self.root,
                    self.turn_id,
                    view,
                    self.remote.authority,
                    1,
                    time.monotonic() + 5,
                )
                self.assertIsNotNone(ref)
                self.assertIsNone(
                    seal(
                        self.p,
                        self.root,
                        self.turn_id,
                        replace(view, message='a changed read'),
                        self.remote.authority,
                        2,
                        time.monotonic() + 5,
                    )
                )
            self.assertEqual(self.api.get(self.audit_url).status_code, 404)
            self.assertEqual(
                self.api.post(
                    self.audit_url,
                    {'response_id': ref, 'feedback': 'helpful'},
                    format='json',
                ).status_code,
                204,
            )
            self.verifier.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label='tasks', codename='view_closeout_audit'
                )
            )
            response = self.api.get(self.audit_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['cited_response']['response_id'], ref)
            self.assertEqual(response.data['correlation_id'], self.correlation)
            self.assertEqual(
                response.data['cited_response']['claims'][0]['sources'],
                ['/trigger_measurements/0/value'],
            )
            self.assertNotIn(
                'synthetic private', json.dumps(response.data, default=str)
            )
            self.assertEqual(response.data['technician_feedback'], 'helpful')
            self.assertIsNotNone(response.data['technician_feedback_at'])
            self.assertEqual(
                self.api.post(
                    self.audit_url,
                    {'response_id': ref, 'feedback': 'needs_review'},
                    format='json',
                ).status_code,
                404,
            )
            self.api.force_login(self.actor)
            self.assertEqual(self.api.get(self.audit_url).status_code, 404)
            self.api.force_login(self.verifier)
            self.assertEqual(self.api.get(self.audit_url).status_code, 200)
            # Broken configuration withholds reads without becoming a global early delete.
            with self.settings(AIMMS_DIAGNOSTIC_AUDIT_POLICIES='{'):
                self.assertEqual(self.api.get(self.audit_url).status_code, 404)
                self.assertEqual(purge(), 0)
            self.assertEqual(self.api.get(self.audit_url).status_code, 200)
            # Check explicit withdrawal and the original hard deadline independently.
            from django.db import transaction

            with (
                transaction.atomic(),
                self.settings(AIMMS_DIAGNOSTIC_AUDIT_POLICIES='{}'),
            ):
                self.assertEqual(self.api.get(self.audit_url).status_code, 404)
                self.assertEqual(purge(), 1)
                self.assertFalse(DiagnosticTurnAudit.objects.exists())
                transaction.set_rollback(True)
            DiagnosticTurnAudit.objects.filter(turn=self.turn).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
            self.assertEqual(self.api.get(self.audit_url).status_code, 404)
            with self.settings(AIMMS_DIAGNOSTIC_AUDIT_ENABLED=False):
                self.assertEqual(purge(), 1)
            self.assertFalse(DiagnosticTurnAudit.objects.exists())
