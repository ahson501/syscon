from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Deviation(models.Model):
    class Severity(models.TextChoices):
        MINOR = 'MINOR', 'Minor'
        MAJOR = 'MAJOR', 'Major'
        CRITICAL = 'CRITICAL', 'Critical'

    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        INVESTIGATING = 'INVESTIGATING', 'Under Investigation'
        CAPA_PENDING = 'CAPA_PENDING', 'CAPA Pending'
        CLOSED = 'CLOSED', 'Closed'

    dev_number = models.CharField(max_length=40, unique=True)
    batch_record = models.ForeignKey(
        'mes.BatchRecord',
        on_delete=models.PROTECT,
        related_name='deviations',
        null=True,
        blank=True,
    )
    severity = models.CharField(max_length=15, choices=Severity.choices, default=Severity.MINOR)
    description = models.TextField()
    root_cause = models.TextField(blank=True)
    capa_plan = models.TextField(blank=True, help_text='Corrective and Preventive Action plan')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)

    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='reported_deviations',
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='closed_deviations',
    )
    reported_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-reported_at']

    def __str__(self):
        return f"{self.dev_number} [{self.severity}] — {self.status}"

    def clean(self):
        if self.status == self.Status.CLOSED and not self.root_cause:
            raise ValidationError("A root cause must be documented before closing a deviation.")


class BatchRelease(models.Model):
    """Formal QA/QP Batch Release or Rejection (21 CFR Part 11)."""
    class Decision(models.TextChoices):
        HOLD = 'HOLD', 'On Hold'
        RELEASED = 'RELEASED', 'Released for Distribution'
        REJECTED = 'REJECTED', 'Rejected'

    batch_record = models.OneToOneField(
        'mes.BatchRecord',
        on_delete=models.PROTECT,
        related_name='release',
    )
    coa = models.ForeignKey(
        'LIMS.CertificateOfAnalysis',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='batch_releases',
        help_text='Approved finished-product CoA from LIMS',
    )
    e_signature = models.ForeignKey(
        'LIMS.ElectronicSignature',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='batch_releases',
        help_text='21 CFR Part 11 electronic signature for final release decision',
    )
    decision = models.CharField(max_length=15, choices=Decision.choices, default=Decision.HOLD)
    remarks = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='batch_releases',
    )
    decided_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-decided_at']

    def __str__(self):
        return f"{self.batch_record.production_order.batch_number} — {self.decision}"

    def clean(self):
        if self.decision == self.Decision.RELEASED:
            # Gate 1: No open Major/Critical deviations allowed
            open_devs = self.batch_record.deviations.exclude(
                status=Deviation.Status.CLOSED
            ).filter(
                severity__in=[Deviation.Severity.MAJOR, Deviation.Severity.CRITICAL]
            )
            if open_devs.exists():
                raise ValidationError(
                    "Cannot release batch while Major or Critical deviations remain open."
                )
            # Gate 2: Require an approved CoA
            if not self.coa:
                raise ValidationError("A LIMS Certificate of Analysis (CoA) is required to release a batch.")
            if self.coa.is_revoked:
                raise ValidationError("The attached CoA has been revoked and cannot be used for release.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
        # Close the eBMR when QA issues a final decision
        if self.decision in (self.Decision.RELEASED, self.Decision.REJECTED):
            br = self.batch_record
            br.status = br.Status.CLOSED
            if not br.completed_at:
                br.completed_at = timezone.now()
            br.save(update_fields=['status', 'completed_at'])