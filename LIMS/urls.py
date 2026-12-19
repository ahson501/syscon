from django.urls import path
from . import views

app_name = "lims"

urlpatterns = [
    # Operations Dashboard
    path("", views.DashboardView.as_view(), name="dashboard"),

    # Staff E-Signature PIN Management (21 CFR Part 11)
    path("profile/pin/", views.OwnPinView.as_view(), name="own-pin"),

    # Audit Trail Hash-Chain Integrity Verification
    path("audit/verify-chain/", views.VerifyChainView.as_view(), name="verify-chain"),

    # Public QR Certificate of Analysis / Forensic Report Verifier (No Login Required)
    path("verify/coa/<uuid:uuid>/", views.PublicVerifyCoAView.as_view(), name="verify-coa"),

    #QR Labels
    path("samples/<int:pk>/label/", views.SampleLabelView.as_view(), name="sample-label"),

    # Controlled File Downloads (Access-Checked & Logged)
    path("<slug:slug>/<int:pk>/file/<str:field>/", views.FileDownloadView.as_view(), name="file"),

    # Multi-Tier QA/QC Workflow Actions (Submit, Review, QA Sign-Off, Void, Seal Ack, etc.)
    path("<slug:slug>/<int:pk>/action/<str:key>/", views.WorkflowActionView.as_view(), name="action"),

    # Generic CRUD Routes for All Resources (samples, batches, clients, results, oos, coa, instruments, reagents, custody, audit)
    path("<slug:slug>/", views.ResourceListView.as_view(), name="list"),
    path("<slug:slug>/create/", views.ResourceEditView.as_view(), name="create"),
    path("<slug:slug>/<int:pk>/", views.ResourceDetailView.as_view(), name="detail"),
    path("<slug:slug>/<int:pk>/edit/", views.ResourceEditView.as_view(), name="edit"),
]