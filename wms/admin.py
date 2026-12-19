from django.contrib import admin
from .models import MaterialLot, StockTransaction


@admin.register(MaterialLot)
class MaterialLotAdmin(admin.ModelAdmin):
    list_display = ('lot_number', 'material', 'status', 'qty_available', 'bin_location', 'expiry_date', 'lims_sample_ref')
    list_filter = ('status', 'bin_location')
    search_fields = ('lot_number', 'supplier_lot', 'material__code', 'lims_sample_ref')
    readonly_fields = ('qr_uuid', 'received_at')


@admin.register(StockTransaction)
class StockTransactionAdmin(admin.ModelAdmin):
    list_display = ('timestamp', 'tx_type', 'lot', 'qty', 'reference', 'performed_by')
    list_filter = ('tx_type',)
    search_fields = ('lot__lot_number', 'reference')
    readonly_fields = ('lot', 'tx_type', 'qty', 'reference', 'reason', 'performed_by', 'timestamp')

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

from .models import FinishedGoodsStock, DispatchOrder


@admin.register(FinishedGoodsStock)
class FinishedGoodsStockAdmin(admin.ModelAdmin):
    list_display = ('batch_number', 'product', 'qty_available', 'bin_location', 'mfg_date', 'expiry_date')
    search_fields = ('batch_number', 'product__name')
    list_filter = ('bin_location',)


@admin.register(DispatchOrder)
class DispatchOrderAdmin(admin.ModelAdmin):
    list_display = ('dispatch_number', 'customer_name', 'finished_stock', 'qty_dispatched', 'dispatched_by', 'dispatched_at')
    search_fields = ('dispatch_number', 'customer_name', 'finished_stock__batch_number')
    readonly_fields = ('dispatched_at',)