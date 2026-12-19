from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from .models import PurchaseOrder, Supplier, Material


@login_required
def dashboard(request):
    context = {
        'supplier_count': Supplier.objects.filter(is_approved=True).count(),
        'material_count': Material.objects.filter(is_active=True).count(),
        'open_pos': PurchaseOrder.objects.exclude(
            status__in=[PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.CANCELLED]
        )[:20],
    }
    return render(request, 'erp/dashboard.html', context)