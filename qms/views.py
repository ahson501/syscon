from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from mes.models import BatchRecord
from .models import Deviation, BatchRelease


@login_required
def dashboard(request):
    context = {
        'open_deviations': Deviation.objects.exclude(status=Deviation.Status.CLOSED)[:20],
        'awaiting_release': BatchRecord.objects.filter(status=BatchRecord.Status.AWAITING_QC)[:20],
        'recent_releases': BatchRelease.objects.all()[:20],
    }
    return render(request, 'qms/dashboard.html', context)