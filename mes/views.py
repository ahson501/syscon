from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from .models import ProductionOrder, BatchRecord


@login_required
def dashboard(request):
    context = {
        'active_orders': ProductionOrder.objects.exclude(
            status__in=[ProductionOrder.Status.COMPLETED, ProductionOrder.Status.CANCELLED]
        )[:20],
        'open_batches': BatchRecord.objects.exclude(status=BatchRecord.Status.CLOSED)[:20],
    }
    return render(request, 'mes/dashboard.html', context)