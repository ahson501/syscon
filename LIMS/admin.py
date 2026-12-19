"""
LIMS admin.

Design rules
------------
* Nothing can be deleted from the admin (delete permission is off, `delete_selected` is disabled).
  Regulated records are voided with a reason instead.
* Append-only ledgers (custody, e-signatures, revisions, usage logs, audit trail) are read-only.
* Workflow steps (submit / review / QA / retest / CoA / OOS close / seal acknowledgement) run as admin
  ACTIONS that open a confirmation page asking for the e-signature PIN. The model methods remain the
  authority: roles, separation of duties and state transitions are enforced in models.py, not here.
* Add/change access is further gated by LabStaffProfile.role (superusers bypass). Django's own
  view/add/change permissions (via Groups) still apply on top.

Place this file next to models.py in the same app (it uses `from .models import ...`).
"""
import json

from django import forms
from django.contrib import admin, messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseRedirect
from django.template import engines
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.timezone import localdate

from .models import (
    ChainOfCustodyLog, CertificateOfAnalysis, Client, ElectronicSignature, Instrument,
    InstrumentUsageLog, LabStaffProfile, MethodAuthorization, OOSInvestigation, ReagentStock,
    ReagentUsage, ResultRevisionHistory, Sample, SampleBatch, SystemAuditTrail, TestMethod, TestResult,
)

admin.site.disable_action("delete_selected")
admin.site.site_header = "LIMS Administration"
admin.site.site_title = "LIMS"
admin.site.index_title = "Laboratory Information Management System"


# =========================================================
# Helpers
# =========================================================
def role_of(user):
    profile = getattr(user, "lab_profile", None)
    return profile.role if (profile and profile.is_active_staff) else None


def has_role(user, roles):
    return user.is_superuser or role_of(user) in roles


def exc_text(exc):
    if isinstance(exc, ValidationError):
        return "; ".join(exc.messages)
    return str(exc) or exc.__class__.__name__


def badge(text, color):
    return format_html('<b style="color:{}">{}</b>', color, text)


# =========================================================
# Base admin classes
# =========================================================
class LimsAdmin(admin.ModelAdmin):
    """Role-gated add/change, no deletion, and model-level errors shown as messages instead of 500s."""
    edit_roles = ()       # roles allowed to add/change; () = anyone with the Django permission
    add_roles = None      # override for add only (defaults to edit_roles)

    def is_editable(self, obj):
        return True

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request, *args, **kwargs):
        roles = self.add_roles if self.add_roles is not None else self.edit_roles
        ok = super().has_add_permission(request, *args, **kwargs)
        return ok and (not roles or has_role(request.user, roles))

    def has_change_permission(self, request, obj=None):
        ok = super().has_change_permission(request, obj)
        return ok and (not self.edit_roles or has_role(request.user, self.edit_roles)) and self.is_editable(obj)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except (ValidationError, PermissionError, PermissionDenied) as exc:
            if request.method != "POST":
                raise
            # the admin's own atomic block has already rolled back, so nothing was half-saved
            self.message_user(request, exc_text(exc), level=messages.ERROR)
            return HttpResponseRedirect(request.get_full_path())


class LedgerAdmin(LimsAdmin):
    """Append-only tables: viewable only."""
    def has_add_permission(self, request, *args, **kwargs):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class SignatureTrailMixin:
    @admin.display(description="E-signatures")
    def signature_trail(self, obj):
        if obj is None or not obj.pk:
            return "-"
        sigs = ElectronicSignature.objects.filter(
            content_type=ContentType.objects.get_for_model(obj), object_id=str(obj.pk)
        ).order_by("signed_at")
        if not sigs:
            return "No signatures yet"
        return format_html_join(
            mark_safe("<br>"), "{} — <b>{}</b> ({}) @ {}",
            ((s.signer_printed_name, s.get_meaning_display(), s.signer_role,
              s.signed_at.strftime("%Y-%m-%d %H:%M")) for s in sigs),
        )


# =========================================================
# Workflow confirmation pages (PIN re-authentication)
# =========================================================
CONFIRM_TEMPLATE = """
{% extends "admin/base_site.html" %}
{% block breadcrumbs %}{% endblock %}
{% block content %}
<h1>{{ title }}</h1>
<p>{{ count }} record(s) selected.</p>
<form method="post">{% csrf_token %}
  {{ form.as_p }}
  {% for pk in selected %}<input type="hidden" name="_selected_action" value="{{ pk }}">{% endfor %}
  <input type="hidden" name="action" value="{{ action_name }}">
  <input type="hidden" name="apply" value="1">
  <input type="submit" class="default" value="Confirm">
  <a href="{{ back }}" class="button cancel-link">Cancel</a>
</form>
{% endblock %}
"""


class PinForm(forms.Form):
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


class ReasonForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))


class SealAckForm(PinForm):
    note = forms.CharField(label="Documented note on seal breach", widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ["note", "pin"]


class IssueCoAForm(PinForm):
    document_type = forms.ChoiceField(choices=CertificateOfAnalysis.DOCUMENT_TYPE_CHOICES)
    field_order = ["document_type", "pin"]


class ReviseForm(forms.Form):
    reason_code = forms.ChoiceField(choices=ResultRevisionHistory.REASON_CHOICES)
    justification = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))
    numeric_reading = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    qualitative_reading = forms.CharField(required=False, max_length=255)
    forensic_interpretation = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))


class NewVersionForm(forms.Form):
    """Leave a field blank to keep the current value."""
    name = forms.CharField(required=False, max_length=255)
    standard_ref = forms.CharField(required=False, max_length=100)
    unit = forms.CharField(required=False, max_length=30)
    min_limit = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    max_limit = forms.DecimalField(required=False, max_digits=12, decimal_places=4)
    reporting_decimals = forms.IntegerField(required=False, min_value=0, max_value=8)
    specification_display = forms.CharField(required=False, max_length=255)


def run_workflow(modeladmin, request, queryset, *, form_class, title, handler, success="{n} record(s) processed."):
    """
    First pass: show a confirmation form. Second pass (POST with `apply`): run `handler(obj, user, data)`
    per record. A PermissionDenied (bad PIN, wrong role, locked signature) stops the loop immediately so
    one wrong PIN cannot burn through the lockout counter once per selected row.
    """
    objs = list(queryset)
    if "apply" in request.POST:
        form = form_class(request.POST)
        if form.is_valid():
            done = 0
            for obj in objs:
                try:
                    handler(obj, request.user, form.cleaned_data)
                    done += 1
                except PermissionDenied as exc:
                    modeladmin.message_user(request, f"{obj}: {exc_text(exc)} (stopped)", messages.ERROR)
                    break
                except (ValidationError, PermissionError) as exc:
                    modeladmin.message_user(request, f"{obj}: {exc_text(exc)}", messages.ERROR)
            if done:
                modeladmin.message_user(request, success.format(n=done), messages.SUCCESS)
            return None
    else:
        form = form_class()
    context = {
        **modeladmin.admin_site.each_context(request),
        "title": title, "form": form, "count": len(objs), "selected": [o.pk for o in objs],
        "action_name": request.POST.get("action"), "back": request.get_full_path(),
    }
    return HttpResponse(engines["django"].from_string(CONFIRM_TEMPLATE).render(context, request))


class VoidActionMixin:
    """Adds a 'void with reason' action to RegulatedModel admins (instead of deletion)."""
    @admin.action(description="Void selected records (reason required)", permissions=["change"])
    def void_records(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=ReasonForm, title="Void records",
            handler=lambda obj, user, d: obj.void(user, d["reason"]), success="{n} record(s) voided.",
        )


# =========================================================
# 1. Staff & e-signatures
# =========================================================
class LabStaffProfileForm(forms.ModelForm):
    new_pin = forms.CharField(
        required=False, min_length=6, label="Set / reset e-signature PIN",
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
        help_text="Minimum 6 characters. Stored only as a salted hash. Leave blank to keep the current PIN.",
    )

    class Meta:
        model = LabStaffProfile
        fields = "__all__"


@admin.register(LabStaffProfile)
class LabStaffProfileAdmin(LimsAdmin):
    form = LabStaffProfileForm
    edit_roles = ("admin",)
    list_display = ("user", "role", "employee_id", "department", "is_active_staff", "pin_status")
    list_filter = ("role", "is_active_staff", "department")
    search_fields = ("user__username", "user__first_name", "user__last_name", "employee_id")
    fields = ("user", "role", "employee_id", "department", "is_active_staff", "new_pin", "pin_status")
    readonly_fields = ("pin_status",)
    actions = ["unlock_pin"]

    @admin.display(description="PIN status")
    def pin_status(self, obj):
        if obj is None or not obj.pk:
            return "-"
        if not obj.signature_pin_hash:
            return badge("NOT SET", "#b45309")
        if obj.pin_locked_until and obj.pin_locked_until > timezone.now():
            return badge("LOCKED", "#b91c1c")
        return badge("Set", "#15803d")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        pin = form.cleaned_data.get("new_pin")
        if pin:
            obj.set_pin(pin)
            SystemAuditTrail.record(action="E-SIGNATURE PIN SET/RESET", instance=obj,
                                    details={"by": request.user.get_username()})

    @admin.action(description="Unlock e-signature PIN (clear failed attempts)", permissions=["change"])
    def unlock_pin(self, request, queryset):
        for p in queryset:
            LabStaffProfile.objects.filter(pk=p.pk).update(failed_pin_attempts=0, pin_locked_until=None)
            SystemAuditTrail.record(action="E-SIGNATURE PIN UNLOCKED", instance=p)
        self.message_user(request, f"{queryset.count()} profile(s) unlocked.", messages.SUCCESS)


@admin.register(ElectronicSignature)
class ElectronicSignatureAdmin(LedgerAdmin):
    list_display = ("signed_at", "signer_printed_name", "signer_role", "meaning", "content_type", "object_id")
    list_filter = ("meaning", "signer_role", "content_type")
    search_fields = ("signer_printed_name", "signer_employee_id", "object_id")
    date_hierarchy = "signed_at"


# =========================================================
# 2. Clients, batches, samples, custody
# =========================================================
@admin.register(Client)
class ClientAdmin(VoidActionMixin, LimsAdmin):
    edit_roles = ("intake_officer", "qa_manager", "admin")
    list_display = ("name", "client_type", "registration_or_station_code", "contact_person", "phone", "is_voided")
    list_filter = ("client_type", "is_voided")
    search_fields = ("name", "registration_or_station_code", "contact_person")
    readonly_fields = ("is_voided", "voided_at", "voided_by", "void_reason")
    actions = ["void_records"]


class SampleInline(admin.TabularInline):
    """Quick intake of samples while creating a batch/case (existing rows are view-only)."""
    model = Sample
    extra = 0
    can_delete = False
    fields = ("sample_id", "external_ref_code", "description", "quantity_received",
              "seal_number", "seal_intact", "storage_condition", "status")
    readonly_fields = ("sample_id", "status")
    show_change_link = True

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SampleBatch)
class SampleBatchAdmin(VoidActionMixin, LimsAdmin):
    edit_roles = ("intake_officer", "qa_manager", "admin")
    list_display = ("batch_number", "batch_category", "client", "product_or_case_title", "received_at", "received_by", "is_voided")
    list_filter = ("batch_category", "client__client_type", "is_voided")
    search_fields = ("batch_number", "product_or_case_title", "fir_or_court_ref", "client__name")
    date_hierarchy = "received_at"
    inlines = [SampleInline]
    actions = ["void_records"]
    autocomplete_fields = ("client",)

    def get_fieldsets(self, request, obj=None):
        general = (None, {"fields": ("batch_number", "batch_category", "client", "product_or_case_title", "received_at")})
        pharma = ("Pharma metadata", {"classes": ("collapse",), "fields": ("batch_size", "manufacturing_date", "expiry_date")})
        forensic = ("Forensic metadata", {"classes": ("collapse",),
                    "fields": ("fir_or_court_ref", "police_station_district", "investigating_officer_belt")})
        if obj is None:
            return [general, pharma, forensic]
        return [general, pharma, forensic,
                ("System", {"fields": ("received_by", "logged_at", "is_voided", "void_reason")})]

    def get_readonly_fields(self, request, obj=None):
        return ("received_by", "logged_at", "is_voided", "void_reason") if obj else ()

    def save_model(self, request, obj, form, change):
        if not change:
            obj.received_by = request.user
        super().save_model(request, obj, form, change)


class ChainOfCustodyInline(admin.TabularInline):
    model = ChainOfCustodyLog
    extra = 0
    can_delete = False
    fields = ("timestamp", "event_type", "from_location", "to_location", "performed_by",
              "witness_or_recipient", "seal_verified_intact", "authorization_ref")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class SampleResultInline(admin.TabularInline):
    model = TestResult
    extra = 0
    can_delete = False
    fk_name = "sample"
    fields = ("method", "run_number", "flag", "stage", "analyst")
    readonly_fields = fields
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Sample)
class SampleAdmin(SignatureTrailMixin, VoidActionMixin, LimsAdmin):
    edit_roles = ("intake_officer", "section_head", "qa_manager", "admin")
    list_display = ("sample_id", "batch", "external_ref_code", "status", "seal_state", "current_location", "retention_until", "is_voided")
    list_filter = ("status", "storage_condition", "seal_intact", "batch__batch_category", "is_voided")
    search_fields = ("sample_id", "external_ref_code", "batch__batch_number", "batch__fir_or_court_ref")
    date_hierarchy = "created_at"
    autocomplete_fields = ("batch", "parent_sample")
    inlines = [ChainOfCustodyInline, SampleResultInline]
    actions = ["acknowledge_seal", "issue_certificate", "void_records"]
    fieldsets = (
        (None, {"fields": ("sample_id", "batch", "parent_sample", "external_ref_code", "description", "quantity_received")}),
        ("Seal / tamper evidence", {"fields": ("seal_number", "seal_intact", "seal_breach_note",
                                                "seal_acknowledged_by", "seal_acknowledged_at")}),
        ("Storage & status", {"fields": ("storage_condition", "current_location", "status", "retention_until")}),
        ("Records", {"fields": ("created_at", "signature_trail", "is_voided", "void_reason")}),
    )
    readonly_fields = ("sample_id", "seal_breach_note", "seal_acknowledged_by", "seal_acknowledged_at",
                       "current_location", "status", "created_at", "signature_trail", "is_voided", "void_reason")

    @admin.display(description="Seal")
    def seal_state(self, obj):
        if obj.seal_intact:
            return badge("Intact", "#15803d")
        if obj.seal_acknowledged_at:
            return badge("BROKEN (acknowledged)", "#b45309")
        return badge("BROKEN — UNACKNOWLEDGED", "#b91c1c")

    @admin.action(description="Acknowledge seal breach (e-sign, Section Head / QA)", permissions=["change"])
    def acknowledge_seal(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=SealAckForm, title="Acknowledge seal breach — e-signature",
            handler=lambda obj, user, d: obj.acknowledge_seal_breach(user, d["pin"], d["note"]),
            success="{n} seal breach(es) acknowledged.",
        )

    @admin.action(description="Issue CoA / Forensic Report (e-sign, QA Manager)", permissions=["change"])
    def issue_certificate(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=IssueCoAForm, title="Issue certificate — e-signature",
            handler=lambda obj, user, d: CertificateOfAnalysis.issue(
                sample=obj, user=user, pin=d["pin"], document_type=d["document_type"]),
            success="{n} certificate(s) issued.",
        )


@admin.register(ChainOfCustodyLog)
class ChainOfCustodyLogAdmin(LimsAdmin):
    """Append-only: entries can be added but never edited or deleted."""
    add_roles = ("intake_officer", "analyst", "section_head", "qa_manager", "admin")
    list_display = ("timestamp", "sample", "event_type", "from_location", "to_location", "performed_by", "seal_verified_intact")
    list_filter = ("event_type", "seal_verified_intact")
    search_fields = ("sample__sample_id", "to_location", "witness_or_recipient", "authorization_ref")
    date_hierarchy = "timestamp"
    autocomplete_fields = ("sample",)

    def has_change_permission(self, request, obj=None):
        return False

    def get_fields(self, request, obj=None):
        base = ["sample", "event_type", "from_location", "to_location", "witness_or_recipient",
                "seal_verified_intact", "authorization_ref", "remarks"]
        return base + ["performed_by", "timestamp"] if obj else base

    def save_model(self, request, obj, form, change):
        obj.performed_by = request.user
        super().save_model(request, obj, form, change)


# =========================================================
# 3. Reagents, instruments, analyst authorization
# =========================================================
@admin.register(ReagentStock)
class ReagentStockAdmin(VoidActionMixin, LimsAdmin):
    edit_roles = ("analyst", "section_head", "qa_manager", "admin")
    list_display = ("name", "catalog_code", "batch_number", "hazard_class", "quantity_display", "expiry_date", "state", "is_voided")
    list_filter = ("hazard_class", "is_voided")
    search_fields = ("name", "catalog_code", "batch_number")
    date_hierarchy = "expiry_date"
    actions = ["void_records"]

    @admin.display(description="Qty")
    def quantity_display(self, obj):
        return f"{obj.quantity_available} {obj.unit}"

    @admin.display(description="State")
    def state(self, obj):
        if obj.is_expired:
            return badge("EXPIRED", "#b91c1c")
        if obj.is_low_stock:
            return badge("LOW STOCK", "#b45309")
        return badge("OK", "#15803d")

    def get_readonly_fields(self, request, obj=None):
        ro = ["is_voided", "voided_at", "voided_by", "void_reason"] if obj else []
        # stock is normally consumed through ReagentUsage; manual changes only for QA / admin
        if obj and not has_role(request.user, ("qa_manager", "admin")):
            ro.append("quantity_available")
        return ro

    def get_exclude(self, request, obj=None):
        return ("is_voided", "voided_at", "voided_by", "void_reason") if obj is None else ()


class InstrumentUsageInline(admin.TabularInline):
    model = InstrumentUsageLog
    extra = 0
    can_delete = False
    fields = ("used_at", "test_result", "used_by", "calibration_due_at_use")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Instrument)
class InstrumentAdmin(VoidActionMixin, LimsAdmin):
    edit_roles = ("section_head", "qa_manager", "admin")
    list_display = ("asset_id", "name", "category", "location", "last_calibrated", "next_due_date", "live_status", "is_voided")
    list_filter = ("status", "category", "is_voided")
    search_fields = ("asset_id", "name", "serial_number", "category")
    inlines = [InstrumentUsageInline]
    actions = ["refresh_status", "void_records"]

    @admin.display(description="Live status")
    def live_status(self, obj):
        s = obj.effective_status
        return badge({"calibrated": "Calibrated", "expired": "LOCKED — expired", "maintenance": "Maintenance"}[s],
                     {"calibrated": "#15803d", "expired": "#b91c1c", "maintenance": "#b45309"}[s])

    def get_exclude(self, request, obj=None):
        return ("is_voided", "voided_at", "voided_by", "void_reason")

    @admin.action(description="Refresh stored status for expired calibrations", permissions=["change"])
    def refresh_status(self, request, queryset):
        n = Instrument.refresh_expired()
        self.message_user(request, f"{n} instrument(s) marked expired.", messages.SUCCESS)


@admin.register(MethodAuthorization)
class MethodAuthorizationAdmin(LimsAdmin):
    edit_roles = ("section_head", "qa_manager", "admin")
    list_display = ("user", "method_code", "authorized_by", "authorized_on", "expires_on", "is_active")
    list_filter = ("is_active", "method_code")
    search_fields = ("user__username", "user__first_name", "user__last_name", "method_code")

    def get_fields(self, request, obj=None):
        base = ["user", "method_code", "authorized_on", "expires_on", "competency_assessment_ref", "is_active"]
        return base + ["authorized_by"] if obj else base

    def get_readonly_fields(self, request, obj=None):
        return ("authorized_by",) if obj else ()

    def save_model(self, request, obj, form, change):
        if not change:
            obj.authorized_by = request.user
        super().save_model(request, obj, form, change)


# =========================================================
# 4. Versioned test methods
# =========================================================
@admin.register(TestMethod)
class TestMethodAdmin(VoidActionMixin, LimsAdmin):
    edit_roles = ("section_head", "qa_manager", "admin")
    list_display = ("method_code", "version", "name", "result_type", "specification_display",
                    "effective_from", "effective_to", "is_active", "effective_now")
    list_filter = ("result_type", "is_active", "standard_ref")
    search_fields = ("method_code", "name", "standard_ref")
    actions = ["create_new_version", "void_records"]

    @admin.display(boolean=True, description="Effective")
    def effective_now(self, obj):
        return obj.is_effective()

    def get_exclude(self, request, obj=None):
        return ("is_voided", "voided_at", "voided_by", "void_reason")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        ro = ["version", "effective_to"]
        if obj.test_results.exists():  # specification is frozen once results reference this version
            ro += list(TestMethod.LOCKED_FIELDS)
        return ro

    @admin.action(description="Create new version (limits / spec changes)", permissions=["change"])
    def create_new_version(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Select exactly one method version.", messages.ERROR)
            return None
        return run_workflow(
            self, request, queryset, form_class=NewVersionForm, title="Create new method version",
            handler=lambda obj, user, d: obj.new_version(**{k: v for k, v in d.items() if v not in (None, "")}),
            success="New version created; previous version retired.",
        )


# =========================================================
# 5. Test results — entry, workflow, integrity
# =========================================================
class ReagentUsageInline(admin.TabularInline):
    """Record consumption (validates expiry + stock and deducts inventory). Existing rows are view-only."""
    model = ReagentUsage
    extra = 0
    can_delete = False
    fields = ("reagent", "quantity_used", "recorded_at")
    readonly_fields = ("recorded_at",)

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request, obj=None):
        if obj is not None and obj.stage != "step1_draft":
            return False
        return super().has_add_permission(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "reagent":
            kwargs["queryset"] = ReagentStock.objects.filter(
                is_voided=False, expiry_date__gte=localdate(), quantity_available__gt=0)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class RevisionInline(admin.TabularInline):
    model = ResultRevisionHistory
    extra = 0
    can_delete = False
    fields = ("changed_at", "field_name", "old_value", "new_value", "reason_code", "justification", "changed_by")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(TestResult)
class TestResultAdmin(SignatureTrailMixin, LimsAdmin):
    add_roles = ("analyst",)
    edit_roles = ("analyst",)
    list_display = ("sample", "method", "run_number", "flag_colored", "stage", "analyst", "submitted_at")
    list_filter = ("stage", "flag", "method__method_code", "method__result_type")
    search_fields = ("sample__sample_id", "method__method_code", "method__name")
    autocomplete_fields = ("sample",)
    inlines = [ReagentUsageInline, RevisionInline]
    actions = ["act_submit", "act_technical_review", "act_qa_review", "act_revise",
               "act_invalidate", "act_create_retest", "act_verify_integrity"]

    ENTRY_FIELDS = ("sample", "method", "instrument", "numeric_reading", "qualitative_reading",
                    "forensic_interpretation", "measurement_uncertainty", "uncertainty_coverage_factor",
                    "instrument_printout", "ocr_raw_payload")
    SYSTEM_FIELDS = ("stage", "flag", "reported_value", "run_number", "retest_of", "retest_reason",
                     "invalidation_reason", "analyst", "submitted_at", "section_head", "reviewed_at",
                     "section_head_notes", "qa_manager", "qa_signed_at", "qa_notes",
                     "printout_sha256", "ocr_payload_sha256", "integrity_ok", "signature_trail")

    @admin.display(description="Flag")
    def flag_colored(self, obj):
        colors = {"pass": "#15803d", "oos": "#b91c1c", "forensic_finding": "#1d4ed8", "pending": "#6b7280"}
        return badge(obj.get_flag_display(), colors.get(obj.flag, "#6b7280"))

    @admin.display(boolean=True, description="Hash integrity OK")
    def integrity_ok(self, obj):
        try:
            return obj.verify_integrity()
        except Exception:
            return False

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related("sample", "method", "analyst")
        # analysts see their own work; reviewers / QA see everything
        if not request.user.is_superuser and role_of(request.user) == "analyst":
            qs = qs.filter(analyst=request.user)
        return qs

    def get_fieldsets(self, request, obj=None):
        entry = ("Entry", {"fields": self.ENTRY_FIELDS})
        if obj is None:
            return [entry]
        return [
            entry,
            ("Status (system controlled)", {"fields": ("stage", "flag", "reported_value", "run_number", "retest_of",
                                                       "retest_reason", "invalidation_reason", "analyst", "submitted_at")}),
            ("Technical review (Tier 2)", {"fields": ("section_head", "reviewed_at", "section_head_notes")}),
            ("QA sign-off (Tier 3)", {"fields": ("qa_manager", "qa_signed_at", "qa_notes")}),
            ("Integrity & signatures", {"fields": ("printout_sha256", "ocr_payload_sha256", "integrity_ok", "signature_trail")}),
        ]

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        # data entry is open only for a draft that has no reading yet; afterwards use "Revise" / workflow
        if obj.stage == "step1_draft" and obj.flag == "pending":
            return self.SYSTEM_FIELDS + ("sample",)
        return self.SYSTEM_FIELDS + self.ENTRY_FIELDS

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "method":
            kwargs["queryset"] = TestMethod.objects.filter(is_active=True, is_voided=False)
        elif db_field.name == "instrument":
            kwargs["queryset"] = Instrument.objects.filter(
                is_voided=False, next_due_date__gte=localdate()).exclude(status="maintenance")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.analyst = request.user
        if obj.ocr_raw_payload is None:  # blank JSON form input arrives as None
            obj.ocr_raw_payload = {}
        super().save_model(request, obj, form, change)

    # ----- workflow actions -----
    @admin.action(description="1. Submit for technical review (e-sign: authorship)")
    def act_submit(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=NotesPinForm, title="Submit for review — e-signature",
            handler=lambda obj, user, d: obj.submit_for_review(user, d["pin"], d["notes"]),
            success="{n} result(s) submitted for technical review.",
        )

    @admin.action(description="2. Technical review (Section Head e-sign)")
    def act_technical_review(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=DecisionPinForm, title="Technical review — e-signature",
            handler=lambda obj, user, d: obj.technical_review(
                user, d["pin"], approve=d["decision"] == "approve", notes=d["notes"]),
            success="{n} result(s) reviewed.",
        )

    @admin.action(description="3. QA / administrative sign-off (QA Manager e-sign)")
    def act_qa_review(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=DecisionPinForm, title="QA sign-off — e-signature",
            handler=lambda obj, user, d: obj.qa_review(
                user, d["pin"], approve=d["decision"] == "approve", notes=d["notes"]),
            success="{n} result(s) processed by QA.",
        )

    @admin.action(description="Revise a draft reading (reason for change)")
    def act_revise(self, request, queryset):
        def handler(obj, user, d):
            values = {k: d[k] for k in ("numeric_reading", "qualitative_reading", "forensic_interpretation")
                      if d.get(k) not in (None, "")}
            if not values:
                raise ValidationError("Provide at least one new value.")
            obj.revise(user=user, reason_code=d["reason_code"], justification=d["justification"], **values)
        return run_workflow(self, request, queryset, form_class=ReviseForm, title="Revise reading",
                            handler=handler, success="{n} result(s) revised and logged.")

    @admin.action(description="Invalidate for authorized re-test (Section Head / QA e-sign)")
    def act_invalidate(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=ReasonPinForm, title="Invalidate for re-test — e-signature",
            handler=lambda obj, user, d: obj.invalidate_for_retest(user, d["pin"], d["reason"]),
            success="{n} result(s) invalidated.",
        )

    @admin.action(description="Create re-test run (from rejected / invalidated result)")
    def act_create_retest(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=ReasonForm, title="Create re-test",
            handler=lambda obj, user, d: obj.create_retest(analyst=user, reason=d["reason"]),
            success="{n} re-test run(s) created.",
        )

    @admin.action(description="Verify file / OCR hash integrity")
    def act_verify_integrity(self, request, queryset):
        bad = [str(r) for r in queryset if not self.integrity_ok(r)]
        if bad:
            self.message_user(request, "INTEGRITY FAILURE: " + "; ".join(bad), messages.ERROR)
        else:
            self.message_user(request, f"{queryset.count()} result(s) verified OK.", messages.SUCCESS)


# =========================================================
# 6. OOS investigations
# =========================================================
@admin.register(OOSInvestigation)
class OOSInvestigationAdmin(SignatureTrailMixin, LimsAdmin):
    edit_roles = ("analyst", "section_head", "qa_manager", "admin")
    list_display = ("oos_number", "test_result", "phase", "lab_error_found", "retest_authorized", "investigated_by", "created_at", "closed_at")
    list_filter = ("phase", "lab_error_found", "retest_authorized")
    search_fields = ("oos_number", "test_result__sample__sample_id", "test_result__method__method_code")
    actions = ["act_close"]
    fieldsets = (
        (None, {"fields": ("oos_number", "test_result", "phase", "investigated_by", "created_at")}),
        ("Investigation", {"fields": ("lab_error_found", "root_cause_summary", "capa_action_plan", "retest_authorized")}),
        ("Closure", {"fields": ("closed_by_qa", "closed_at", "signature_trail")}),
    )

    def has_add_permission(self, request, *args, **kwargs):
        return False  # opened automatically when a result is OOS

    def is_editable(self, obj):
        return obj is None or obj.phase != "closed"

    def get_readonly_fields(self, request, obj=None):
        ro = ["oos_number", "test_result", "investigated_by", "created_at", "closed_by_qa", "closed_at", "signature_trail"]
        if not has_role(request.user, ("section_head", "qa_manager")):
            ro.append("retest_authorized")  # only Section Head / QA may authorize a re-test
        return ro

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "phase":  # closing goes through the signed 'Close' action
            kwargs["choices"] = [c for c in OOSInvestigation.PHASE_CHOICES if c[0] != "closed"]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    @admin.action(description="Close investigation (QA Manager e-sign)")
    def act_close(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=NotesPinForm, title="Close OOS investigation — e-signature",
            handler=lambda obj, user, d: obj.close(user, d["pin"], d["notes"]),
            success="{n} investigation(s) closed.",
        )


# =========================================================
# 7. Certificates / reports
# =========================================================
@admin.register(CertificateOfAnalysis)
class CertificateOfAnalysisAdmin(SignatureTrailMixin, LimsAdmin):
    edit_roles = ("qa_manager", "admin")   # only to attach the final PDF once
    list_display = ("coa_number", "document_type", "sample", "approved_by", "issued_at", "status_badge", "has_pdf")
    list_filter = ("document_type", "is_revoked")
    search_fields = ("coa_number", "sample__sample_id", "verification_uuid")
    date_hierarchy = "issued_at"
    actions = ["act_revoke", "act_verify"]

    def has_add_permission(self, request, *args, **kwargs):
        return False  # issue from the Sample list ("Issue CoA / Forensic Report")

    def is_editable(self, obj):
        return obj is None or (not obj.is_revoked and not obj.pdf_sha256)

    @admin.display(description="Status")
    def status_badge(self, obj):
        return badge("REVOKED", "#b91c1c") if obj.is_revoked else badge("Valid", "#15803d")

    @admin.display(boolean=True, description="PDF")
    def has_pdf(self, obj):
        return bool(obj.pdf_sha256)

    @admin.display(description="Public verification path")
    def verification_link(self, obj):
        return obj.get_verification_path() if obj and obj.pk else "-"

    def get_readonly_fields(self, request, obj=None):
        names = [f.name for f in CertificateOfAnalysis._meta.fields if f.name not in ("id", "pdf_document")]
        return names + ["verification_link", "signature_trail"]

    @admin.action(description="Revoke certificate (QA Manager e-sign)", permissions=["change"])
    def act_revoke(self, request, queryset):
        return run_workflow(
            self, request, queryset, form_class=ReasonPinForm, title="Revoke certificate — e-signature",
            handler=lambda obj, user, d: obj.revoke(user, d["pin"], d["reason"]),
            success="{n} certificate(s) revoked.",
        )

    @admin.action(description="Verify certificate content / PDF integrity")
    def act_verify(self, request, queryset):
        bad = [c.coa_number for c in queryset if not c.verify_integrity()]
        if bad:
            self.message_user(request, "INTEGRITY FAILURE: " + ", ".join(bad), messages.ERROR)
        else:
            self.message_user(request, f"{queryset.count()} certificate(s) verified OK.", messages.SUCCESS)


# =========================================================
# 8. Read-only ledgers & audit trail
# =========================================================
@admin.register(ResultRevisionHistory)
class ResultRevisionHistoryAdmin(LedgerAdmin):
    list_display = ("changed_at", "test_result", "field_name", "old_value", "new_value", "reason_code", "changed_by")
    list_filter = ("reason_code", "field_name")
    search_fields = ("test_result__sample__sample_id", "justification")
    date_hierarchy = "changed_at"


@admin.register(ReagentUsage)
class ReagentUsageAdmin(LedgerAdmin):
    list_display = ("recorded_at", "test_result", "reagent", "quantity_used")
    search_fields = ("reagent__name", "reagent__batch_number", "test_result__sample__sample_id")
    date_hierarchy = "recorded_at"


@admin.register(InstrumentUsageLog)
class InstrumentUsageLogAdmin(LedgerAdmin):
    list_display = ("used_at", "instrument", "test_result", "used_by", "calibration_due_at_use")
    list_filter = ("instrument",)
    search_fields = ("instrument__asset_id", "test_result__sample__sample_id")
    date_hierarchy = "used_at"


@admin.register(SystemAuditTrail)
class SystemAuditTrailAdmin(LedgerAdmin):
    list_display = ("timestamp", "actor_username", "action", "model_name", "record_identifier", "ip_address")
    list_filter = ("action", "model_name", "actor_username")
    search_fields = ("actor_username", "record_identifier", "action", "model_name")
    date_hierarchy = "timestamp"
    actions = ["verify_chain"]
    readonly_fields = ("changes_pretty", "details_pretty")
    fieldsets = (
        (None, {"fields": ("timestamp", "actor", "actor_username", "action", "model_name", "record_identifier", "ip_address")}),
        ("What changed", {"fields": ("changes_pretty", "details_pretty")}),
        ("Tamper evidence", {"fields": ("prev_hash", "entry_hash")}),
    )

    @admin.display(description="Changes (field: [old, new])")
    def changes_pretty(self, obj):
        return format_html("<pre>{}</pre>", json.dumps(obj.changes, indent=2, default=str))

    @admin.display(description="Details")
    def details_pretty(self, obj):
        return format_html("<pre>{}</pre>", json.dumps(obj.details, indent=2, default=str))

    def get_readonly_fields(self, request, obj=None):
        return ("timestamp", "actor", "actor_username", "action", "model_name", "record_identifier",
                "ip_address", "prev_hash", "entry_hash", "changes_pretty", "details_pretty")

    @admin.action(description="Verify audit-trail hash chain (whole table)")
    def verify_chain(self, request, queryset):
        bad_id = SystemAuditTrail.verify_chain()
        if bad_id is None:
            self.message_user(request, "Audit trail hash chain is intact.", messages.SUCCESS)
        else:
            self.message_user(request, f"TAMPERING DETECTED: chain breaks at audit entry #{bad_id}.", messages.ERROR)