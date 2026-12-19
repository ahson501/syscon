from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Product(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=200)
    dosage_form = models.CharField(max_length=80, help_text='e.g., Tablet, Capsule, Syrup, Injection')
    strength = models.CharField(max_length=80, help_text='e.g., 500 mg, 5 mg/5 mL')
    shelf_life_months = models.PositiveIntegerField(default=24)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return f"{self.code} — {self.name} ({self.strength})"


class BOM(models.Model):
    """Bill of Materials (Master Formula) for a finished product."""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='boms')
    version = models.CharField(max_length=20, default='1.0')
    batch_size = models.DecimalField(max_digits=12, decimal_places=3, help_text='Standard output units per batch')
    uom = models.CharField(max_length=20, default='tablets')
    is_active = models.BooleanField(default=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('product', 'version')

    def __str__(self):
        return f"{self.product.code} BOM v{self.version} ({self.batch_size} {self.uom})"


class BOMItem(models.Model):
    bom = models.ForeignKey(BOM, on_delete=models.CASCADE, related_name='items')
    material = models.ForeignKey('erp.Material', on_delete=models.PROTECT)
    qty_required = models.DecimalField(max_digits=12, decimal_places=3)

    def __str__(self):
        return f"{self.material.code}: {self.qty_required} {self.material.uom}"


class ProductionOrder(models.Model):
    class Status(models.TextChoices):
        PLANNED = 'PLANNED', 'Planned'
        RELEASED = 'RELEASED', 'Released to Floor'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    order_number = models.CharField(max_length=40, unique=True)
    batch_number = models.CharField(max_length=50, unique=True)
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='production_orders')
    bom = models.ForeignKey(BOM, on_delete=models.PROTECT, related_name='production_orders')
    planned_qty = models.DecimalField(max_digits=12, decimal_places=3)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PLANNED)
    planned_start = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.order_number} | Batch {self.batch_number} ({self.product.name})"


class BatchRecord(models.Model):
    """Electronic Batch Manufacturing Record (eBMR)."""
    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        IN_PROCESS = 'IN_PROCESS', 'In Process'
        AWAITING_QC = 'AWAITING_QC', 'Awaiting Final QC / Release'
        CLOSED = 'CLOSED', 'Closed'

    production_order = models.OneToOneField(ProductionOrder, on_delete=models.PROTECT, related_name='batch_record')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    yield_qty = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)

    def __str__(self):
        return f"eBMR — {self.production_order.batch_number}"


class BatchStep(models.Model):
    class Stage(models.TextChoices):
        DISPENSING = 'DISPENSING', 'Dispensing'
        WEIGHING = 'WEIGHING', 'Weighing'
        MIXING = 'MIXING', 'Mixing'
        GRANULATION = 'GRANULATION', 'Granulation'
        COMPRESSION = 'COMPRESSION', 'Compression'
        COATING = 'COATING', 'Coating'
        PACKAGING = 'PACKAGING', 'Packaging'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        COMPLETED = 'COMPLETED', 'Completed'

    batch_record = models.ForeignKey(BatchRecord, on_delete=models.CASCADE, related_name='steps')
    step_order = models.PositiveIntegerField()
    stage = models.CharField(max_length=20, choices=Stage.choices)
    instructions = models.TextField(blank=True)
    actual_parameters = models.JSONField(default=dict, blank=True, help_text='e.g., {"temp_c": 24.5, "rpm": 120}')
    lims_in_process_ref = models.CharField(max_length=80, blank=True, help_text='In-process LIMS Sample ID if tested')
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='operated_steps')
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='verified_steps')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['step_order']

    def __str__(self):
        return f"{self.batch_record.production_order.batch_number} — Step {self.step_order}: {self.stage}"


class MaterialDispensing(models.Model):
    """Links approved WMS raw material lots directly to the batch."""
    batch_record = models.ForeignKey(BatchRecord, on_delete=models.PROTECT, related_name='dispensings')
    material_lot = models.ForeignKey('wms.MaterialLot', on_delete=models.PROTECT, related_name='dispensings')
    target_qty = models.DecimalField(max_digits=12, decimal_places=3)
    actual_qty = models.DecimalField(max_digits=12, decimal_places=3)
    scale_id = models.CharField(max_length=50, blank=True)
    weighed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='weighed_dispensings')
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='checked_dispensings')
    dispensed_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        if not self.material_lot.is_usable_for_production:
            raise ValidationError(
                f"Lot {self.material_lot.lot_number} is not approved, is expired, or has no available quantity."
            )

    def __str__(self):
        return f"{self.batch_record.production_order.batch_number} ← {self.material_lot.lot_number} ({self.actual_qty})"


class PackagingRecord(models.Model):
    batch_record = models.OneToOneField(BatchRecord, on_delete=models.PROTECT, related_name='packaging')
    packaging_lot = models.ForeignKey('wms.MaterialLot', on_delete=models.PROTECT, null=True, blank=True, related_name='packaging_uses')
    units_packed = models.PositiveIntegerField(default=0)
    units_rejected = models.PositiveIntegerField(default=0)
    label_batch_ref = models.CharField(max_length=80, blank=True)
    line_clearance_ok = models.BooleanField(default=False)
    packed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    completed_at = models.DateTimeField(null=True, blank=True)

    @property
    def yield_percent(self):
        planned = self.batch_record.production_order.planned_qty
        if not planned or planned == 0:
            return 0
        return round((self.units_packed / float(planned)) * 100, 2)

    def __str__(self):
        return f"Packaging — {self.batch_record.production_order.batch_number} ({self.units_packed} packed)"