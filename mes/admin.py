from django.contrib import admin
from .models import Product, BOM, BOMItem, ProductionOrder, BatchRecord, BatchStep, MaterialDispensing, PackagingRecord


class BOMItemInline(admin.TabularInline):
    model = BOMItem
    extra = 1


class BatchStepInline(admin.TabularInline):
    model = BatchStep
    extra = 0


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'dosage_form', 'strength', 'shelf_life_months', 'is_active')
    search_fields = ('code', 'name')


@admin.register(BOM)
class BOMAdmin(admin.ModelAdmin):
    list_display = ('product', 'version', 'batch_size', 'uom', 'is_active')
    inlines = [BOMItemInline]


@admin.register(ProductionOrder)
class ProductionOrderAdmin(admin.ModelAdmin):
    list_display = ('order_number', 'batch_number', 'product', 'planned_qty', 'status', 'planned_start')
    list_filter = ('status',)
    search_fields = ('order_number', 'batch_number', 'product__name')


@admin.register(BatchRecord)
class BatchRecordAdmin(admin.ModelAdmin):
    list_display = ('production_order', 'status', 'started_at', 'completed_at', 'yield_qty')
    list_filter = ('status',)
    inlines = [BatchStepInline]


admin.site.register(MaterialDispensing)
admin.site.register(PackagingRecord)