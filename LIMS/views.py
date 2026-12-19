"""
LIMS front-end views (app label: LIMS, URL namespace: lims).

Covers every model exposed in the admin:
  certificates, custody, clients, signatures, instrument-usage, instruments, staff, authorizations,
  oos, reagents, reagent-usage, revisions, batches, samples, audit, methods, results.

Design
------
* One generic list / detail / create / edit view driven by the RESOURCES registry below.
* Every state-changing business step (submit, review, QA, revise, retest, seal acknowledgement,
  issue / revoke CoA, close OOS, new method version, void ...) is an ACTION: a confirmation page that
  asks for the e-signature PIN where required, then calls the model method. The MODELS remain the
  authority for roles, separation of duties and stage transitions — the views only collect input,
  hide buttons that cannot apply, and turn model errors into readable messages.
* Append-only ledgers (signatures, revisions, usage logs, audit trail) are read-only here as well.
* A public, login-free endpoint verifies certificates by UUID: /verify/coa/<uuid>/ (mount urls at root).
"""
import json
from collections import namedtuple
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable, Optional
import base64
import io
import qrcode
import qrcode.image.svg

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404
from django.utils.html import format_html
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.timezone import localdate
from django.views import View
from django.views.decorators.cache import never_cache

from . import forms as f
from .models import (
    CertificateOfAnalysis, ChainOfCustodyLog, Client, ElectronicSignature, Instrument, InstrumentUsageLog,
    LabStaffProfile, MethodAuthorization, OOSInvestigation, ReagentStock, ReagentUsage, ResultRevisionHistory,
    Sample, SampleBatch, SystemAuditTrail, TestMethod, TestResult, SampleBankEntry
)

INTAKE, ANALYST, HEAD, QA, IN_CHARGE, ADMIN = "intake_officer", "analyst", "section_head", "qa_manager", "in_charge", "admin" 
PAGE_SIZE = 25



class Link:
    def __init__(self, text, url):
        self.text = text
        self.url = url

    def __str__(self):
        return format_html('<a href="{}">{}</a>', self.url, self.text)


class Badge:
    def __init__(self, text, css="muted"):
        self.text = text
        self.css = css

    def __str__(self):
        return format_html('<span class="badge badge-{}">{}</span>', self.css, self.text)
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


def dt(v):
    return timezone.localtime(v).strftime("%Y-%m-%d %H:%M") if v else "—"


BADGE_RULES = {
    "flag": {"pass": "good", "oos": "bad", "forensic_finding": "info", "pending": "muted"},
    "stage": {"approved": "good", "rejected_retest": "bad", "step1_draft": "muted"},
    "status": {"approved": "good", "rejected": "bad", "disposed": "muted", "calibrated": "good",
               "expired": "bad", "maintenance": "warn"},
    "phase": {"closed": "good"},
}
BOOL_BAD = {"is_revoked", "is_voided"}


def display_value(obj, name):
    """Human-readable cell for a field name, property, or callable(obj)."""
    if callable(name):
        return name(obj)
    try:
        field = obj._meta.get_field(name)
    except FieldDoesNotExist:
        val = getattr(obj, name, "")
        return _fmt(val() if callable(val) else val)
    if field.choices:
        raw = getattr(obj, name)
        text = getattr(obj, f"get_{name}_display")()
        css = BADGE_RULES.get(name, {}).get(raw)
        return Badge(text, css) if css else (text or "—")
    val = getattr(obj, name)
    if isinstance(val, bool):
        return Badge("Yes", "bad") if (val and name in BOOL_BAD) else ("Yes" if val else "No")
    if field.get_internal_type() == "FileField":
        return val.name or "—"
    if hasattr(val, "_meta"):
        return link(val)
    return _fmt(val)


def _fmt(val):
    if val is None or val == "":
        return "—"
    if isinstance(val, Decimal):
        return format(val.normalize(), "f")
    if isinstance(val, datetime):
        return dt(val)
    if isinstance(val, (dict, list)):
        return json.dumps(val, sort_keys=True, default=str) if val else "—"
    return val


def link(obj, text=None):
    res = MODEL_TO_RESOURCE.get(type(obj))
    if res is None:
        return text or str(obj)
    return Link(text or str(obj), reverse("lims:detail", args=[res.slug, obj.pk]))


def section(title, headers, rows, empty="Nothing recorded."):
    return {"title": title, "headers": headers, "rows": rows, "empty": empty}


def sig_section(obj):
    sigs = ElectronicSignature.objects.filter(
        content_type=ContentType.objects.get_for_model(obj), object_id=str(obj.pk)).order_by("signed_at")
    return section(
        "E-signatures", ["When", "Signer", "Role", "Meaning", "Record hash"],
        [[dt(s.signed_at), s.signer_printed_name, s.signer_role, s.get_meaning_display(), s.record_hash[:12] + "…"]
         for s in sigs], "No signatures yet.")


def pin_status(obj):
    if not obj.signature_pin_hash:
        return Badge("NOT SET", "warn")
    if obj.pin_locked_until and obj.pin_locked_until > timezone.now():
        return Badge("LOCKED", "bad")
    return Badge("Set", "good")


def seal_state(obj):
    if obj.seal_intact:
        return Badge("Intact", "good")
    return Badge("Broken (acknowledged)", "warn") if obj.seal_acknowledged_at else Badge("BROKEN — unacknowledged", "bad")


def reagent_state(obj):
    if obj.is_expired:
        return Badge("EXPIRED", "bad")
    return Badge("LOW STOCK", "warn") if obj.is_low_stock else Badge("OK", "good")


def instrument_state(obj):
    s = obj.effective_status
    return Badge({"calibrated": "Calibrated", "expired": "LOCKED — expired", "maintenance": "Maintenance"}[s],
                 {"calibrated": "good", "expired": "bad", "maintenance": "warn"}[s])


# =========================================================
# Resource registry
# =========================================================
@dataclass
class Resource:
    slug: str
    model: type
    title: str
    group: str
    columns: list                      # [(label, field-name | callable(obj))]
    search: tuple = ()
    filters: tuple = ()                # direct choice / boolean fields
    select_related: tuple = ()
    form: Optional[type] = None
    create_roles: Optional[tuple] = None   # None = creation not offered here
    edit_roles: Optional[tuple] = None     # None = editing not offered here
    read_roles: Optional[tuple] = None     # None = every active lab staff member
    can_edit: Callable = lambda obj: True
    queryset: Optional[Callable] = None    # fn(request, qs) -> qs
    before_save: Optional[Callable] = None  # fn(obj, request, creating)
    after_save: Optional[Callable] = None   # fn(obj, form, request, creating)
    extras: Optional[Callable] = None       # fn(request, obj) -> {"fields", "sections", "buttons"}
    exclude_detail: tuple = ()
    file_field: Optional[str] = None


# ----- save hooks -----
def _set_received_by(obj, request, creating):
    if creating:
        obj.received_by = request.user


def _set_performed_by(obj, request, creating):
    if creating:
        obj.performed_by = request.user


def _set_analyst(obj, request, creating):
    if creating:
        obj.analyst = request.user


def _set_authorized_by(obj, request, creating):
    if creating:
        obj.authorized_by = request.user


def _staff_after_save(obj, form, request, creating):
    pin = form.cleaned_data.get("new_pin")
    if pin:
        obj.set_pin(pin)
        SystemAuditTrail.record(action="E-SIGNATURE PIN SET/RESET", instance=obj,
                                details={"by": request.user.get_username()})


def _results_queryset(request, qs):
    # analysts see their own work; reviewers / QA see everything (mirrors the admin)
    if not request.user.is_superuser and role_of(request.user) == ANALYST:
        qs = qs.filter(analyst=request.user)
    return qs


# ----- detail extras -----
def create_button(request, slug, label, **query):
    res = RESOURCES[slug]
    if res.create_roles is None or not has_role(request.user, res.create_roles):
        return None
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    return Link(label, reverse("lims:create", args=[slug]) + (f"?{qs}" if qs else ""))


def sample_extras(request, obj):
    buttons = [{"label": "Print Thermal QR Label", "url": reverse("lims:sample-label", args=[obj.pk])},
               create_button(request, "custody", "+ Custody event", sample=obj.pk),
               create_button(request, "results", "+ Test result", sample=obj.pk)]
    return {
        "buttons": [b for b in buttons if b],
        "sections": [
            section("Chain of custody", ["When", "Event", "From", "To", "By", "Seal OK", "Authorization ref"],
                    [[dt(l.timestamp), l.get_event_type_display(), l.from_location or "—", l.to_location,
                      str(l.performed_by), "Yes" if l.seal_verified_intact else Badge("No", "bad"),
                      l.authorization_ref or "—"] for l in obj.custody_logs.select_related("performed_by")]),
            section("Test results", ["Result", "Flag", "Stage", "Analyst"],
                    [[link(r), display_value(r, "flag"), display_value(r, "stage"), str(r.analyst)]
                     for r in obj.results.select_related("method", "analyst")]),
            section("Sub-samples / extracts", ["Sample", "Status", "Location"],
                    [[link(c), display_value(c, "status"), c.current_location] for c in obj.child_samples.all()]),
            section("Certificates / reports", ["Number", "Type", "Issued", "Status"],
                    [[link(c), c.get_document_type_display(), dt(c.issued_at), display_value(c, "is_revoked")]
                     for c in obj.certificates.all()]),
            sig_section(obj),
        ],
    }


def batch_extras(request, obj):
    return {"sections": [section("Samples", ["Sample", "Ext. ref", "Status", "Seal", "Location"],
                                 [[link(s), s.external_ref_code or "—", display_value(s, "status"),
                                   seal_state(s), s.current_location] for s in obj.samples.all()])]}


def client_extras(request, obj):
    return {"sections": [section("Batches / cases", ["Batch", "Category", "Title", "Received"],
                                 [[link(b), b.get_batch_category_display(), b.product_or_case_title, dt(b.received_at)]
                                  for b in obj.batches.all()])]}


def result_extras(request, obj):
    try:
        integrity = Badge("OK", "good") if obj.verify_integrity() else Badge("FAILED", "bad")
    except Exception:
        integrity = Badge("UNVERIFIABLE", "warn")
    fields = [("Hash integrity (printout / OCR)", integrity)]
    oos = getattr(obj, "oos_case", None)
    if oos:
        fields.append(("OOS investigation", link(oos)))
    if obj.retest_of_id:
        fields.append(("Re-test of", link(obj.retest_of)))
    buttons = [create_button(request, "custody", "+ Custody event", sample=obj.sample_id)]
    return {
        "fields": fields,
        "buttons": [b for b in buttons if b],
        "sections": [
            section("Reagents consumed", ["Reagent", "Batch", "Quantity", "When"],
                    [[link(u.reagent), u.reagent.batch_number, f"{u.quantity_used} {u.reagent.unit}", dt(u.recorded_at)]
                     for u in obj.reagent_usages.select_related("reagent")]),
            section("Revision history (reason for change)", ["When", "Field", "Old", "New", "Reason", "Justification", "By"],
                    [[dt(r.changed_at), r.field_name, r.old_value or "—", r.new_value or "—",
                      r.get_reason_code_display(), r.justification, str(r.changed_by)] for r in obj.revisions.all()]),
            section("Instrument use", ["Instrument", "When", "Calibration due"],
                    [[link(u.instrument), dt(u.used_at), u.calibration_due_at_use]
                     for u in obj.instrument_usage.select_related("instrument")]),
            section("Re-tests", ["Result", "Stage"], [[link(r), display_value(r, "stage")] for r in obj.retests.all()]),
            sig_section(obj),
        ],
    }


def instrument_extras(request, obj):
    return {"sections": [section("Recent use (25)", ["When", "Result", "By", "Calibration due"],
                                 [[dt(u.used_at), link(u.test_result), str(u.used_by), u.calibration_due_at_use]
                                  for u in obj.usage_logs.select_related("test_result", "used_by")[:25]])]}


def reagent_extras(request, obj):
    return {"sections": [section("Recent consumption (25)", ["When", "Result", "Quantity"],
                                 [[dt(u.recorded_at), link(u.test_result), u.quantity_used]
                                  for u in obj.usages.select_related("test_result")[:25]])]}


def method_extras(request, obj):
    return {"sections": [section("All versions", ["Version", "Spec", "From", "To", "Active"],
                                 [[link(m, f"v{m.version}"), m.specification_display, m.effective_from,
                                   m.effective_to or "—", display_value(m, "is_active")]
                                  for m in TestMethod.objects.filter(method_code=obj.method_code).order_by("-version")])]}


def staff_extras(request, obj):
    return {"sections": [section("Method authorizations", ["Method", "Authorized on", "Expires", "Authorized by", "Active"],
                                 [[link(a, a.method_code), a.authorized_on, a.expires_on or "—",
                                   str(a.authorized_by), display_value(a, "is_active")]
                                  for a in obj.user.method_authorizations.all()])]}


def oos_extras(request, obj):
    return {"fields": [("Test result", link(obj.test_result))], "sections": [sig_section(obj)]}


def coa_extras(request, obj):
    try:
        integrity = Badge("OK", "good") if obj.verify_integrity() else Badge("FAILED", "bad")
    except Exception:
        integrity = Badge("UNVERIFIABLE", "warn")
    return {
        "fields": [("Public verification URL", request.build_absolute_uri(obj.get_verification_path())),
                   ("Content / PDF integrity", integrity)],
        "sections": [
            section("Results covered", ["Result", "Reported", "Flag", "Spec"],
                    [[link(r), _fmt(r.reported_value if r.reported_value is not None else (r.qualitative_reading or None)),
                      display_value(r, "flag"), r.method.specification_display]
                     for r in CertificateOfAnalysis.latest_results(obj.sample)]),
            sig_section(obj),
        ],
    }


def audit_extras(request, obj):
    return {"sections": [
        {"title": "Changes (field: [old, new])", "pre": json.dumps(obj.changes, indent=2, default=str)},
        {"title": "Details", "pre": json.dumps(obj.details, indent=2, default=str)},
    ]}


def signature_extras(request, obj):
    rec = obj.record
    return {"fields": [("Signed record", link(rec) if rec is not None else f"{obj.content_type} #{obj.object_id}")]}

def _save_sample_bank(obj, request, creating):
    if obj.status == "in_storage" and not obj.received_by:
        obj.received_by = request.user
        if not obj.received_at:
            obj.received_at = timezone.now()
    if obj.status in ("discarded", "returned_client") and not obj.discarded_by:
        obj.discarded_by = request.user
        obj.discarded_at = timezone.now()

RESOURCES = {r.slug: r for r in [
    # ---- Intake & custody ----
    Resource("clients", Client, "Clients", "Intake & Custody",
             [("Name", "name"), ("Type", "client_type"), ("Code", "registration_or_station_code"),
              ("Contact", "contact_person"), ("Phone", "phone")],
             search=("name", "registration_or_station_code", "contact_person"), filters=("client_type",),
             form=f.ClientForm, create_roles=(INTAKE, QA, ADMIN), edit_roles=(INTAKE, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, extras=client_extras),
    Resource("sample-bank", SampleBankEntry, "Sample Bank", "Intake & Custody",
             [("Bank ID", "bank_id"), ("Sample", "sample"), ("Type", "entry_type"),
              ("Status", "status"), ("Qty", "quantity_retained"), ("Location", "storage_location"),
              ("Seal", lambda o: "Intact" if o.is_sealed else Badge("Unsealed", "bad")),
              ("Retain until", "retention_until")],
             search=("bank_id", "sample__sample_id", "storage_location", "seal_number"),
             filters=("entry_type", "status", "is_sealed"),
             select_related=("sample", "received_by", "discarded_by"),
             form=f.SampleBankForm,
             create_roles=(INTAKE, ANALYST, HEAD, QA, IN_CHARGE, ADMIN),
             edit_roles=(INTAKE, HEAD, QA, IN_CHARGE, ADMIN),
             can_edit=lambda o: not o.is_voided and o.status not in ("discarded", "returned_client"),
             queryset=lambda req, qs: qs.filter(is_voided=False),
             before_save=_save_sample_bank),
    Resource("batches", SampleBatch, "Batches / Cases", "Intake & Custody",
             [("Batch / case #", "batch_number"), ("Category", "batch_category"), ("Client", "client"),
              ("Product / case", "product_or_case_title"), ("Received", "received_at")],
             search=("batch_number", "product_or_case_title", "fir_or_court_ref", "client__name"),
             filters=("batch_category",), select_related=("client",),
             form=f.SampleBatchForm, create_roles=(INTAKE, QA, ADMIN), edit_roles=(INTAKE, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, before_save=_set_received_by, extras=batch_extras),
    Resource("samples", Sample, "Samples", "Intake & Custody",
             [("Sample ID", "sample_id"), ("Batch", "batch"), ("Ext. ref", "external_ref_code"),
              ("Status", "status"), ("Seal", seal_state), ("Location", "current_location"),
              ("Retain until", "retention_until")],
             search=("sample_id", "external_ref_code", "batch__batch_number", "batch__fir_or_court_ref"),
             filters=("status", "storage_condition", "seal_intact"), select_related=("batch",),
             form=f.SampleForm, create_roles=(INTAKE, QA, ADMIN), edit_roles=(INTAKE, HEAD, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, extras=sample_extras),
    Resource("custody", ChainOfCustodyLog, "Chain of custody", "Intake & Custody",
             [("When", "timestamp"), ("Sample", "sample"), ("Event", "event_type"), ("From", "from_location"),
              ("To", "to_location"), ("By", "performed_by"), ("Seal OK", "seal_verified_intact")],
             search=("sample__sample_id", "to_location", "witness_or_recipient", "authorization_ref"),
             filters=("event_type", "seal_verified_intact"), select_related=("sample", "performed_by"),
             form=f.ChainOfCustodyForm, create_roles=(INTAKE, ANALYST, HEAD, QA, ADMIN),
             before_save=_set_performed_by),
    # ---- Testing ----
    Resource("results", TestResult, "Test results", "Testing",
             [("Sample", "sample"), ("Method", lambda o: f"{o.method.method_code} v{o.method.version}"),
              ("Run", "run_number"), ("Flag", "flag"), ("Stage", "stage"), ("Analyst", "analyst"),
              ("Submitted", "submitted_at")],
             search=("sample__sample_id", "method__method_code", "method__name"),
             filters=("flag", "stage"), select_related=("sample", "method", "analyst"),
             form=f.TestResultEntryForm, create_roles=(ANALYST,), edit_roles=(ANALYST,),
             can_edit=lambda o: o.stage == "step1_draft" and o.flag == "pending",
             queryset=_results_queryset, before_save=_set_analyst, extras=result_extras,
             file_field="instrument_printout"),
    Resource("methods", TestMethod, "Test methods", "Testing",
             [("Code", "method_code"), ("Ver.", "version"), ("Name", "name"), ("Type", "result_type"),
              ("Specification", "specification_display"), ("Effective from", "effective_from"),
              ("To", "effective_to"), ("Active", "is_active")],
             search=("method_code", "name", "standard_ref"), filters=("result_type", "is_active"),
             form=f.TestMethodForm, create_roles=(HEAD, QA, ADMIN), edit_roles=(HEAD, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, extras=method_extras, file_field="sop_document"),
    Resource("authorizations", MethodAuthorization, "Method authorizations", "Testing",
             [("Analyst", "user"), ("Method", "method_code"), ("Authorized by", "authorized_by"),
              ("On", "authorized_on"), ("Expires", "expires_on"), ("Active", "is_active")],
             search=("user__username", "user__first_name", "user__last_name", "method_code"),
             filters=("is_active",), select_related=("user", "authorized_by"),
             form=f.MethodAuthorizationForm, create_roles=(HEAD, QA, ADMIN), edit_roles=(HEAD, QA, ADMIN),
             before_save=_set_authorized_by),
    Resource("oos", OOSInvestigation, "OOS investigations", "Testing",
             [("OOS #", "oos_number"), ("Result", "test_result"), ("Phase", "phase"),
              ("Lab error", "lab_error_found"), ("Re-test auth.", "retest_authorized"),
              ("Investigator", "investigated_by"), ("Opened", "created_at"), ("Closed", "closed_at")],
             search=("oos_number", "test_result__sample__sample_id", "test_result__method__method_code"),
             filters=("phase", "lab_error_found"), select_related=("test_result", "investigated_by"),
             form=f.OOSInvestigationForm, edit_roles=(ANALYST, HEAD, QA, ADMIN),
             can_edit=lambda o: o.phase != "closed", extras=oos_extras),
    Resource("certificates", CertificateOfAnalysis, "Certificates & reports", "Testing",
             [("Number", "coa_number"), ("Type", "document_type"), ("Sample", "sample"),
              ("Approved by", "approved_by"), ("Issued", "issued_at"), ("Revoked", "is_revoked"),
              ("PDF", lambda o: "Yes" if o.pdf_sha256 else "—")],
             search=("coa_number", "sample__sample_id", "verification_uuid"),
             filters=("document_type", "is_revoked"), select_related=("sample", "approved_by"),
             extras=coa_extras, file_field="pdf_document"),
    # ---- Inventory & equipment ----
    Resource("reagents", ReagentStock, "Reagent stock", "Inventory & Equipment",
             [("Name", "name"), ("Catalog", "catalog_code"), ("Batch", "batch_number"), ("Hazard", "hazard_class"),
              ("Quantity", lambda o: f"{o.quantity_available} {o.unit}"), ("Expiry", "expiry_date"),
              ("State", reagent_state)],
             search=("name", "catalog_code", "batch_number"), filters=("hazard_class",),
             form=f.ReagentStockForm, create_roles=(ANALYST, HEAD, QA, ADMIN), edit_roles=(ANALYST, HEAD, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, extras=reagent_extras, file_field="msds_document"),
    Resource("reagent-usage", ReagentUsage, "Reagent usage", "Inventory & Equipment",
             [("When", "recorded_at"), ("Result", "test_result"), ("Reagent", "reagent"), ("Quantity", "quantity_used")],
             search=("reagent__name", "reagent__batch_number", "test_result__sample__sample_id"),
             select_related=("test_result", "reagent")),
    Resource("instruments", Instrument, "Instruments", "Inventory & Equipment",
             [("Asset ID", "asset_id"), ("Name", "name"), ("Category", "category"), ("Location", "location"),
              ("Calibrated", "last_calibrated"), ("Due", "next_due_date"), ("Live status", instrument_state)],
             search=("asset_id", "name", "serial_number", "category"), filters=("status",),
             form=f.InstrumentForm, create_roles=(HEAD, QA, ADMIN), edit_roles=(HEAD, QA, ADMIN),
             can_edit=lambda o: not o.is_voided, extras=instrument_extras, file_field="calibration_certificate"),
    Resource("instrument-usage", InstrumentUsageLog, "Instrument usage", "Inventory & Equipment",
             [("When", "used_at"), ("Instrument", "instrument"), ("Result", "test_result"), ("By", "used_by"),
              ("Cal. due at use", "calibration_due_at_use")],
             search=("instrument__asset_id", "test_result__sample__sample_id"),
             select_related=("instrument", "test_result", "used_by")),
    # ---- Compliance ----
    Resource("signatures", ElectronicSignature, "Electronic signatures", "Compliance",
             [("Signed", "signed_at"), ("Signer", "signer_printed_name"), ("Role", "signer_role"),
              ("Meaning", "meaning"), ("Record type", "content_type"), ("Record #", "object_id")],
             search=("signer_printed_name", "signer_employee_id", "object_id"), filters=("meaning",),
             select_related=("content_type",), extras=signature_extras),
    Resource("revisions", ResultRevisionHistory, "Result revisions", "Compliance",
             [("When", "changed_at"), ("Result", "test_result"), ("Field", "field_name"), ("Old", "old_value"),
              ("New", "new_value"), ("Reason", "reason_code"), ("By", "changed_by")],
             search=("test_result__sample__sample_id", "justification"), filters=("reason_code",),
             select_related=("test_result", "changed_by")),
    Resource("audit", SystemAuditTrail, "Audit trail", "Compliance",
             [("When", "timestamp"), ("User", "actor_username"), ("Action", "action"), ("Model", "model_name"),
              ("Record", "record_identifier"), ("IP", "ip_address")],
             search=("actor_username", "record_identifier", "action", "model_name"),
             read_roles=(ADMIN, QA), extras=audit_extras, exclude_detail=("changes", "details")),
    Resource("staff", LabStaffProfile, "Lab staff", "Compliance",
             [("User", "user"), ("Role", "role"), ("Employee ID", "employee_id"), ("Department", "department"),
              ("Active", "is_active_staff"), ("PIN", pin_status)],
             search=("user__username", "user__first_name", "user__last_name", "employee_id"),
             filters=("role", "is_active_staff"), select_related=("user",),
             form=f.LabStaffProfileForm, create_roles=(ADMIN,), edit_roles=(ADMIN,),
             read_roles=(ADMIN, QA), after_save=_staff_after_save, extras=staff_extras,
             exclude_detail=("signature_pin_hash",)),
]}
MODEL_TO_RESOURCE = {r.model: r for r in RESOURCES.values()}
GROUP_ORDER = ["Intake & Custody", "Testing", "Inventory & Equipment", "Compliance"]


# =========================================================
# Workflow actions (PIN-confirmed business steps)
# =========================================================
@dataclass
class Action:
    label: str
    form: type
    handler: Callable                     # (obj, user, cleaned_data) -> Optional[model instance]
    roles: Optional[tuple] = None
    when: Callable = lambda obj, user: True
    success: str = "Done."
    danger: bool = False


def _void(obj, user, d):
    obj.void(user, d["reason"])


def _void_action(roles):
    return Action("Void record", f.ReasonForm, _void, roles=roles, when=lambda o, u: not o.is_voided,
                  success="Record voided.", danger=True)


def _revise(obj, user, d):
    values = {k: d[k] for k in ("numeric_reading", "qualitative_reading", "forensic_interpretation")
              if d.get(k) not in (None, "")}
    if not values:
        raise ValidationError("Provide at least one new value.")
    obj.revise(user=user, reason_code=d["reason_code"], justification=d["justification"], **values)


def _add_reagent(obj, user, d):
    ReagentUsage.objects.create(test_result=obj, reagent=d["reagent"], quantity_used=d["quantity_used"])


def _attach_pdf(obj, user, d):
    obj.attach_pdf(d["pdf"])


def _unlock(obj, user, d):
    LabStaffProfile.objects.filter(pk=obj.pk).update(failed_pin_attempts=0, pin_locked_until=None)
    SystemAuditTrail.record(action="E-SIGNATURE PIN UNLOCKED", instance=obj, actor=user)


def _owns(o, u):
    return o.analyst_id == u.pk


ACTIONS = {
    "results": {
        "submit": Action("Submit for technical review", f.NotesPinForm,
                         lambda o, u, d: o.submit_for_review(u, d["pin"], d["notes"]), roles=(ANALYST,),
                         when=lambda o, u: o.stage == "step1_draft" and o.flag != "pending" and _owns(o, u),
                         success="Submitted for technical review."),
        "technical-review": Action("Technical review", f.DecisionPinForm,
                                   lambda o, u, d: o.technical_review(u, d["pin"], approve=d["decision"] == "approve", notes=d["notes"]),
                                   roles=(HEAD,), when=lambda o, u: o.stage == "step2_review" and not _owns(o, u),
                                   success="Technical review recorded."),
        "qa-review": Action("QA sign-off", f.DecisionPinForm,
                            lambda o, u, d: o.qa_review(u, d["pin"], approve=d["decision"] == "approve", notes=d["notes"]),
                            roles=(QA,), when=lambda o, u: o.stage == "step3_qa" and u.pk not in (o.analyst_id, o.section_head_id),
                            success="QA decision recorded."),
        "revise": Action("Revise reading", f.ReviseForm, _revise, roles=(ANALYST,),
                         when=lambda o, u: o.stage == "step1_draft" and o.flag != "pending" and _owns(o, u),
                         success="Reading revised and logged."),
        "add-reagent": Action("Record reagent used", f.AddReagentForm, _add_reagent, roles=(ANALYST,),
                              when=lambda o, u: o.stage == "step1_draft", success="Reagent consumption recorded."),
        "invalidate": Action("Invalidate for re-test", f.ReasonPinForm,
                             lambda o, u, d: o.invalidate_for_retest(u, d["pin"], d["reason"]), roles=(HEAD, QA),
                             when=lambda o, u: (o.stage not in TestResult.TERMINAL_STAGES
                                                and getattr(o, "oos_case", None) is not None
                                                and o.oos_case.lab_error_found and o.oos_case.retest_authorized),
                             success="Result invalidated.", danger=True),
        "retest": Action("Create re-test run", f.ReasonForm,
                         lambda o, u, d: o.create_retest(analyst=u, reason=d["reason"]), roles=(ANALYST,),
                         when=lambda o, u: o.stage == "rejected_retest" and not o.retests.exists(),
                         success="Re-test run created."),
    },
    "samples": {
        "ack-seal": Action("Acknowledge seal breach", f.SealAckForm,
                           lambda o, u, d: o.acknowledge_seal_breach(u, d["pin"], d["note"]), roles=(HEAD, QA),
                           when=lambda o, u: not o.seal_intact and not o.seal_acknowledged_at,
                           success="Seal breach acknowledged."),
        "issue-coa": Action("Issue certificate / report", f.IssueCoAForm,
                            lambda o, u, d: CertificateOfAnalysis.issue(sample=o, user=u, pin=d["pin"], document_type=d["document_type"]),
                            roles=(QA,),
                            when=lambda o, u: o.results.exists() and not o.certificates.filter(is_revoked=False).exists(),
                            success="Certificate issued."),
        "void": _void_action((INTAKE, QA, ADMIN)),
    },
    "oos": {
        "close": Action("Close investigation", f.NotesPinForm, lambda o, u, d: o.close(u, d["pin"], d["notes"]),
                        roles=(QA,), when=lambda o, u: o.phase != "closed", success="Investigation closed."),
    },
    "certificates": {
        "attach-pdf": Action("Attach final PDF", f.AttachPdfForm, _attach_pdf, roles=(QA, ADMIN),
                             when=lambda o, u: not o.is_revoked and not o.pdf_sha256, success="PDF attached and hashed."),
        "revoke": Action("Revoke certificate", f.ReasonPinForm, lambda o, u, d: o.revoke(u, d["pin"], d["reason"]),
                         roles=(QA,), when=lambda o, u: not o.is_revoked, success="Certificate revoked.", danger=True),
    },
    "methods": {
        "new-version": Action("Create new version", f.NewVersionForm,
                              lambda o, u, d: o.new_version(**{k: v for k, v in d.items() if v not in (None, "")}),
                              roles=(HEAD, QA, ADMIN), when=lambda o, u: o.is_active and not o.is_voided,
                              success="New version created; previous version retired."),
        "void": _void_action((HEAD, QA, ADMIN)),
    },
    "clients": {"void": _void_action((INTAKE, QA, ADMIN))},
    "batches": {"void": _void_action((INTAKE, QA, ADMIN))},
    "reagents": {"void": _void_action((QA, ADMIN))},
    "instruments": {"void": _void_action((QA, ADMIN))},
    "staff": {
        "unlock": Action("Unlock PIN", f.EmptyForm, _unlock, roles=(ADMIN,),
                         when=lambda o, u: bool(o.failed_pin_attempts or o.pin_locked_until),
                         success="PIN unlocked."),
    },
}


# =========================================================
# Base mixins / context
# =========================================================
def base_context(request, **extra):
    groups = {}
    for r in RESOURCES.values():
        if r.read_roles and not has_role(request.user, r.read_roles):
            continue
        groups.setdefault(r.group, []).append({"title": r.title, "url": reverse("lims:list", args=[r.slug])})
    nav = [{"name": g, "items": groups[g]} for g in GROUP_ORDER if g in groups]
    role = role_of(request.user) or ("superuser" if request.user.is_superuser else "")
    return {"nav_groups": nav, "user_role": role, **extra}


class LabStaffRequiredMixin(LoginRequiredMixin):
    """Authenticated + active LabStaffProfile (superusers pass). Optional `allowed_roles`."""
    allowed_roles = None

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not request.user.is_superuser:
            role = role_of(request.user)
            if role is None:
                raise PermissionDenied("Your account has no active laboratory profile.")
            if self.allowed_roles and role not in self.allowed_roles:
                raise PermissionDenied("Your role cannot access this page.")
        return super().dispatch(request, *args, **kwargs)


def get_resource(slug):
    try:
        return RESOURCES[slug]
    except KeyError:
        raise Http404("Unknown resource")


def check_read(request, resource):
    if resource.read_roles and not has_role(request.user, resource.read_roles):
        raise PermissionDenied("Your role cannot view this section.")


def resource_queryset(request, resource):
    qs = resource.model._default_manager.all()
    if resource.select_related:
        qs = qs.select_related(*resource.select_related)
    if resource.queryset:
        qs = resource.queryset(request, qs)
    return qs


# =========================================================
# Dashboard
# =========================================================

class DashboardView(LabStaffRequiredMixin, View):
    def get(self, request):
        user = request.user
        today = localdate()
        soon = today + timedelta(days=30)
        panels = []

        def panel(title, qs, headers, row_fn, url=None, limit=10):
            panels.append({
                "title": title,
                "count": qs.count(),
                "headers": headers,
                "url": url,
                "rows": [row_fn(o) for o in qs[:limit]],
            })

        res_row = lambda r: [link(r), display_value(r, "flag"), display_value(r, "stage"), str(r.analyst)]
        base = TestResult.objects.select_related("sample", "method", "analyst")

        # Tier 1: Analyst Drafts
        if has_role(user, (ANALYST,)):
            panel(
                "My draft results",
                base.filter(stage="step1_draft", analyst=user),
                ["Result", "Flag", "Stage", "Analyst"],
                res_row,
            )

        # Tier 2: Technical Review (Senior Chemist / Section Head)
        if has_role(user, (HEAD, QA, IN_CHARGE, ADMIN)):
            panel(
                "Awaiting technical review",
                base.filter(stage="step2_review").exclude(analyst=user),
                ["Result", "Flag", "Stage", "Analyst"],
                res_row,
            )

        # Tier 3: Administration / QA Review
        if has_role(user, (QA, ADMIN)):
            panel(
                "Awaiting Admin / QA review",
                base.filter(stage="step3_qa"),
                ["Result", "Flag", "Stage", "Analyst"],
                res_row,
            )

        # Tier 4: Concerned In-Charge Final Approval & Release
        if has_role(user, (IN_CHARGE, ADMIN)):
            panel(
                "Awaiting Concerned In-Charge approval",
                base.filter(stage="step4_incharge"),
                ["Result", "Flag", "Stage", "Analyst"],
                res_row,
            )

        panel(
            "Open OOS investigations",
            OOSInvestigation.objects.exclude(phase="closed").select_related("test_result"),
            ["OOS", "Result", "Phase"],
            lambda o: [link(o), link(o.test_result), display_value(o, "phase")],
            url=reverse("lims:list", args=["oos"]),
        )

        panel(
            "Seal breaches awaiting acknowledgement",
            Sample.objects.filter(seal_intact=False, seal_acknowledged_at__isnull=True, is_voided=False),
            ["Sample", "Status", "Location"],
            lambda s: [link(s), display_value(s, "status"), s.current_location],
        )

        panel(
            "Instruments: expired or due within 30 days",
            Instrument.objects.filter(is_voided=False, next_due_date__lte=soon).order_by("next_due_date"),
            ["Instrument", "Due", "Status"],
            lambda i: [link(i), i.next_due_date, instrument_state(i)],
        )

        panel(
            "Reagents: expired, low or expiring within 30 days",
            ReagentStock.objects.filter(is_voided=False)
            .filter(Q(expiry_date__lte=soon) | Q(quantity_available__lte=F("low_stock_threshold")))
            .order_by("expiry_date"),
            ["Reagent", "Expiry", "State"],
            lambda r: [link(r), r.expiry_date, reagent_state(r)],
        )

        panel(
            "Recently issued certificates",
            CertificateOfAnalysis.objects.select_related("sample").order_by("-issued_at"),
            ["Certificate", "Sample", "Issued"],
            lambda c: [link(c), link(c.sample), dt(c.issued_at)],
            limit=5,
        )

        panel(
            "Sample Bank: retention hold expired (due for disposal/return)",
            SampleBankEntry.objects.filter(
                is_voided=False,
                status="in_storage",
                retention_until__isnull=False,
                retention_until__lte=today,
            ).select_related("sample"),
            ["Bank ID", "Sample", "Qty", "Location", "Hold Until"],
            lambda b: [
                link(b),
                link(b.sample),
                b.quantity_retained or "—",
                b.storage_location or "—",
                b.retention_until,
            ],
            url=reverse("lims:list", args=["sample-bank"]),
        )

        return render(request, "LIMS/dashboard.html", base_context(request, panels=panels))


# =========================================================
# Generic list
# =========================================================
class ResourceListView(LabStaffRequiredMixin, View):
    def get(self, request, slug):
        res = get_resource(slug)
        check_read(request, res)
        qs = resource_queryset(request, res)
        GET = request.GET

        if any(fld.name == "is_voided" for fld in res.model._meta.fields) and GET.get("show_voided") != "1":
            qs = qs.filter(is_voided=False)

        q = GET.get("q", "").strip()
        if q and res.search:
            cond = Q()
            for name in res.search:
                cond |= Q(**{f"{name}__icontains": q})
            qs = qs.filter(cond)

        filters = []
        for name in res.filters:
            fld = res.model._meta.get_field(name)
            selected = GET.get(name, "")
            if fld.choices:
                options = [(str(v), lbl) for v, lbl in fld.flatchoices]
                if selected in dict(options):
                    qs = qs.filter(**{name: selected})
            else:  # boolean
                options = [("1", "Yes"), ("0", "No")]
                if selected in ("0", "1"):
                    qs = qs.filter(**{name: selected == "1"})
            filters.append({"name": name, "label": fld.verbose_name.capitalize(), "options": options, "selected": selected})

        if not qs.query.order_by and not res.model._meta.ordering:
            qs = qs.order_by("-pk")
        page = Paginator(qs, PAGE_SIZE).get_page(GET.get("page"))
        rows = [{"url": reverse("lims:detail", args=[slug, o.pk]),
                 "cells": [display_value(o, col) for _, col in res.columns]} for o in page]
        params = GET.copy()
        params.pop("page", None)
        return render(request, "LIMS/list.html", base_context(
            request, resource=res, headers=[h for h, _ in res.columns], rows=rows, page=page, q=q, filters=filters,
            has_voided=any(fld.name == "is_voided" for fld in res.model._meta.fields),
            show_voided=GET.get("show_voided") == "1", query=params.urlencode(),
            can_create=bool(res.form and res.create_roles is not None and has_role(request.user, res.create_roles)),
            extra_links=[("Verify hash chain", reverse("lims:verify-chain"))] if slug == "audit" else [],
        ))


# =========================================================
# Generic detail
# =========================================================
class ResourceDetailView(LabStaffRequiredMixin, View):
    def get(self, request, slug, pk):
        res = get_resource(slug)
        check_read(request, res)
        obj = get_object_or_404(resource_queryset(request, res), pk=pk)

        fields = []
        for fld in obj._meta.concrete_fields:
            if fld.name == "id" or fld.name in res.exclude_detail:
                continue
            label = fld.verbose_name.capitalize()
            if fld.get_internal_type() == "FileField" and fld.name == res.file_field and getattr(obj, fld.name):
                fields.append((label, Link("Download", reverse("lims:file", args=[slug, obj.pk, fld.name]))))
            else:
                fields.append((label, display_value(obj, fld.name)))

        extra = res.extras(request, obj) if res.extras else {}
        fields += extra.get("fields", [])

        actions = []
        for key, act in ACTIONS.get(slug, {}).items():
            if act.roles and not has_role(request.user, act.roles):
                continue
            try:
                ok = act.when(obj, request.user)
            except Exception:
                ok = False
            if ok:
                actions.append({"label": act.label, "danger": act.danger,
                                "url": reverse("lims:action", args=[slug, obj.pk, key])})

        edit_url = None
        if (res.form and res.edit_roles is not None and has_role(request.user, res.edit_roles) and res.can_edit(obj)):
            edit_url = reverse("lims:edit", args=[slug, obj.pk])

        return render(request, "LIMS/detail.html", base_context(
            request, resource=res, object=obj, fields=fields, sections=extra.get("sections", []),
            buttons=extra.get("buttons", []), actions=actions, edit_url=edit_url))


# =========================================================
# Generic create / edit
# =========================================================
class ResourceEditView(LabStaffRequiredMixin, View):
    template_name = "LIMS/form.html"

    def setup_resource(self, request, slug, pk):
        res = get_resource(slug)
        if res.form is None:
            raise Http404("This section is read-only.")
        if pk is None:
            if res.create_roles is None or not has_role(request.user, res.create_roles):
                raise PermissionDenied("Your role cannot create this record.")
            obj = None
        else:
            if res.edit_roles is None or not has_role(request.user, res.edit_roles):
                raise PermissionDenied("Your role cannot edit this record.")
            obj = get_object_or_404(resource_queryset(request, res), pk=pk)
            if not res.can_edit(obj):
                raise PermissionDenied("This record is locked. Use the available workflow actions instead.")
        return res, obj

    def render_form(self, request, res, obj, form):
        return render(request, self.template_name, base_context(
            request, resource=res, object=obj, form=form,
            title=(f"Edit {res.title}: {obj}" if obj else f"New — {res.title}"),
            cancel_url=reverse("lims:detail", args=[res.slug, obj.pk]) if obj else reverse("lims:list", args=[res.slug])))

    def get(self, request, slug, pk=None):
        res, obj = self.setup_resource(request, slug, pk)
        form = res.form(instance=obj, user=request.user)
        if obj is None:
            form.initial.update({k: v for k, v in request.GET.items() if k in form.fields})
        return self.render_form(request, res, obj, form)

    def post(self, request, slug, pk=None):
        res, obj = self.setup_resource(request, slug, pk)
        creating = obj is None
        form = res.form(request.POST, request.FILES, instance=obj, user=request.user)
        if form.is_valid():
            try:
                with transaction.atomic():
                    instance = form.save(commit=False)
                    if res.before_save:
                        res.before_save(instance, request, creating)
                    instance.save()
                    form.save_m2m()
                    if res.after_save:
                        res.after_save(instance, form, request, creating)
            except (ValidationError, PermissionError, PermissionDenied) as exc:
                form.add_error(None, exc_text(exc))
            else:
                messages.success(request, f"{res.title}: record {'created' if creating else 'updated'}.")
                return redirect("lims:detail", slug=slug, pk=instance.pk)
        return self.render_form(request, res, obj, form)


# =========================================================
# Workflow actions
# =========================================================
class WorkflowActionView(LabStaffRequiredMixin, View):
    template_name = "LIMS/confirm.html"

    def prepare(self, request, slug, pk, key):
        res = get_resource(slug)
        check_read(request, res)
        act = ACTIONS.get(slug, {}).get(key)
        if act is None:
            raise Http404("Unknown action")
        if act.roles and not has_role(request.user, act.roles):
            raise PermissionDenied("Your role cannot perform this action.")
        obj = get_object_or_404(resource_queryset(request, res), pk=pk)
        if not act.when(obj, request.user):
            messages.error(request, "This action is not available for the record in its current state.")
            return res, act, obj, False
        return res, act, obj, True

    def render_form(self, request, res, act, obj, form):
        return render(request, self.template_name, base_context(
            request, resource=res, object=obj, action=act, form=form,
            cancel_url=reverse("lims:detail", args=[res.slug, obj.pk])))

    def get(self, request, slug, pk, key):
        res, act, obj, ok = self.prepare(request, slug, pk, key)
        if not ok:
            return redirect("lims:detail", slug=slug, pk=pk)
        return self.render_form(request, res, act, obj, act.form(obj=obj, user=request.user))

    def post(self, request, slug, pk, key):
        res, act, obj, ok = self.prepare(request, slug, pk, key)
        if not ok:
            return redirect("lims:detail", slug=slug, pk=pk)
        form = act.form(request.POST, request.FILES, obj=obj, user=request.user)
        if form.is_valid():
            try:
                result = act.handler(obj, request.user, form.cleaned_data)
            except (PermissionDenied, ValidationError, PermissionError) as exc:
                # PermissionDenied covers wrong PIN / locked signature / wrong role: shown inline, not as a 403 page
                form.add_error(None, exc_text(exc))
            else:
                messages.success(request, act.success)
                target = result if (result is not None and hasattr(result, "_meta") and type(result) in MODEL_TO_RESOURCE) else obj
                return redirect(link(target).url)
        return self.render_form(request, res, act, obj, form)


class VerifyChainView(LabStaffRequiredMixin, View):
    allowed_roles = (ADMIN, QA)

    def post(self, request):
        bad = SystemAuditTrail.verify_chain()
        if bad is None:
            messages.success(request, "Audit trail hash chain is intact.")
        else:
            messages.error(request, f"TAMPERING DETECTED: chain breaks at audit entry #{bad}.")
        return redirect("lims:list", slug="audit")

    def get(self, request):
        return render(request, "LIMS/confirm.html", base_context(
            request, resource=RESOURCES["audit"], object=None, form=f.EmptyForm(),
            action=Action("Verify audit-trail hash chain", f.EmptyForm, lambda *a: None),
            cancel_url=reverse("lims:list", args=["audit"])))


# =========================================================
# Files (served through the app so access is checked and logged)
# =========================================================
class FileDownloadView(LabStaffRequiredMixin, View):
    def get(self, request, slug, pk, field):
        res = get_resource(slug)
        check_read(request, res)
        if not res.file_field or res.file_field != field:
            raise Http404
        obj = get_object_or_404(resource_queryset(request, res), pk=pk)
        fieldfile = getattr(obj, field)
        if not fieldfile:
            raise Http404("No file")
        try:
            handle = fieldfile.open("rb")
        except FileNotFoundError:
            raise Http404("File missing from storage")
        SystemAuditTrail.record(action="FILE DOWNLOAD", instance=obj, details={"field": field, "name": fieldfile.name})
        response = FileResponse(handle, as_attachment=not fieldfile.name.lower().endswith(".pdf"))
        response["X-Content-Type-Options"] = "nosniff"
        return response


# =========================================================
# Own e-signature PIN
# =========================================================
class OwnPinView(LabStaffRequiredMixin, View):
    def render_form(self, request, form):
        return render(request, "LIMS/form.html", base_context(
            request, form=form, title="Set / change my e-signature PIN", resource=None, object=None,
            cancel_url=reverse("lims:dashboard")))

    def get(self, request):
        return self.render_form(request, f.OwnPinForm(user=request.user))

    def post(self, request):
        profile = getattr(request.user, "lab_profile", None)
        if profile is None:
            raise PermissionDenied("No laboratory profile.")
        form = f.OwnPinForm(request.POST, user=request.user)
        if form.is_valid():
            try:
                profile.set_pin(form.cleaned_data["new_pin"])
            except ValidationError as exc:
                form.add_error(None, exc_text(exc))
            else:
                SystemAuditTrail.record(action="E-SIGNATURE PIN CHANGED BY OWNER", instance=profile)
                messages.success(request, "Your e-signature PIN has been updated.")
                return redirect("lims:dashboard")
        return self.render_form(request, form)


# =========================================================
# Public certificate verification (no login)
# =========================================================
@method_decorator(never_cache, name="dispatch")
class PublicVerifyCoAView(View):
    """Reveals only: number, type, issue date, approver, validity. No client / sample / result data."""

    def get(self, request, uuid):
        coa = get_object_or_404(CertificateOfAnalysis.objects.select_related("approved_by"), verification_uuid=uuid)
        try:
            intact = coa.verify_integrity()
        except Exception:
            intact = None
        return render(request, "LIMS/verify.html", {
            "coa": coa, "intact": intact,
            "approver": coa.approved_by.get_full_name() or coa.approved_by.get_username(),
        })
    
# =========================================================
# QR Labels
# =========================================================

class SampleLabelView(LabStaffRequiredMixin, View):
    """Generates a 50mm x 25mm thermal barcode/QR sticker for sample vials & exhibits."""

    def get(self, request, pk):
        sample = get_object_or_404(
            Sample.objects.select_related("batch", "batch__client"),
            pk=pk,
            is_voided=False,
        )

        # Encode the direct internal detail URL (or sample_id) into the QR code
        scan_target = request.build_absolute_uri(reverse("lims:detail", args=["samples", sample.pk]))

        factory = qrcode.image.svg.SvgPathImage
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=1,
        )
        qr.add_data(scan_target)
        qr.make(fit=True)
        img = qr.make_image(image_factory=factory)

        buf = io.BytesIO()
        img.save(buf)
        qr_svg_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        return render(request, "LIMS/label_sample.html", {
            "sample": sample,
            "qr_svg_b64": qr_svg_b64,
        })