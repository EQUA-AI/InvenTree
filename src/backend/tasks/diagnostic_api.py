"""Native session-only closeout annotations and restricted first-result audit. Not AI tools."""

from dataclasses import asdict

from django.core.exceptions import PermissionDenied
from django.http import Http404
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from tasks.diagnostic_policy import audit_enabled, findings_enabled
from tasks.services import diagnostic_audit, verified_findings


class Attestation(serializers.Serializer):
    closeout_id = serializers.IntegerField(min_value=1)
    expected_version = serializers.IntegerField(min_value=0)
    evidence_reference = serializers.CharField(max_length=4096, trim_whitespace=False)
    confirmed_cause = serializers.CharField(max_length=240, trim_whitespace=False)
    corrective_action = serializers.CharField(max_length=240, trim_whitespace=False)
    outcome = serializers.CharField(max_length=240, trim_whitespace=False)

    def validate(self, attrs):
        if type(self.initial_data) is not dict or set(self.initial_data) != set(
            self.fields
        ):
            raise serializers.ValidationError('Supply only the reviewed fields.')
        for field in ('confirmed_cause', 'corrective_action', 'outcome'):
            v = self.initial_data[field]
            if (
                type(v) is not str
                or not v.isprintable()
                or not v.strip()
                or v != v.strip()
            ):
                raise serializers.ValidationError(
                    'Use a nonempty single line per finding field.'
                )
        return attrs


class NativeSessionOnly(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]
    http_method_names = ['get', 'post', 'head', 'options']
    schema = None

    def dispatch(self, request, *args, **kwargs):
        if not self.gate():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        result = super().finalize_response(request, response, *args, **kwargs)
        result['Cache-Control'] = 'private, no-store'
        result['Referrer-Policy'] = 'no-referrer'
        return result


class CloseoutFindings(NativeSessionOnly):
    gate = staticmethod(findings_enabled)

    def get(self, request, pk):
        from ai.core.integrations.foundry.diagnostic_provenance import session_actor

        try:
            actor = session_actor(request)
            work = verified_findings.work_for(actor, pk)
            closeout = getattr(work, 'structured_closeout', None)
            records = verified_findings.prior_findings(actor, work)
            return Response(
                {
                    'work_order_id': pk,
                    'closeout_id': closeout.pk if closeout else None,
                    'expected_version': work.lifecycle_version,
                    'may_verify': verified_findings.can_verify(actor, work, closeout),
                    'findings': [asdict(row) for row in records],
                }
            )
        except Exception:
            raise Http404 from None

    def post(self, request, pk):
        from ai.core.integrations.foundry.diagnostic_provenance import session_actor
        from tasks.permissions import require_permission

        # Do not parse a proof/return validation errors as an existence oracle for foreign Work.
        try:
            actor = session_actor(request)
            verified_findings.work_for(actor, pk)
        except Exception:
            raise Http404 from None
        require_permission(actor, verified_findings.VERIFY_CLOSEOUT)
        form = Attestation(data=request.data)
        form.is_valid(raise_exception=True)
        try:
            finding, created = verified_findings.attest(
                request, pk, form.validated_data
            )
        except verified_findings.FindingConflict:
            return Response(
                {'detail': 'Finding or closeout version conflict.'}, status=409
            )
        except PermissionDenied:
            raise
        except Exception:
            # Never echo a proof, broker rejection or existence of a foreign turn/package.
            raise Http404 from None
        return Response({'finding_id': finding}, status=201 if created else 200)


class DiagnosticAudit(NativeSessionOnly):
    gate = staticmethod(audit_enabled)

    def get(self, request, turn_id):
        try:
            return Response(diagnostic_audit.access(request, turn_id))
        except Exception:
            raise Http404 from None

    def post(self, request, turn_id):
        try:
            data = request.data
            if (
                type(data) is not dict
                or set(data) != {'response_id', 'feedback'}
                or data['feedback'] not in diagnostic_audit.FEEDBACK
                or type(data['response_id']) is not str
                or len(data['response_id']) != 64
            ):
                raise Http404
            diagnostic_audit.access(
                request,
                turn_id,
                feedback=data['feedback'],
                response_id=data['response_id'],
            )
        except Exception:
            raise Http404 from None
        return Response(status=204)
