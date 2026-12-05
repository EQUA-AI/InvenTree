"""Native provenance only. Neither table is a telemetry store or a source of commands."""

from django.conf import settings
from django.db import models


class VerifiedTechnicianFinding(models.Model):
    """One explicit human attestation for this completed closeout and occurrence."""

    closeout = models.ForeignKey(
        'tasks.WorkOrderCloseout',
        on_delete=models.CASCADE,
        related_name='diagnostic_findings',
    )
    anomaly = models.ForeignKey(
        'assets.MachineAnomaly', on_delete=models.CASCADE, related_name='+'
    )
    # Authorization coordinates at capture. Moving the machine/Work is not a transfer.
    client_pk = models.PositiveBigIntegerField()
    machine_pk = models.PositiveBigIntegerField()
    work_customer_pk = models.PositiveBigIntegerField(null=True)
    evidence_package_id = models.CharField(max_length=64)
    confirmed_cause = models.CharField(max_length=240)
    corrective_action = models.CharField(max_length=240)
    outcome = models.CharField(max_length=240)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+'
    )
    verified_at = models.DateTimeField(auto_now_add=True)
    closeout_version = models.PositiveBigIntegerField()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError(
                'A verified finding is an immutable historical attestation.'
            )
        return super().save(*args, **kwargs)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=('closeout', 'anomaly'), name='tasks_finding_closure_anomaly'
            )
        ]


class DiagnosticTurnAudit(models.Model):
    """First scoped diagnostic result only. No question, package body, prompt or document text."""

    turn = models.OneToOneField(
        'aichat.ChatTurn', primary_key=True, on_delete=models.CASCADE, related_name='+'
    )
    anomaly = models.ForeignKey(
        'assets.MachineAnomaly', on_delete=models.CASCADE, related_name='+'
    )
    client_pk = models.PositiveBigIntegerField(db_index=True)
    machine_pk = models.PositiveBigIntegerField()
    selection = models.JSONField()
    native_sources = models.JSONField(default=list)
    scope_stamp = models.CharField(max_length=64)
    grant_stamp = models.CharField(max_length=64, blank=True)
    correlation_id = models.CharField(max_length=64)
    evidence_package_id = models.CharField(max_length=64, blank=True)
    schema_version = models.PositiveSmallIntegerField(default=1)
    policy_version = models.CharField(max_length=64)
    model_version = models.CharField(max_length=48)
    prompt_version = models.CharField(max_length=48)
    tool_versions = models.JSONField(default=dict)
    cited_response = models.JSONField(default=dict)
    citation_validation_result = models.CharField(max_length=32)
    retrieval_degraded = models.BooleanField(null=True)
    latency_ms = models.PositiveIntegerField()
    technician_feedback = models.CharField(max_length=24, blank=True)
    technician_feedback_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        default_permissions = ()
