from django.contrib import admin
from .models import Deviation, BatchRelease


@admin.register(Deviation)
class DeviationAdmin(admin.ModelAdmin):
    list_display = ('dev_number', 'batch_record', 'severity', 'status', 'reported_by', 'reported_at')
    list_filter = ('severity', 'status')
    search_fields = ('dev_number', 'batch_record__production_order__batch_number', 'description')


@admin.register(BatchRelease)
class BatchReleaseAdmin(admin.ModelAdmin):
    list_display = ('batch_record', 'decision', 'coa', 'reviewed_by', 'decided_at')
    list_filter = ('decision',)
    search_fields = ('batch_record__production_order__batch_number', 'coa__coa_number')
    readonly_fields = ('decided_at',)