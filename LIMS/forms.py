"""
LIMS forms (model forms for create/edit pages + plain forms for PIN-confirmed workflow actions).
Every workflow form receives `obj` (the record acted on) and `user` (the signer) from the view.
"""
from django import forms
from django.contrib.auth import get_user_model
from django.core.validators import FileExtensionValidator
from django.utils.timezone import localdate

from .models import (
    CertificateOfAnalysis, ChainOfCustodyLog, Client, Instrument, LabStaffProfile, MethodAuthorization,
    OOSInvestigation, ReagentStock, ResultRevisionHistory, Sample, SampleBankEntry, SampleBatch,
    TestMethod, TestResult,
)

User = get_user_model()

DATE = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
DATETIME = forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")


def _role(user):
    profile = getattr(user, "lab_profile", None)
    return profile.role if (profile and profile.is_active_staff) else None


class LimsModelForm(forms.ModelForm):
    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_user = user

    def lock(self, *names):
        for n in names:
            if n in self.fields:
                self.fields[n].disabled = True


# =========================================================
# Model forms
# =========================================================
class ClientForm(LimsModelForm):
    class Meta:
        model = Client
        fields = ["name", "client_type", "registration_or_station_code", "contact_person",
                  "designation_or_rank", "email", "phone", "address", "portal_user"]
        widgets = {"address": forms.Textarea(attrs={"rows": 3})}


class SampleBatchForm(LimsModelForm):
    class Meta:
        model = SampleBatch
        fields = ["batch_number", "batch_category", "client", "product_or_case_title", "received_at",
                  "batch_size", "manufacturing_date", "expiry_date",
                  "fir_or_court_ref", "police_station_district", "investigating_officer_belt"]
        widgets = {"received_at": DATETIME, "manufacturing_date": DATE, "expiry_date": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["client"].queryset = Client.objects.filter(is_voided=False)
        if self.instance.pk:
            self.lock("batch_number")


class SampleForm(LimsModelForm):
    class Meta:
        model = Sample
        fields = ["batch", "parent_sample", "external_ref_code", "description", "quantity_received",
                  "seal_number", "seal_intact", "storage_condition", "retention_until"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3}), "retention_until": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["batch"].queryset = SampleBatch.objects.filter(is_voided=False)
        self.fields["parent_sample"].queryset = Sample.objects.filter(is_voided=False)
        if self.instance.pk:
            self.lock("batch", "parent_sample")


class SampleBankForm(LimsModelForm):
    class Meta:
        model = SampleBankEntry
        fields = [
            "sample",
            "entry_type",
            "status",
            "storage_location",
            "quantity_retained",
            "is_sealed",
            "seal_number",
            "retention_until",
            "disposal_remarks",
        ]
        widgets = {
            "retention_until": DATE,
            "disposal_remarks": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sample"].queryset = Sample.objects.filter(is_voided=False)
        if self.instance.pk:
            # Lock sample & entry_type once RET-/LFT- bank_id is minted
            self.lock("sample", "entry_type")


class ChainOfCustodyForm(LimsModelForm):
    class Meta:
        model = ChainOfCustodyLog
        fields = ["sample", "event_type", "from_location", "to_location", "witness_or_recipient",
                  "seal_verified_intact", "authorization_ref", "remarks"]
        widgets = {"remarks": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sample"].queryset = Sample.objects.filter(is_voided=False).exclude(status="disposed")
        self.fields["from_location"].help_text = "Leave blank to use the sample's current location."


class ReagentStockForm(LimsModelForm):
    class Meta:
        model = ReagentStock
        fields = ["name", "catalog_code", "batch_number", "hazard_class", "quantity_available",
                  "low_stock_threshold", "unit", "storage_location", "expiry_date", "msds_document"]
        widgets = {"expiry_date": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not (self.request_user and (
                self.request_user.is_superuser or _role(self.request_user) in ("qa_manager", "in_charge", "admin"))):
            self.lock("quantity_available")  # stock is normally consumed through reagent usage records


class InstrumentForm(LimsModelForm):
    class Meta:
        model = Instrument
        fields = ["asset_id", "name", "category", "serial_number", "location", "last_calibrated",
                  "next_due_date", "calibration_certificate", "status"]
        widgets = {"last_calibrated": DATE, "next_due_date": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = [("calibrated", "Calibrated & Ready"), ("maintenance", "Out of Service / Maintenance")]
        self.fields["status"].help_text = "'Expired' is set automatically when the due date passes."

    def clean(self):
        data = super().clean()
        last, due = data.get("last_calibrated"), data.get("next_due_date")
        if last and due and due < last:
            raise forms.ValidationError("Next due date cannot be before the last calibration date.")
        return data


class MethodAuthorizationForm(LimsModelForm):
    class Meta:
        model = MethodAuthorization
        fields = ["user", "method_code", "authorized_on", "expires_on", "competency_assessment_ref", "is_active"]
        widgets = {"authorized_on": DATE, "expires_on": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = User.objects.filter(lab_profile__is_active_staff=True)


class TestMethodForm(LimsModelForm):
    class Meta:
        model = TestMethod
        fields = ["method_code", "version", "name", "standard_ref", "result_type", "min_limit", "max_limit",
                  "unit", "reporting_decimals", "specification_display", "sop_document",
                  "effective_from", "is_active"]
        widgets = {"effective_from": DATE}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.lock("version")
            if self.instance.test_results.exists():
                self.lock(*TestMethod.LOCKED_FIELDS)
                self.fields["method_code"].help_text = "Specification is frozen: this version is used by results. Use 'New version'."


class TestResultEntryForm(LimsModelForm):
    class Meta:
        model = TestResult
        fields = ["sample", "method", "instrument", "numeric_reading", "qualitative_reading",
                  "forensic_interpretation", "measurement_uncertainty", "uncertainty_coverage_factor",
                  "instrument_printout", "ocr_raw_payload"]
        widgets = {"forensic_interpretation": forms.Textarea(attrs={"rows": 4}),
                   "ocr_raw_payload": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["sample"].queryset = Sample.objects.filter(is_voided=False).exclude(
            status__in=["disposed", "returned_to_agency"])
        self.fields["method"].queryset = TestMethod.objects.filter(is_active=True, is_voided=False)
        self.fields["instrument"].queryset = Instrument.objects.filter(
            is_voided=False, next_due_date__gte=localdate()).exclude(status="maintenance")
        if self.instance.pk:
            self.lock("sample")

    def clean_ocr_raw_payload(self):
        return self.cleaned_data.get("ocr_raw_payload") or {}


class OOSInvestigationForm(LimsModelForm):
    class Meta:
        model = OOSInvestigation
        fields = ["phase", "lab_error_found", "root_cause_summary", "capa_action_plan", "retest_authorized"]
        widgets = {"root_cause_summary": forms.Textarea(attrs={"rows": 4}),
                   "capa_action_plan": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["phase"].choices = [c for c in OOSInvestigation.PHASE_CHOICES if c[0] != "closed"]
        u = self.request_user
        if not (u and (u.is_superuser or _role(u) in ("section_head", "qa_manager", "in_charge"))):
            self.lock("retest_authorized")  # only Section Head / QA / In-Charge may authorize a re-test


class LabStaffProfileForm(LimsModelForm):
    new_pin = forms.CharField(
        required=False, min_length=6, label="Set / reset e-signature PIN",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        help_text="Minimum 6 characters; stored only as a salted hash. Leave blank to keep the current PIN.",
    )

    class Meta:
        model = LabStaffProfile
        fields = ["user", "role", "employee_id", "department", "is_active_staff"]


# =========================================================
# Workflow (action) forms
# =========================================================
class WorkflowForm(forms.Form):
    def __init__(self, *args, obj=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.obj = obj
        self.request_user = user


class EmptyForm(WorkflowForm):
    """Plain confirmation, no inputs."""


class PinForm(WorkflowForm):
    pin = forms.CharField(
        label="E-signature PIN",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="Re-authentication is required for every signature (21 CFR Part 11).",
    )


class NotesPinForm(PinForm):
    notes = forms.CharField(label="Comments", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ["notes", "pin"]


class DecisionPinForm(PinForm):
    decision = forms.ChoiceField(choices=[("approve", "Approve"), ("reject", "Reject")])
    notes = forms.CharField(label="Notes (mandatory when rejecting)", required=False, widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ["decision", "notes", "pin"]


class ReasonPinForm(PinForm):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ["reason", "pin"]


class ReasonForm(WorkflowForm):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))


class SealAckForm(PinForm):
    note = forms.CharField(label="Documented note on seal breach", widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ["note", "pin"]


class IssueCoAForm(PinForm):
    document_type = forms.ChoiceField(choices=CertificateOfAnalysis.DOCUMENT_TYPE_CHOICES)
    field_order = ["document_type", "pin"]


class ReviseForm(WorkflowForm):
    reason_code = forms.ChoiceField(choices=ResultRevisionHistory.REASON_CHOICES)
    justification = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))
    numeric_reading = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    qualitative_reading = forms.CharField(required=False, max_length=255)
    forensic_interpretation = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))


class NewVersionForm(WorkflowForm):
    """Leave a field blank to keep the current value."""
    name = forms.CharField(required=False, max_length=255)
    standard_ref = forms.CharField(required=False, max_length=100)
    unit = forms.CharField(required=False, max_length=30)
    min_limit = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    max_limit = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    reporting_decimals = forms.IntegerField(required=False, min_value=0, max_value=8)
    specification_display = forms.CharField(required=False, max_length=255)


class AddReagentForm(WorkflowForm):
    reagent = forms.ModelChoiceField(queryset=ReagentStock.objects.none())
    quantity_used = forms.DecimalField(min_value=0.01, max_digits=10, decimal_places=2)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reagent"].queryset = ReagentStock.objects.filter(
            is_voided=False, expiry_date__gte=localdate(), quantity_available__gt=0)


class AttachPdfForm(WorkflowForm):
    pdf = forms.FileField(label="Final signed PDF", validators=[FileExtensionValidator(["pdf"])])


class OwnPinForm(WorkflowForm):
    current_password = forms.CharField(label="Your account password", widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))
    new_pin = forms.CharField(min_length=6, label="New e-signature PIN", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    confirm_pin = forms.CharField(label="Confirm new PIN", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))

    def clean(self):
        data = super().clean()
        if data.get("new_pin") and data.get("new_pin") != data.get("confirm_pin"):
            raise forms.ValidationError("PIN confirmation does not match.")
        pwd = data.get("current_password")
        if pwd and self.request_user and not self.request_user.check_password(pwd):
            raise forms.ValidationError("Account password is incorrect.")
        return data