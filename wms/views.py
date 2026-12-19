from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from .models import MaterialLot


@login_required
def dashboard(request):
    context = {
        'quarantine_lots': MaterialLot.objects.filter(status=MaterialLot.Status.QUARANTINE)[:20],
        'approved_lots': MaterialLot.objects.filter(status=MaterialLot.Status.APPROVED)[:20],
        'rejected_lots': MaterialLot.objects.filter(status=MaterialLot.Status.REJECTED)[:10],
    }
    return render(request, 'wms/dashboard.html', context)