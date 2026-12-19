from django.contrib import admin
from .models import Supplier, Material, PurchaseOrder, PurchaseOrderLine


class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 1


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'is_approved', 'approved_until', 'gmp_certificate_ref')
    list_filter = ('is_approved',)
    search_fields = ('code', 'name', 'gmp_certificate_ref')


@admin.register(Material)
class MaterialAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'material_type', 'uom', 'requires_qc', 'is_active')
    list_filter = ('material_type', 'requires_qc', 'is_active')
    search_fields = ('code', 'name')


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ('po_number', 'supplier', 'status', 'expected_date', 'created_at')
    list_filter = ('status',)
    search_fields = ('po_number', 'supplier__name')
    inlines = [PurchaseOrderLineInline]