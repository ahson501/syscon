import uuid
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class MaterialLot(models.Model):
    class Status(models.TextChoices):
        QUARANTINE = 'QUARANTINE', 'Quarantine (Pending QC)'
        APPROVED = 'APPROVED', 'Approved (Released for Production)'
        REJECTED = 'REJECTED', 'Rejected'
        CONSUMED = 'CONSUMED', 'Consumed'
        EXPIRED = 'EXPIRED', 'Expired'

    lot_number = models.CharField(max_length=50, unique=True)
    material = models.ForeignKey('erp.Material', on_delete=models.PROTECT, related_name='lots')
    po_line = models.ForeignKey('erp.PurchaseOrderLine', on_delete=models.PROTECT, null=True, blank=True, related_name='lots')
    supplier_lot = models.CharField(max_length=80, blank=True)
    qty_received = models.DecimalField(max_digits=12, decimal_places=3)
    qty_available = models.DecimalField(max_digits=12, decimal_places=3)
    mfg_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    bin_location = models.CharField(max_length=60, default='Q-ZONE-01')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUARANTINE)
    qr_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    # Link to LIMS Sample / Batch created on receipt (nullable so WMS works loosely coupled)
    lims_sample_ref = models.CharField(max_length=80, blank=True, help_text='LIMS Sample ID assigned for QC testing')

    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='received_lots')
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_at']

    def __str__(self):
        return f"{self.lot_number} — {self.material.code} [{self.status}]"

    def clean(self):
        if self.po_line and not self.po_line.purchase_order.supplier.is_valid_approved:
            raise ValidationError("Cannot receive material from an unapproved or expired supplier.")
        if self.expiry_date and self.expiry_date <= timezone.localdate():
            raise ValidationError("Expiry date must be in the future.")

    @property
    def is_usable_for_production(self):
        if self.status != self.Status.APPROVED:
            return False
        if self.expiry_date and self.expiry_date <= timezone.localdate():
            return False
        return self.qty_available > 0


class StockTransaction(models.Model):
    """Immutable inventory ledger for 21 CFR Part 11 traceability."""
    class TxType(models.TextChoices):
        RECEIPT = 'IN', 'Goods Receipt'
        ISSUE = 'ISSUE', 'Issued to Production'
        RETURN = 'RETURN', 'Returned from Production'
        DISPATCH = 'DISPATCH', 'Customer Dispatch'
        ADJUST = 'ADJUST', 'QA / Inventory Adjustment'
        REJECT = 'REJECT', 'Moved to Reject Cage'

    lot = models.ForeignKey(MaterialLot, on_delete=models.PROTECT, related_name='transactions')
    tx_type = models.CharField(max_length=15, choices=TxType.choices)
    qty = models.DecimalField(max_digits=12, decimal_places=3)
    reference = models.CharField(max_length=100, blank=True, help_text='PO#, Production Order#, or Dispatch#')
    reason = models.CharField(max_length=255, blank=True)
    performed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.tx_type} {self.qty} — {self.lot.lot_number}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError("StockTransaction records are immutable and cannot be modified.")
        super().save(*args, **kwargs)

class FinishedGoodsStock(models.Model):
    """Sellable finished product inventory created strictly from QA-released batches."""
    batch_release = models.OneToOneField(
        'qms.BatchRelease',
        on_delete=models.PROTECT,
        related_name='finished_stock',
    )
    product = models.ForeignKey('mes.Product', on_delete=models.PROTECT, related_name='finished_stocks')
    batch_number = models.CharField(max_length=50, unique=True)
    qty_initial = models.PositiveIntegerField()
    qty_available = models.PositiveIntegerField()
    mfg_date = models.DateField()
    expiry_date = models.DateField()
    bin_location = models.CharField(max_length=60, default='FG-ZONE-01')
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['expiry_date']  # FEFO order by default

    def __str__(self):
        return f"{self.batch_number} — {self.product.name} ({self.qty_available} avail.)"

    def clean(self):
        from qms.models import BatchRelease
        if self.batch_release.decision != BatchRelease.Decision.RELEASED:
            raise ValidationError("Only QA-released batches can be moved into finished goods stock.")


class DispatchOrder(models.Model):
    """Tracks finished goods shipments to customers with full batch traceability."""
    dispatch_number = models.CharField(max_length=40, unique=True)
    customer_name = models.CharField(max_length=200)
    customer_address = models.TextField(blank=True)
    finished_stock = models.ForeignKey(
        FinishedGoodsStock,
        on_delete=models.PROTECT,
        related_name='dispatches',
    )
    qty_dispatched = models.PositiveIntegerField()
    dispatched_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    dispatched_at = models.DateTimeField(auto_now_add=True)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-dispatched_at']

    def __str__(self):
        return f"{self.dispatch_number} → {self.customer_name} ({self.qty_dispatched} of {self.finished_stock.batch_number})"

    def clean(self):
        if self.finished_stock.expiry_date <= timezone.localdate():
            raise ValidationError("Cannot dispatch an expired finished goods batch.")
        if self.qty_dispatched > self.finished_stock.qty_available:
            raise ValidationError(
                f"Insufficient stock. Available: {self.finished_stock.qty_available}, requested: {self.qty_dispatched}."
            )