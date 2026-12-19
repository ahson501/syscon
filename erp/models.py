from django.conf import settings
from django.db import models
from django.utils import timezone


class Supplier(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=200)
    contact_person = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    address = models.TextField(blank=True)
    gmp_certificate_ref = models.CharField(max_length=100, blank=True)
    is_approved = models.BooleanField(default=False)
    approved_until = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.code} — {self.name}"

    @property
    def is_valid_approved(self):
        if not self.is_approved:
            return False
        if self.approved_until and self.approved_until < timezone.localdate():
            return False
        return True


class Material(models.Model):
    class MaterialType(models.TextChoices):
        API = 'API', 'Active Pharmaceutical Ingredient (API)'
        EXCIPIENT = 'EXCIPIENT', 'Excipient'
        PACKAGING = 'PACKAGING', 'Packaging Material'
        CONSUMABLE = 'CONSUMABLE', 'Lab / Plant Consumable'

    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=200)
    material_type = models.CharField(max_length=20, choices=MaterialType.choices)
    uom = models.CharField(max_length=20, default='kg', help_text='Unit of Measure (kg, g, L, pcs)')
    storage_condition = models.CharField(max_length=120, blank=True, help_text='e.g., 15–25°C, Dry, Protect from light')
    requires_qc = models.BooleanField(default=True, help_text='Send to LIMS quarantine on receipt')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return f"{self.code} — {self.name} ({self.uom})"


class PurchaseOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        ISSUED = 'ISSUED', 'Issued to Supplier'
        PARTIAL = 'PARTIAL', 'Partially Received'
        RECEIVED = 'RECEIVED', 'Fully Received'
        CANCELLED = 'CANCELLED', 'Cancelled'

    po_number = models.CharField(max_length=40, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name='purchase_orders')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    expected_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='created_pos')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.po_number} ({self.supplier.name})"


class PurchaseOrderLine(models.Model):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='lines')
    material = models.ForeignKey(Material, on_delete=models.PROTECT, related_name='po_lines')
    qty_ordered = models.DecimalField(max_digits=12, decimal_places=3)
    qty_received = models.DecimalField(max_digits=12, decimal_places=3, default=0)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.purchase_order.po_number} — {self.material.code} ({self.qty_ordered} {self.material.uom})"

    @property
    def qty_pending(self):
        return max(self.qty_ordered - self.qty_received, 0)