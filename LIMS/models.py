"""
LIMS models — Forensic (ISO 17025) + Pharma QC (cGMP / 21 CFR Part 11) 

REQUIRED SETUP
--------------
1. settings.py:  USE_TZ = True ; TIME_ZONE = "Asia/Karachi"
2. settings.py:  MIDDLEWARE += ["<app>.models.AuditContextMiddleware"]   (after AuthenticationMiddleware)
                 (move the middleware to middleware.py if you prefer)
3. DB-level immutability (PostgreSQL): create an empty migration and add
       forward, reverse = immutability_trigger_sql()
       migrations.RunSQL(forward, reverse)
4. Django >= 5.1 uses CheckConstraint(condition=...). On older Django change to check=...
5. Schedule `Instrument.refresh_expired()` daily (cron / Celery beat).
6. Call e-signature transitions OUTSIDE an outer atomic block (or disable ATOMIC_REQUESTS for those
   views): failed-PIN counters must persist even when the request fails.

NOTE: software alone is never "compliant" — CSV (IQ/OQ/PQ), SOPs and access control are still required.
"""
import contextvars
import hashlib
import json
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models, transaction
from django.db.models import F, Q
from django.db.models.signals import post_save, pre_save
from django.utils import timezone
from django.utils.timezone import localdate

User = settings.AUTH_USER_MODEL


# =========================================================
# 0. INFRASTRUCTURE: audit context, hashing, counters, base classes
# =========================================================
_audit_request = contextvars.ContextVar("audit_request", default=None)


class AuditContextMiddleware:
    """Makes the current request (user / IP) available to model-level audit hooks."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _audit_request.set(request)
        try:
            return self.get_response(request)
        finally:
            _audit_request.reset(token)


def current_actor():
    req = _audit_request.get()
    user = getattr(req, "user", None)
    return user if (user is not None and user.is_authenticated) else None


def current_ip():
    # REMOTE_ADDR only; X-Forwarded-For is spoofable unless your proxy setup is trusted.
    req = _audit_request.get()
    return (req.META.get("REMOTE_ADDR") or None) if req is not None else None


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, default=str, separators=(",", ":"))


def sha256_file(fieldfile):
    h = hashlib.sha256()
    fieldfile.open("rb")
    try:
        for chunk in fieldfile.chunks():
            h.update(chunk)
    finally:
        fieldfile.seek(0)
    return h.hexdigest()


def _norm(v):
    """Normalise values so DB-loaded and in-memory values compare equal; 'empty' -> None."""
    if v is None:
        return None
    if isinstance(v, Decimal):
        return v
    if hasattr(v, "storage") and hasattr(v, "name"):  # FieldFile
        return v.name or None
    if isinstance(v, (dict, list)):
        return canonical_json(v) if v else None
    if isinstance(v, str):
        return v or None
    return v


def _s(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        return format(v.normalize(), "f")
    return str(v)


def changed_fields(old, new, names):
    out = {}
    for name in names:
        attname = new._meta.get_field(name).attname
        a, b = _norm(getattr(old, attname)), _norm(getattr(new, attname))
        if a != b:
            out[name] = (a, b)
    return out


def record_hash(instance):
    """SHA-256 of the record's current content (used by e-signatures)."""
    data = {f.name: _s(_norm(getattr(instance, f.attname))) for f in instance._meta.concrete_fields}
    return sha256_text(canonical_json(data))


class SequenceCounter(models.Model):
    """One locked row per sequence key (e.g. 'SMP-2026'). Also holds the audit-chain head hash."""
    key = models.CharField(max_length=60, unique=True)
    last_value = models.PositiveBigIntegerField(default=0)
    last_hash = models.CharField(max_length=64, blank=True)

    def __str__(self):
        return f"{self.key}={self.last_value}"


def next_sequence(key):
    """Gap-free, race-safe sequence. The row lock is held until the OUTER transaction commits."""
    with transaction.atomic():
        counter, _ = SequenceCounter.objects.select_for_update().get_or_create(key=key)
        counter.last_value += 1
        counter.save(update_fields=["last_value"])
        return counter.last_value


class NoDeleteQuerySet(models.QuerySet):
    def delete(self):
        raise PermissionError("Bulk deletion is disabled. Use record.void(user, reason).")


class ImmutableQuerySet(NoDeleteQuerySet):
    def update(self, **kwargs):
        raise PermissionError("Append-only table: bulk update is disabled.")

    def bulk_update(self, *args, **kwargs):
        raise PermissionError("Append-only table: bulk update is disabled.")

    def bulk_create(self, *args, **kwargs):
        raise PermissionError("Append-only table: use save() so integrity hooks run.")


class ImmutableModel(models.Model):
    """Append-only ledger row: insert once, never edited or deleted (ORM level; add DB triggers too)."""
    objects = ImmutableQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError(f"{self.__class__.__name__} records are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError(f"{self.__class__.__name__} records cannot be deleted.")


class RegulatedModel(models.Model):
    """No physical deletion — records are voided with a reason and an actor."""
    is_voided = models.BooleanField(default=False)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    void_reason = models.TextField(blank=True)

    objects = NoDeleteQuerySet.as_manager()

    class Meta:
        abstract = True

    def delete(self, *args, **kwargs):
        raise PermissionError("Regulated records cannot be deleted. Use void(user, reason).")

    def void(self, user, reason):
        if not reason or not reason.strip():
            raise ValidationError("A reason is required to void a record.")
        self.is_voided = True
        self.voided_at = timezone.now()
        self.voided_by = user
        self.void_reason = reason.strip()
        self.save(update_fields=["is_voided", "voided_at", "voided_by", "void_reason"])


def require_role(user, *roles):
    profile = getattr(user, "lab_profile", None)
    if profile is None or not profile.is_active_staff or profile.role not in roles:
        raise PermissionDenied(f"This action requires one of the roles: {', '.join(roles)}.")
    return profile


# =========================================================
# 1. STAFF ROLES, PIN AUTHENTICATION & 21 CFR PART 11 E-SIGNATURES
# =========================================================
class LabStaffProfile(models.Model):

    ROLE_CHOICES = [
    ("intake_officer", "Evidence / Sample Intake Officer"),
    ("analyst", "Lab Analyst / Forensic Scientist (Tier 1)"),
    ("section_head", "Senior Chemist / Technical Reviewer (Tier 2)"),
    ("admin_reviewer", "Administration Department Reviewer (Tier 3)"),
    ("in_charge", "Concerned In-Charge / QA Director (Tier 4)"),
    ("admin", "System Administrator (IT)"),
    ]

    MAX_PIN_ATTEMPTS = 5
    LOCKOUT_MINUTES = 15

    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="lab_profile")
    role = models.CharField(max_length=30, choices=ROLE_CHOICES)
    employee_id = models.CharField(max_length=50, unique=True)
    department = models.CharField(
        max_length=100, blank=True,
        help_text="e.g., Forensic DNA, Serology, Pharma QC, HPLC/GC-MS, Microbiology",
    )
    signature_pin_hash = models.CharField(max_length=255, blank=True, help_text="Salted PBKDF2/Argon2 hash (Django hasher)")
    failed_pin_attempts = models.PositiveSmallIntegerField(default=0)
    pin_locked_until = models.DateTimeField(null=True, blank=True)
    is_active_staff = models.BooleanField(default=True)

    def set_pin(self, raw_pin):
        if not raw_pin or len(raw_pin) < 6:
            raise ValidationError("E-signature PIN must be at least 6 characters.")
        self.signature_pin_hash = make_password(raw_pin)
        self.failed_pin_attempts = 0
        self.pin_locked_until = None
        self.save()

    def verify_pin(self, raw_pin):
        """Re-authentication at signing (Part 11 §11.200). Persists attempt counters via .update()."""
        now = timezone.now()
        if self.pin_locked_until and self.pin_locked_until > now:
            raise PermissionDenied("E-signature is temporarily locked after repeated failures.")
        if not self.signature_pin_hash:
            raise PermissionDenied("No e-signature PIN has been set for this user.")
        if raw_pin and check_password(raw_pin, self.signature_pin_hash):
            if self.failed_pin_attempts or self.pin_locked_until:
                LabStaffProfile.objects.filter(pk=self.pk).update(failed_pin_attempts=0, pin_locked_until=None)
                self.failed_pin_attempts, self.pin_locked_until = 0, None
            return True
        attempts = self.failed_pin_attempts + 1
        locked_until = now + timedelta(minutes=self.LOCKOUT_MINUTES) if attempts >= self.MAX_PIN_ATTEMPTS else None
        LabStaffProfile.objects.filter(pk=self.pk).update(
            failed_pin_attempts=0 if locked_until else attempts, pin_locked_until=locked_until
        )
        SystemAuditTrail.record(
            action="E-SIGNATURE AUTHENTICATION FAILED", instance=self, actor=self.user,
            details={"attempt": attempts, "locked": bool(locked_until)},
        )
        raise PermissionDenied("Invalid e-signature PIN.")

    def __str__(self):
        return f"{self.user.get_full_name() or self.user.get_username()} ({self.get_role_display()})"


class ElectronicSignature(ImmutableModel):
    """Part 11 signature record: signer, date/time, MEANING, and hash of the exact record signed."""
    MEANING_CHOICES = [
        ("authorship", "Authorship / Data Entry Complete"),
        ("review", "Technical Review"),
        ("approval", "Approval / Release"),
        ("responsibility", "Responsibility (e.g., seal-breach acknowledgement)"),
        ("oos_closure", "OOS Investigation Closure"),
        ("revocation", "Revocation of Issued Document"),
    ]
    signer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="e_signatures")
    signer_printed_name = models.CharField(max_length=255)
    signer_employee_id = models.CharField(max_length=50)
    signer_role = models.CharField(max_length=30)
    meaning = models.CharField(max_length=20, choices=MEANING_CHOICES)
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.CharField(max_length=50)
    record = GenericForeignKey("content_type", "object_id")
    record_hash = models.CharField(max_length=64, help_text="SHA-256 of the record content at signing")
    comments = models.TextField(blank=True)
    signed_at = models.DateTimeField(default=timezone.now)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    signature_hash = models.CharField(max_length=64, editable=False)

    class Meta:
        indexes = [models.Index(fields=["content_type", "object_id"])]

    @classmethod
    def apply(cls, *, user, record, meaning, comments=""):
        """Create the signature record. Caller must already have run profile.verify_pin()."""
        profile = user.lab_profile
        return cls.objects.create(
            signer=user,
            signer_printed_name=user.get_full_name() or user.get_username(),
            signer_employee_id=profile.employee_id,
            signer_role=profile.role,
            meaning=meaning,
            content_type=ContentType.objects.get_for_model(record),
            object_id=str(record.pk),
            record_hash=record_hash(record),
            comments=comments,
            ip_address=current_ip(),
        )

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.signature_hash = sha256_text(
                f"{self.signer_id}:{self.meaning}:{self.content_type_id}:{self.object_id}:"
                f"{self.record_hash}:{self.signed_at.isoformat()}"
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.signer_printed_name} — {self.get_meaning_display()} @ {self.signed_at:%Y-%m-%d %H:%M}"


# =========================================================
# 2. CLIENT / BATCH / SAMPLE / CHAIN OF CUSTODY
# =========================================================
class Client(RegulatedModel):
    CLIENT_TYPE_CHOICES = [
        ("pharma_qc", "Pharma Manufacturing / Internal QC"),
        ("commercial", "Commercial Testing Client (ISO 17025)"),
        ("forensic_agency", "Law Enforcement / Judiciary / Forensic Case"),
    ]
    name = models.CharField(max_length=255, unique=True)
    client_type = models.CharField(max_length=20, choices=CLIENT_TYPE_CHOICES, default="commercial")
    registration_or_station_code = models.CharField(max_length=100, blank=True)
    contact_person = models.CharField(max_length=255, blank=True)
    designation_or_rank = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    address = models.TextField(blank=True)
    portal_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="client_accounts")

    def __str__(self):
        return f"{self.name} [{self.get_client_type_display()}]"


class SampleBatch(RegulatedModel):
    BATCH_CATEGORY_CHOICES = [
        ("pharma_raw", "Pharma — Raw Material / API / Excipient"),
        ("pharma_finished", "Pharma — Finished Dosage Form"),
        ("pharma_stability", "Pharma — ICH Stability Pull"),
        ("commercial_test", "Commercial Analytical Work Order"),
        ("forensic_case", "Forensic Case / FIR / Court Exhibit"),
    ]
    batch_number = models.CharField(max_length=100, unique=True)
    batch_category = models.CharField(max_length=30, choices=BATCH_CATEGORY_CHOICES, default="commercial_test")
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="batches")
    product_or_case_title = models.CharField(max_length=255)

    batch_size = models.CharField(max_length=100, blank=True)
    manufacturing_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    fir_or_court_ref = models.CharField(max_length=150, blank=True)
    police_station_district = models.CharField(max_length=150, blank=True)
    investigating_officer_belt = models.CharField(max_length=100, blank=True)

    received_at = models.DateTimeField(default=timezone.now, help_text="Actual time of physical receipt (may be back-dated)")
    logged_at = models.DateTimeField(auto_now_add=True, help_text="When the record was entered in the system")
    received_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="logged_batches")

    class Meta:
        verbose_name_plural = "Sample Batches / Cases"
        ordering = ["-received_at"]
        indexes = [models.Index(fields=["received_at"]), models.Index(fields=["batch_category"])]

    def clean(self):
        if self.manufacturing_date and self.expiry_date and self.expiry_date <= self.manufacturing_date:
            raise ValidationError("Expiry date must be after manufacturing date.")
        if self.received_at and self.received_at > timezone.now() + timedelta(minutes=5):
            raise ValidationError("Receipt time cannot be in the future.")

    def __str__(self):
        return f"{self.batch_number} — {self.product_or_case_title}"


class Sample(RegulatedModel):
    STATUS_CHOICES = [
        ("received", "Received & QR Labeled"),
        ("in_testing", "In Testing / Examination"),
        ("pending_review", "Pending Section Head / Technical Review"),
        ("pending_qa", "Pending QA / Administrative Sign-Off"),
        ("approved", "QA Approved (CoA / Report Issued)"),
        ("rejected", "Rejected / OOS Investigation"),
        ("returned_to_agency", "Returned to Submitting Agency / Police"),
        ("disposed", "Disposed / Destroyed"),
    ]
    STORAGE_CHOICES = [
        ("ambient", "Ambient Vault / Shelf (15–25°C)"),
        ("cold_2_8", "Refrigerated (2–8°C)"),
        ("freezer_20", "Freezer (-20°C)"),
        ("freezer_80", "Ultra-Low DNA/Bio Freezer (-80°C)"),
        ("desiccator", "Desiccator / Dry Cabinet"),
        ("evidence_vault", "High-Security Forensic Evidence Vault"),
    ]
    SEAL_EXEMPT_STATUSES = ("received", "rejected", "returned_to_agency", "disposed")

    sample_id = models.CharField(max_length=30, unique=True, editable=False)
    batch = models.ForeignKey(SampleBatch, on_delete=models.PROTECT, related_name="samples")
    parent_sample = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="child_samples",
        help_text="For sub-samples, aliquots, swab extracts and DNA extracts",
    )
    external_ref_code = models.CharField(max_length=100, blank=True)
    description = models.TextField()
    quantity_received = models.CharField(max_length=100)

    seal_number = models.CharField(max_length=100, blank=True)
    seal_intact = models.BooleanField(default=True)
    seal_breach_note = models.TextField(blank=True)
    seal_acknowledged_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    seal_acknowledged_at = models.DateTimeField(null=True, blank=True)

    storage_condition = models.CharField(max_length=20, choices=STORAGE_CHOICES, default="ambient")
    current_location = models.CharField(max_length=150, default="Sample Reception Bay")
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default="received")
    retention_until = models.DateField(null=True, blank=True, help_text="Disposal is blocked before this date")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status"]), models.Index(fields=["created_at"])]

    @property
    def qr_payload(self):
        return f"LIMS:{self.sample_id}" if self.sample_id else ""

    def acknowledge_seal_breach(self, user, pin, note):
        """Escalation required before a sample with a broken seal can progress."""
        profile = require_role(user, "section_head", "qa_manager")
        if not note or not note.strip():
            raise ValidationError("A documented note is required to acknowledge a seal breach.")
        profile.verify_pin(pin)
        with transaction.atomic():
            self.seal_breach_note = note.strip()
            self.seal_acknowledged_by = user
            self.seal_acknowledged_at = timezone.now()
            self.save(update_fields=["seal_breach_note", "seal_acknowledged_by", "seal_acknowledged_at"])
            ElectronicSignature.apply(user=user, record=self, meaning="responsibility", comments=note.strip())

    def save(self, *args, **kwargs):
        if (not self.seal_intact and self.status not in self.SEAL_EXEMPT_STATUSES
                and not self.seal_acknowledged_at):
            raise ValidationError("Seal is broken/tampered: a documented acknowledgement by a Section Head or QA is required.")
        if not self.sample_id:
            year = timezone.now().year
            with transaction.atomic():
                seq = next_sequence(f"SMP-{year}")
                self.sample_id = f"SMP-{year}-{seq:04d}"
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.sample_id} ({self.get_status_display()})"


class ChainOfCustodyLog(ImmutableModel):
    EVENT_CHOICES = [
        ("receipt", "Initial Receipt, Seal Check & QR Sticker Printed"),
        ("bench_transfer", "Transferred to Analytical / DNA Bench"),
        ("cold_storage", "Placed in Cold Storage / Freezer"),
        ("vault_transfer", "Secured in Evidence / Retain Vault"),
        ("aliquot", "Sub-sample / Swab Extraction Taken"),
        ("storage_return", "Returned to Storage"),
        ("agency_return", "Handed Over to Police / Client Courier"),
        ("disposal", "Disposed / Incinerated"),
    ]
    sample = models.ForeignKey(Sample, on_delete=models.PROTECT, related_name="custody_logs")
    event_type = models.CharField(max_length=20, choices=EVENT_CHOICES)
    from_location = models.CharField(max_length=150, blank=True)
    to_location = models.CharField(max_length=150)
    performed_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="custody_actions")
    witness_or_recipient = models.CharField(max_length=150, blank=True)
    seal_verified_intact = models.BooleanField(default=True)
    authorization_ref = models.CharField(
        max_length=150, blank=True,
        help_text="Court order / client written authorization — mandatory for disposal and agency return",
    )
    remarks = models.TextField(blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["timestamp"]
        indexes = [models.Index(fields=["sample", "timestamp"])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            return super().save(*args, **kwargs)  # raises (immutable)
        sample = self.sample
        if self.event_type in ("disposal", "agency_return") and not self.authorization_ref.strip():
            raise ValidationError("An authorization reference (court order / client letter) is required.")
        if self.event_type == "disposal" and sample.retention_until and sample.retention_until > localdate():
            raise ValidationError(f"Sample is under retention until {sample.retention_until}; disposal blocked.")
        if not self.seal_verified_intact and not self.remarks.strip():
            raise ValidationError("Remarks are mandatory when the seal is not verified intact.")
        if (self.event_type in ("bench_transfer", "aliquot") and not sample.seal_intact
                and not sample.seal_acknowledged_at):
            raise ValidationError("Seal breach has not been acknowledged; transfer to bench is blocked.")
        if not self.from_location:
            self.from_location = sample.current_location
        with transaction.atomic():
            super().save(*args, **kwargs)
            sample.current_location = self.to_location
            fields = ["current_location"]
            if self.event_type == "disposal":
                sample.status = "disposed"
                fields.append("status")
            elif self.event_type == "agency_return":
                sample.status = "returned_to_agency"
                fields.append("status")
            sample.save(update_fields=fields)

    def __str__(self):
        return f"{self.sample.sample_id} | {self.get_event_type_display()} -> {self.to_location}"

class SampleBankEntry(models.Model):
    ENTRY_TYPE_CHOICES = [
        ("retained", "Retained Sample (Intake)"),
        ("leftover", "Leftover Sample (Post-Testing)"),
    ]

    CUSTODY_STATUS_CHOICES = [
        ("awaiting_receipt", "Awaiting Receipt at Sample Bank"),
        ("in_storage", "Received & In Storage"),
        ("issued_retest", "Issued for Retest / Investigation"),
        ("returned_client", "Returned to Client / Agency"),
        ("discarded", "Formally Discarded"),
    ]

    bank_id = models.CharField(max_length=32, unique=True, editable=False)
    sample = models.ForeignKey(
        "Sample",
        on_delete=models.PROTECT,
        related_name="bank_entries",
    )
    entry_type = models.CharField(max_length=16, choices=ENTRY_TYPE_CHOICES)
    status = models.CharField(
        max_length=24,
        choices=CUSTODY_STATUS_CHOICES,
        default="awaiting_receipt",
    )

    # Physical storage hierarchy (Vault / Freezer -> Rack -> Box -> Slot)
    storage_location = models.CharField(
        max_length=120,
        blank=True,
        help_text="e.g., Vault-A / Freezer-02 / Rack-3 / Box-B12",
    )
    quantity_retained = models.CharField(
        max_length=64,
        blank=True,
        help_text="e.g., 50 mL, 2 vials, 10 g",
    )
    is_sealed = models.BooleanField(default=True)
    seal_number = models.CharField(max_length=64, blank=True)

    # Retention & disposition lifecycle (21 CFR Part 11 attribution)
    retention_until = models.DateField(null=True, blank=True)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="received_bank_samples",
    )
    received_at = models.DateTimeField(null=True, blank=True)
    discarded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="discarded_bank_samples",
    )
    discarded_at = models.DateTimeField(null=True, blank=True)
    disposal_remarks = models.TextField(blank=True)

    is_voided = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Sample Bank Entry"
        verbose_name_plural = "Sample Bank Entries"

    def save(self, *args, **kwargs):
        if self.status == "in_storage" and not self.received_at:
            self.received_at = timezone.now()

        if not self.bank_id:
            prefix = "RET" if self.entry_type == "retained" else "LFT"
            year = timezone.now().year
            with transaction.atomic():
                last = (
                    SampleBankEntry.objects.select_for_update()
                    .filter(bank_id__startswith=f"{prefix}-{year}-")
                    .order_by("-id")
                    .first()
                )
                seq = (int(last.bank_id.split("-")[-1]) + 1) if last else 1
                self.bank_id = f"{prefix}-{year}-{seq:04d}"
                super().save(*args, **kwargs)
                return

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.bank_id} ({self.sample.sample_id})"
    
# =========================================================
# 3. REAGENTS, INSTRUMENTS, ANALYST AUTHORIZATION
# =========================================================
class ReagentStock(RegulatedModel):
    HAZARD_CHOICES = [
        ("none", "Non-Hazardous"),
        ("flammable", "Flammable (GHS02)"),
        ("corrosive", "Corrosive (GHS05)"),
        ("toxic", "Acute Toxicity (GHS06)"),
        ("carcinogen", "Health Hazard / CMR (GHS08)"),
        ("oxidizer", "Oxidizer (GHS03)"),
        ("biohazard", "Biohazard / Forensic Kit"),
    ]
    name = models.CharField(max_length=255)
    catalog_code = models.CharField(max_length=100)
    batch_number = models.CharField(max_length=100)
    hazard_class = models.CharField(max_length=20, choices=HAZARD_CHOICES, default="none")
    quantity_available = models.DecimalField(max_digits=10, decimal_places=2)
    low_stock_threshold = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("5.00"))
    unit = models.CharField(max_length=20)
    storage_location = models.CharField(max_length=100, blank=True)
    expiry_date = models.DateField()
    msds_document = models.FileField(upload_to="msds_files/", null=True, blank=True)

    class Meta:
        ordering = ["expiry_date"]
        constraints = [
            models.UniqueConstraint(fields=["catalog_code", "batch_number"], name="uniq_reagent_catalog_batch"),
            models.CheckConstraint(condition=Q(quantity_available__gte=0), name="reagent_qty_non_negative"),
        ]
        indexes = [models.Index(fields=["expiry_date"])]

    @property
    def is_expired(self):
        return self.expiry_date < localdate()

    @property
    def is_low_stock(self):
        return self.quantity_available <= self.low_stock_threshold

    def __str__(self):
        tag = "EXPIRED" if self.is_expired else ("LOW STOCK" if self.is_low_stock else "OK")
        return f"{self.name} (Batch: {self.batch_number}) [{tag}]"


class Instrument(RegulatedModel):
    STATUS_CHOICES = [
        ("calibrated", "Calibrated & Ready"),
        ("expired", "LOCKED — Calibration Expired"),
        ("maintenance", "Out of Service / Maintenance"),
    ]
    asset_id = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=100)
    serial_number = models.CharField(max_length=100, unique=True)
    location = models.CharField(max_length=150)
    last_calibrated = models.DateField()
    next_due_date = models.DateField()
    calibration_certificate = models.FileField(upload_to="calibration_certs/", null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="calibrated")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(next_due_date__gte=F("last_calibrated")), name="instrument_due_after_cal"),
        ]
        indexes = [models.Index(fields=["status"]), models.Index(fields=["next_due_date"])]

    @property
    def effective_status(self):
        """Always correct, even if no save() happened since the date passed."""
        if self.status == "maintenance":
            return "maintenance"
        return "calibrated" if self.next_due_date >= localdate() else "expired"

    @property
    def is_usable(self):
        return self.is_voided is False and self.effective_status == "calibrated"

    def save(self, *args, **kwargs):
        if self.status == "expired" and self.next_due_date >= localdate():
            self.status = "calibrated"  # recalibrated
        elif self.status == "calibrated" and self.next_due_date < localdate():
            self.status = "expired"
        super().save(*args, **kwargs)

    @classmethod
    def refresh_expired(cls):
        """Run daily (cron/Celery) so stored status matches reality for reports and filters."""
        return cls.objects.filter(status="calibrated", next_due_date__lt=localdate()).update(status="expired")

    def __str__(self):
        return f"{self.asset_id} — {self.name} (Due: {self.next_due_date})"


class InstrumentUsageLog(ImmutableModel):
    """Equipment use log — written automatically when a result is created with an instrument."""
    instrument = models.ForeignKey(Instrument, on_delete=models.PROTECT, related_name="usage_logs")
    test_result = models.ForeignKey("TestResult", on_delete=models.PROTECT, related_name="instrument_usage")
    used_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    used_at = models.DateTimeField(default=timezone.now)
    calibration_due_at_use = models.DateField()


class MethodAuthorization(models.Model):
    """Per-analyst, per-method competency authorization (ISO 17025 §6.2)."""
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="method_authorizations")
    method_code = models.CharField(max_length=50, db_index=True)
    authorized_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    authorized_on = models.DateField(default=localdate)
    expires_on = models.DateField(null=True, blank=True)
    competency_assessment_ref = models.CharField(max_length=150, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        indexes = [models.Index(fields=["user", "method_code"])]

    def clean(self):
        if self.authorized_by_id == self.user_id:
            raise ValidationError("Staff cannot authorize themselves.")
        if self.authorized_by_id:
            require_role(self.authorized_by, "section_head", "qa_manager")

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    @classmethod
    def has_valid(cls, user, method_code):
        today = localdate()
        return cls.objects.filter(
            user=user, method_code=method_code, is_active=True, authorized_on__lte=today
        ).filter(Q(expires_on__isnull=True) | Q(expires_on__gte=today)).exists()

    def __str__(self):
        return f"{self.user} authorized for {self.method_code}"


# =========================================================
# 4. VERSIONED TEST METHODS
# =========================================================
class TestMethod(RegulatedModel):
    """One row per method VERSION. Specs become immutable once any result references the version."""
    TYPE_CHOICES = [
        ("numeric", "Numeric Range (Min / Max)"),
        ("qualitative", "Qualitative (Pass / Conforms / Negative)"),
        ("forensic_profile", "Forensic Profile / STR / Serology Finding"),
    ]
    LOCKED_FIELDS = (
        "method_code", "version", "standard_ref", "result_type", "min_limit", "max_limit",
        "unit", "specification_display", "reporting_decimals",
    )

    method_code = models.CharField(max_length=50, help_text="e.g., USP-ASSAY-01, SFDL-STR-24")
    version = models.PositiveIntegerField(default=1)
    name = models.CharField(max_length=255)
    standard_ref = models.CharField(max_length=100, blank=True)
    result_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="numeric")
    min_limit = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    max_limit = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    unit = models.CharField(max_length=30, blank=True)
    reporting_decimals = models.PositiveSmallIntegerField(
        default=1, help_text="Decimals the reading is rounded to (round-half-up) BEFORE comparing to limits (USP 7.20)"
    )
    specification_display = models.CharField(max_length=255)
    sop_document = models.FileField(upload_to="sop_pdfs/", null=True, blank=True)
    effective_from = models.DateField(default=localdate)
    effective_to = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["method_code", "-version"]
        constraints = [models.UniqueConstraint(fields=["method_code", "version"], name="uniq_method_code_version")]

    def is_effective(self, on=None):
        on = on or localdate()
        return (self.is_active and not self.is_voided and self.effective_from <= on
                and (self.effective_to is None or self.effective_to >= on))

    def rounded(self, value):
        return value.quantize(Decimal(1).scaleb(-self.reporting_decimals), rounding=ROUND_HALF_UP)

    def clean(self):
        if self.min_limit is not None and self.max_limit is not None and self.min_limit > self.max_limit:
            raise ValidationError("min_limit cannot exceed max_limit.")
        if self.result_type == "numeric" and self.min_limit is None and self.max_limit is None:
            raise ValidationError("Numeric methods need at least one limit.")

    def save(self, *args, **kwargs):
        self.clean()
        if not self._state.adding:
            orig = TestMethod._base_manager.get(pk=self.pk)
            if orig.test_results.exists() and changed_fields(orig, self, self.LOCKED_FIELDS):
                raise ValidationError("This method version is in use and locked. Create a new version with new_version().")
        super().save(*args, **kwargs)

    def new_version(self, **changes):
        """Clone as version N+1 with changes; retire this version. Historical results keep their version."""
        with transaction.atomic():
            latest = (TestMethod._base_manager.select_for_update()
                      .filter(method_code=self.method_code).order_by("-version").first())
            new = TestMethod._base_manager.get(pk=self.pk)
            new.pk = None
            new._state.adding = True
            new.version = latest.version + 1
            new.effective_from = localdate()
            new.effective_to = None
            new.is_active = True
            for k, v in changes.items():
                setattr(new, k, v)
            new.save()
            TestMethod._base_manager.filter(pk=self.pk).update(effective_to=localdate(), is_active=False)
            return new

    def __str__(self):
        return f"{self.method_code} v{self.version}: {self.name} ({self.specification_display})"


# =========================================================
# 5. TEST RESULTS — STATE MACHINE, E-SIGNATURES, RETESTS
# =========================================================
class TestResult(models.Model):
    FLAG_CHOICES = [
        ("pending", "Pending Reading"),
        ("pass", "PASS / CONFORMS (Green)"),
        ("oos", "OOS ALERT (Red)"),
        ("forensic_finding", "Forensic Finding Recorded"),
    ]
    PIPELINE_STAGE_CHOICES = [
        ("step1_draft", "Step 1: Analyst Entry"),
        ("step2_review", "Step 2: Awaiting Section Head / Technical Review"),
        ("step3_qa", "Step 3: Awaiting QA / Administrative Sign-Off"),
        ("step4_incharge", "Step 4: Awaiting Concerned In-Charge Approval"),
        ("approved", "Approved & Released"),
        ("rejected_retest", "Rejected — Re-test Required"),
    ]
    TERMINAL_STAGES = ("approved", "rejected_retest")
    ALLOWED_TRANSITIONS = {
        ("step1_draft", "step2_review"),
        ("step1_draft", "rejected_retest"),
        ("step2_review", "step3_qa"),
        ("step2_review", "rejected_retest"),
        ("step3_qa", "step4_incharge"),
        ("step3_qa", "rejected_retest"),
        ("step4_incharge", "approved"),
        ("step4_incharge", "rejected_retest"),
    }
    READING_FIELDS = (
        "method", "instrument", "numeric_reading", "qualitative_reading", "forensic_interpretation",
        "instrument_printout", "ocr_raw_payload", "measurement_uncertainty", "uncertainty_coverage_factor",
    )
    LOCKED_AFTER_DRAFT = READING_FIELDS + ("sample", "analyst", "run_number", "retest_of", "flag", "reported_value")

    sample = models.ForeignKey(Sample, on_delete=models.PROTECT, related_name="results")
    method = models.ForeignKey(TestMethod, on_delete=models.PROTECT, related_name="test_results")
    run_number = models.PositiveSmallIntegerField(default=1, help_text="1 = original; >1 = authorized re-test")
    retest_of = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="retests")
    retest_reason = models.TextField(blank=True)
    invalidation_reason = models.TextField(blank=True)

    instrument = models.ForeignKey(Instrument, on_delete=models.PROTECT, null=True, blank=True)
    reagents_used = models.ManyToManyField(ReagentStock, through="ReagentUsage", blank=True, related_name="test_runs")

    numeric_reading = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    reported_value = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True, editable=False)
    qualitative_reading = models.CharField(max_length=255, blank=True)
    forensic_interpretation = models.TextField(blank=True)
    measurement_uncertainty = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    uncertainty_coverage_factor = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)

    instrument_printout = models.FileField(
        upload_to="instrument_printouts/",
        validators=[FileExtensionValidator(allowed_extensions=["pdf", "jpg", "jpeg", "png", "csv", "fsa"])],
        null=True, blank=True,
    )
    printout_sha256 = models.CharField(max_length=64, blank=True, editable=False)
    ocr_raw_payload = models.JSONField(default=dict, blank=True)
    ocr_payload_sha256 = models.CharField(max_length=64, blank=True, editable=False)

    flag = models.CharField(max_length=20, choices=FLAG_CHOICES, default="pending")
    stage = models.CharField(max_length=25, choices=PIPELINE_STAGE_CHOICES, default="step1_draft")

    analyst = models.ForeignKey(User, on_delete=models.PROTECT, related_name="analyst_tests")
    submitted_at = models.DateTimeField(null=True, blank=True)
    section_head = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="reviewed_tests")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    section_head_notes = models.TextField(blank=True)
    qa_manager = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="qa_signed_tests")
    qa_signed_at = models.DateTimeField(null=True, blank=True)
    qa_notes = models.TextField(blank=True)

    _transition = False
    _revising = False
    _revision_ctx = None

    class Meta:
        constraints = [models.UniqueConstraint(fields=["sample", "method", "run_number"], name="uniq_sample_method_run")]
        indexes = [models.Index(fields=["stage"]), models.Index(fields=["flag"]), models.Index(fields=["sample", "stage"])]

    # ---------- evaluation ----------
    def evaluate_flag(self):
        m = self.method
        self.reported_value = None
        if m.result_type == "numeric" and self.numeric_reading is not None:
            self.reported_value = m.rounded(self.numeric_reading)
            v = self.reported_value
            min_ok = m.min_limit is None or v >= m.min_limit
            max_ok = m.max_limit is None or v <= m.max_limit
            self.flag = "pass" if (min_ok and max_ok) else "oos"
        elif m.result_type == "qualitative" and self.qualitative_reading:
            cleaned = self.qualitative_reading.strip().lower()
            self.flag = "pass" if cleaned in ("pass", "conforms", "negative", "complies") else "oos"
        elif m.result_type == "forensic_profile" and (self.qualitative_reading or self.forensic_interpretation):
            self.flag = "forensic_finding"
        else:
            self.flag = "pending"

    # ---------- validation ----------
    def clean(self):
        """Identity-based separation of duties only (stable over time, safe to run on any save)."""
        if self.section_head_id and self.section_head_id == self.analyst_id:
            raise ValidationError("ISO 17025 Role Separation: Analyst cannot act as Technical Reviewer of own test.")
        if self.qa_manager_id and self.qa_manager_id in (self.analyst_id, self.section_head_id):
            raise ValidationError("ISO 17025 Role Separation: QA Manager must be independent of Analyst and Technical Reviewer.")

    def validate_entry(self):
        """Checks that only apply while the analyst is entering/changing data (draft stage)."""
        errors = []
        sample = self.sample
        if not sample.seal_intact and not sample.seal_acknowledged_at:
            errors.append("Sample seal breach has not been acknowledged; testing is blocked.")
        if not self.method.is_effective():
            errors.append(f"Method {self.method} is not active/effective.")
        if self.instrument_id and not self.instrument.is_usable:
            errors.append(
                f"Instrument '{self.instrument.asset_id}' is LOCKED ({self.instrument.effective_status}; "
                f"calibration due {self.instrument.next_due_date})."
            )
        if self._state.adding:
            require_role(self.analyst, "analyst")
            if not MethodAuthorization.has_valid(self.analyst, self.method.method_code):
                errors.append(f"Analyst is not currently authorized for method {self.method.method_code}.")
            prior = TestResult.objects.filter(sample=sample, method__method_code=self.method.method_code)
            if self.run_number == 1 and prior.exists():
                errors.append("A result for this method already exists; use create_retest() for repeat analysis.")
            if self.run_number > 1:
                r = self.retest_of
                if not r or r.sample_id != sample.pk or r.stage != "rejected_retest" or self.run_number != r.run_number + 1:
                    errors.append("A re-test must follow an invalidated run of the same sample/method.")
        if errors:
            raise ValidationError(errors)

    # ---------- persistence ----------
    def save(self, *args, **kwargs):
        adding = self._state.adding
        orig = None if adding else TestResult._base_manager.get(pk=self.pk)
        revision_rows = {}
        touched = set(self.READING_FIELDS)

        if adding:
            if self.stage != "step1_draft":
                raise ValidationError("New results must start in step1_draft.")
        else:
            if orig.stage in self.TERMINAL_STAGES:
                raise PermissionError("Finalised results are read-only.")
            if self.stage != orig.stage and (
                    not self._transition or (orig.stage, self.stage) not in self.ALLOWED_TRANSITIONS):
                raise ValidationError(f"Illegal stage change {orig.stage} -> {self.stage}.")
            if orig.stage != "step1_draft" and not self._transition:
                raise PermissionError("Result is locked after submission; use the review workflow.")

        self.clean()

        if adding or (orig.stage == "step1_draft" and self.stage == "step1_draft"):
            if not adding:
                changed = changed_fields(orig, self, self.READING_FIELDS)
                touched = set(changed)
                revision_rows = {k: v for k, v in changed.items() if v[0] is not None}
                if revision_rows and not self._revising:
                    raise ValidationError("Existing readings can only be changed through revise() with a reason.")
            if adding or touched:
                self.validate_entry()
                self.evaluate_flag()
            if self.instrument_printout and ("instrument_printout" in touched or adding):
                self.printout_sha256 = sha256_file(self.instrument_printout)
            if "ocr_raw_payload" in touched or adding:
                self.ocr_payload_sha256 = sha256_text(canonical_json(self.ocr_raw_payload)) if self.ocr_raw_payload else ""
        else:
            if changed_fields(orig, self, self.LOCKED_AFTER_DRAFT):
                raise PermissionError("Data fields cannot change after submission.")

        with transaction.atomic():
            super().save(*args, **kwargs)
            if adding:
                if self.instrument_id:
                    InstrumentUsageLog.objects.create(
                        instrument=self.instrument, test_result=self, used_by=self.analyst,
                        calibration_due_at_use=self.instrument.next_due_date,
                    )
                if self.sample.status == "received":
                    self.sample.status = "in_testing"
                    self.sample.save(update_fields=["status"])
            if revision_rows:
                user, reason, justification = self._revision_ctx
                for name, (old, new) in revision_rows.items():
                    ResultRevisionHistory.objects.create(
                        test_result=self, field_name=name, changed_by=user,
                        old_value=_s(old) or "", new_value=_s(_norm(getattr(self, self._meta.get_field(name).attname))) or "",
                        reason_code=reason, justification=justification,
                    )

    def revise(self, *, user, reason_code, justification, **new_values):
        """Only sanctioned way to change an already-entered reading (draft stage only)."""
        if user.pk != self.analyst_id:
            raise PermissionDenied("Only the originating analyst can revise a draft result.")
        if not justification or not justification.strip():
            raise ValidationError("Justification is required (21 CFR 11 'reason for change').")
        if reason_code not in dict(ResultRevisionHistory.REASON_CHOICES):
            raise ValidationError("Invalid reason code.")
        bad = [k for k in new_values if k not in self.READING_FIELDS]
        if bad:
            raise ValidationError(f"Fields not revisable: {bad}")
        for k, v in new_values.items():
            setattr(self, k, v)
        self._revising, self._revision_ctx = True, (user, reason_code, justification.strip())
        try:
            self.save()
        finally:
            self._revising, self._revision_ctx = False, None

    # ---------- integrity ----------
    def verify_integrity(self):
        ok = True
        if self.instrument_printout and self.printout_sha256:
            ok &= sha256_file(self.instrument_printout) == self.printout_sha256
        if self.ocr_raw_payload and self.ocr_payload_sha256:
            ok &= sha256_text(canonical_json(self.ocr_raw_payload)) == self.ocr_payload_sha256
        return ok

    # ---------- workflow (state machine with role checks + e-signatures) ----------
    def _commit_transition(self, *, user, from_stage, to_stage, meaning, comments="", **fields):
        with transaction.atomic():
            locked = TestResult.objects.select_for_update().get(pk=self.pk)
            if locked.stage != from_stage:
                raise ValidationError("Result changed state while you were working; reload and retry.")
            for k, v in fields.items():
                setattr(self, k, v)
            self.stage = to_stage
            ElectronicSignature.apply(user=user, record=self, meaning=meaning, comments=comments)
            self._transition = True
            try:
                self.save()
            finally:
                self._transition = False

    def submit_for_review(self, user, pin, comments=""):
        if self.stage != "step1_draft":
            raise ValidationError("Only draft results can be submitted.")
        if user.pk != self.analyst_id:
            raise PermissionDenied("Only the originating analyst can submit this result.")
        if self.flag == "pending":
            raise ValidationError("Enter a reading before submitting.")
        require_role(user, "analyst").verify_pin(pin)
        self._commit_transition(user=user, from_stage="step1_draft", to_stage="step2_review",
                                meaning="authorship", comments=comments, submitted_at=timezone.now())

    def technical_review(self, user, pin, *, approve, notes=""):
        if self.stage != "step2_review":
            raise ValidationError("Result is not awaiting technical review.")
        if user.pk == self.analyst_id:
            raise PermissionDenied("Analyst cannot review own result.")
        if not approve and not notes.strip():
            raise ValidationError("Notes are mandatory when rejecting.")
        require_role(user, "section_head").verify_pin(pin)
        self._commit_transition(
            user=user, from_stage="step2_review", to_stage="step3_qa" if approve else "rejected_retest",
            meaning="review", comments=notes, section_head=user, reviewed_at=timezone.now(), section_head_notes=notes,
        )

    def qa_review(self, user, pin, *, approve, notes=""):
        if self.stage != "step3_qa":
            raise ValidationError("Result is not awaiting QA sign-off.")
        if user.pk in (self.analyst_id, self.section_head_id):
            raise PermissionDenied("QA Manager must be independent of analyst and technical reviewer.")
        if not approve and not notes.strip():
            raise ValidationError("Notes are mandatory when rejecting.")
        if approve and self.flag == "oos":
            oos = getattr(self, "oos_case", None)
            if oos is None or oos.phase != "closed":
                raise ValidationError("An OOS result cannot be approved until its investigation is closed by QA.")
        require_role(user, "qa_manager").verify_pin(pin)
        self._commit_transition(
            user=user, from_stage="step3_qa", to_stage="approved" if approve else "rejected_retest",
            meaning="approval", comments=notes, qa_manager=user, qa_signed_at=timezone.now(), qa_notes=notes,
        )

    def invalidate_for_retest(self, user, pin, reason):
        """After an OOS Phase-I assignable lab error is confirmed and re-test authorized."""
        if self.stage in self.TERMINAL_STAGES:
            raise ValidationError("Result is already final.")
        oos = getattr(self, "oos_case", None)
        if oos is None or not (oos.lab_error_found and oos.retest_authorized):
            raise ValidationError("Re-test requires an OOS investigation with confirmed lab error and authorization.")
        if not reason or not reason.strip():
            raise ValidationError("Reason is required.")
        require_role(user, "section_head", "qa_manager").verify_pin(pin)
        self._commit_transition(user=user, from_stage=self.stage, to_stage="rejected_retest",
                                meaning="review", comments=reason, invalidation_reason=reason.strip())

    def create_retest(self, *, analyst, reason):
        if self.stage != "rejected_retest":
            raise ValidationError("Only invalidated/rejected results can be re-tested.")
        if self.retests.exists():
            raise ValidationError("A re-test already exists for this run.")
        if not reason or not reason.strip():
            raise ValidationError("Re-test reason is required.")
        method = (TestMethod.objects.filter(method_code=self.method.method_code, is_active=True)
                  .order_by("-version").first()) or self.method
        new = TestResult(sample=self.sample, method=method, run_number=self.run_number + 1,
                         retest_of=self, retest_reason=reason.strip(), analyst=analyst)
        new.save()
        return new

    def __str__(self):
        return f"{self.sample.sample_id} | {self.method.method_code} v{self.method.version} run {self.run_number} -> {self.get_flag_display()}"


class ReagentUsage(ImmutableModel):
    """Consumption record: validates expiry/stock and deducts inventory atomically."""
    test_result = models.ForeignKey(TestResult, on_delete=models.PROTECT, related_name="reagent_usages")
    reagent = models.ForeignKey(ReagentStock, on_delete=models.PROTECT, related_name="usages")
    quantity_used = models.DecimalField(max_digits=10, decimal_places=2)
    recorded_at = models.DateTimeField(default=timezone.now)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            return super().save(*args, **kwargs)  # raises (immutable)
        if self.quantity_used <= 0:
            raise ValidationError("Quantity used must be positive.")
        if self.test_result.stage != "step1_draft":
            raise ValidationError("Reagents can only be recorded while the result is in draft.")
        with transaction.atomic():
            reagent = ReagentStock.objects.select_for_update().get(pk=self.reagent_id)
            if reagent.is_voided or reagent.is_expired or reagent.quantity_available <= 0:
                raise ValidationError(f"cGMP block: {reagent.name} (Batch {reagent.batch_number}) is expired or depleted.")
            if reagent.quantity_available < self.quantity_used:
                raise ValidationError(f"Insufficient stock of {reagent.name}: {reagent.quantity_available} {reagent.unit} left.")
            reagent.quantity_available -= self.quantity_used
            reagent.save(update_fields=["quantity_available"])
            super().save(*args, **kwargs)


class ResultRevisionHistory(ImmutableModel):
    """21 CFR Part 11 'reason for change' — written automatically by TestResult.revise()."""
    REASON_CHOICES = [
        ("typo_correction", "Transcription / Typo Correction"),
        ("ocr_adjustment", "OCR Extraction Adjustment"),
        ("dilution_recalc", "Dilution Factor / Calculation Update"),
        ("approved_retest", "Authorized OOS Phase-I Re-test"),
    ]
    test_result = models.ForeignKey(TestResult, on_delete=models.PROTECT, related_name="revisions")
    field_name = models.CharField(max_length=60)
    changed_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    old_value = models.TextField(blank=True)
    new_value = models.TextField(blank=True)
    reason_code = models.CharField(max_length=30, choices=REASON_CHOICES)
    justification = models.TextField()
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-changed_at"]


# =========================================================
# 6. OOS INVESTIGATION / CAPA
# =========================================================
class OOSInvestigation(models.Model):
    PHASE_CHOICES = [
        ("phase_1_lab", "Phase I: Laboratory Error Assessment"),
        ("phase_2_full", "Phase II: Full Root-Cause & Batch/Evidence Review"),
        ("capa_open", "CAPA Assigned & In Progress"),
        ("closed", "Closed — QA Verified"),
    ]
    oos_number = models.CharField(max_length=40, unique=True, editable=False)
    test_result = models.OneToOneField(TestResult, on_delete=models.PROTECT, related_name="oos_case")
    phase = models.CharField(max_length=20, choices=PHASE_CHOICES, default="phase_1_lab")
    lab_error_found = models.BooleanField(default=False)
    root_cause_summary = models.TextField(blank=True)
    capa_action_plan = models.TextField(blank=True)
    retest_authorized = models.BooleanField(default=False)
    investigated_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="oos_investigations")
    closed_by_qa = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="closed_oos_cases")
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    _closing = False

    class Meta:
        indexes = [models.Index(fields=["phase"])]

    def clean(self):
        if self.retest_authorized and not self.lab_error_found:
            raise ValidationError("A re-test may only be authorized after an assignable laboratory error is confirmed.")

    def save(self, *args, **kwargs):
        self.clean()
        if not self._state.adding:
            orig = OOSInvestigation._base_manager.get(pk=self.pk)
            if orig.phase == "closed":
                raise PermissionError("Closed OOS investigations are read-only.")
            if self.phase == "closed" and not self._closing:
                raise ValidationError("Use close() to close an investigation.")
        if not self.oos_number:
            year = timezone.now().year
            with transaction.atomic():
                self.oos_number = f"OOS-{year}-{next_sequence(f'OOS-{year}'):04d}"
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def close(self, user, pin, comments=""):
        if user.pk == self.test_result.analyst_id:
            raise PermissionDenied("QA closure must be independent of the analyst.")
        if not self.root_cause_summary.strip() or not self.capa_action_plan.strip():
            raise ValidationError("Root cause and CAPA plan are required before closure.")
        require_role(user, "qa_manager").verify_pin(pin)
        with transaction.atomic():
            self.phase, self.closed_by_qa, self.closed_at = "closed", user, timezone.now()
            self._closing = True
            try:
                self.save()
            finally:
                self._closing = False
            ElectronicSignature.apply(user=user, record=self, meaning="oos_closure", comments=comments)

    def __str__(self):
        return f"{self.oos_number} — {self.test_result.sample.sample_id} ({self.get_phase_display()})"


# =========================================================
# 7. CERTIFICATE OF ANALYSIS / FORENSIC REPORT
# =========================================================
class CertificateOfAnalysis(models.Model):
    DOCUMENT_TYPE_CHOICES = [
        ("coa", "Certificate of Analysis (Pharma / Commercial)"),
        ("forensic_report", "Forensic Examination / DNA Report (Court Admissible)"),
    ]
    coa_number = models.CharField(max_length=40, unique=True, editable=False)
    document_type = models.CharField(max_length=20, choices=DOCUMENT_TYPE_CHOICES, default="coa")
    sample = models.ForeignKey(Sample, on_delete=models.PROTECT, related_name="certificates")
    supersedes = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="superseded_by")
    verification_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    approved_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="signed_coas")
    issued_at = models.DateTimeField(auto_now_add=True)
    content_hash = models.CharField(max_length=64, editable=False, help_text="SHA-256 over all approved result values")
    signature_hash = models.CharField(max_length=64, editable=False)
    pdf_document = models.FileField(upload_to="coa_pdfs/", null=True, blank=True)
    pdf_sha256 = models.CharField(max_length=64, blank=True, editable=False)
    is_revoked = models.BooleanField(default=False)
    revoked_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.TextField(blank=True)

    _via_issue = False

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sample"], condition=Q(is_revoked=False), name="uniq_active_coa_per_sample"),
        ]
        indexes = [models.Index(fields=["issued_at"])]

    @staticmethod
    def latest_results(sample):
        latest = {}
        for r in sample.results.select_related("method"):
            code = r.method.method_code
            if code not in latest or r.run_number > latest[code].run_number:
                latest[code] = r
        return [latest[c] for c in sorted(latest)]

    @staticmethod
    def build_content_hash(results):
        payload = [
            {
                "result_id": r.pk, "method": r.method.method_code, "version": r.method.version, "run": r.run_number,
                "reported": _s(r.reported_value), "numeric": _s(r.numeric_reading), "qualitative": r.qualitative_reading,
                "forensic": r.forensic_interpretation, "flag": r.flag, "unit": r.method.unit,
                "spec": r.method.specification_display, "U": _s(r.measurement_uncertainty),
                "k": _s(r.uncertainty_coverage_factor), "printout": r.printout_sha256, "ocr": r.ocr_payload_sha256,
            }
            for r in results
        ]
        return sha256_text(canonical_json(payload))

    @classmethod
    def issue(cls, *, sample, user, pin, document_type="coa"):
        """Only path to create a certificate: gated on approved results, independent QA, e-signature."""
        profile = require_role(user, "qa_manager")
        profile.verify_pin(pin)
        with transaction.atomic():
            sample = Sample.objects.select_for_update().get(pk=sample.pk)
            results = cls.latest_results(sample)
            if not results:
                raise ValidationError("No test results exist for this sample.")
            pending = [r for r in results if r.stage != "approved"]
            if pending:
                raise ValidationError("All results must be QA-approved first. Pending: "
                                      + ", ".join(r.method.method_code for r in pending))
            if any(user.pk in (r.analyst_id, r.section_head_id) for r in results):
                raise PermissionDenied("Approver must be independent of the analysts and technical reviewers.")
            if sample.certificates.filter(is_revoked=False).exists():
                raise ValidationError("An active certificate exists. Revoke it before issuing a replacement.")
            coa = cls(
                sample=sample, document_type=document_type, approved_by=user,
                content_hash=cls.build_content_hash(results),
                supersedes=sample.certificates.filter(is_revoked=True).order_by("-issued_at").first(),
            )
            coa._via_issue = True
            coa.save()
            ElectronicSignature.apply(user=user, record=coa, meaning="approval")
            sample.status = "approved"
            sample.save(update_fields=["status"])
        return coa

    def attach_pdf(self, file):
        if self.pdf_sha256:
            raise PermissionError("A PDF is already attached to this certificate.")
        self.pdf_document = file
        self.save()

    def revoke(self, user, pin, reason):
        if self.is_revoked:
            raise ValidationError("Already revoked.")
        if not reason or not reason.strip():
            raise ValidationError("Revocation reason is required.")
        require_role(user, "qa_manager").verify_pin(pin)
        with transaction.atomic():
            self.is_revoked, self.revoked_by, self.revoked_at = True, user, timezone.now()
            self.revocation_reason = reason.strip()
            self.save()
            ElectronicSignature.apply(user=user, record=self, meaning="revocation", comments=reason.strip())
            self.sample.status = "pending_qa"
            self.sample.save(update_fields=["status"])

    def verify_integrity(self):
        ok = self.build_content_hash(self.latest_results(self.sample)) == self.content_hash
        if self.pdf_document and self.pdf_sha256:
            ok &= sha256_file(self.pdf_document) == self.pdf_sha256
        return ok

    def save(self, *args, **kwargs):
        if self._state.adding:
            if not self._via_issue:
                raise PermissionError("Use CertificateOfAnalysis.issue() to create certificates.")
            year = timezone.now().year
            prefix = "FRN" if self.document_type == "forensic_report" else "COA"
            with transaction.atomic():
                self.coa_number = f"{prefix}-{year}-{next_sequence(f'{prefix}-{year}'):04d}"
                self.signature_hash = sha256_text(
                    f"{self.coa_number}:{self.sample.sample_id}:{self.approved_by_id}:"
                    f"{self.verification_uuid}:{self.content_hash}"
                )
                super().save(*args, **kwargs)
            return
        orig = CertificateOfAnalysis._base_manager.get(pk=self.pk)
        if self.pdf_document and not self.pdf_sha256 and not orig.pdf_sha256:
            self.pdf_sha256 = sha256_file(self.pdf_document)
        allowed = set()
        if not orig.pdf_sha256:
            allowed |= {"pdf_document", "pdf_sha256"}
        if not orig.is_revoked:
            allowed |= {"is_revoked", "revoked_by", "revoked_at", "revocation_reason"}
        bad = set(changed_fields(orig, self, [f.name for f in self._meta.concrete_fields])) - allowed
        if bad:
            raise PermissionError(f"Issued certificates are immutable (attempted change: {sorted(bad)}).")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Certificates cannot be deleted; revoke instead.")

    def get_verification_path(self):
        return f"/verify/coa/{self.verification_uuid}/"

    def __str__(self):
        return f"{self.coa_number} — {self.sample.sample_id}" + (" [REVOKED]" if self.is_revoked else "")


# =========================================================
# 8. TAMPER-EVIDENT SYSTEM AUDIT TRAIL (hash-chained)
# =========================================================
class SystemAuditTrail(ImmutableModel):
    AUDIT_CHAIN_KEY = "AUDIT-CHAIN"

    actor = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    actor_username = models.CharField(max_length=150, default="SYSTEM")
    action = models.CharField(max_length=100)
    model_name = models.CharField(max_length=100, blank=True)
    record_identifier = models.CharField(max_length=100, blank=True)
    changes = models.JSONField(default=dict, help_text="{field: [old, new]}")
    details = models.JSONField(default=dict)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    timestamp = models.DateTimeField(default=timezone.now)
    prev_hash = models.CharField(max_length=64, blank=True, editable=False)
    entry_hash = models.CharField(max_length=64, editable=False)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["model_name", "record_identifier"]), models.Index(fields=["timestamp"])]

    @classmethod
    def record(cls, *, action, instance=None, changes=None, details=None, actor=None):
        actor = actor or current_actor()
        return cls.objects.create(
            actor=actor,
            actor_username=actor.get_username() if actor else "SYSTEM",
            action=action,
            model_name=instance._meta.label if instance is not None else "",
            record_identifier=str(instance.pk) if instance is not None and instance.pk else "",
            changes=changes or {},
            details=details or {},
            ip_address=current_ip(),
        )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            return super().save(*args, **kwargs)  # raises (immutable)
        with transaction.atomic():
            head, _ = SequenceCounter.objects.select_for_update().get_or_create(key=self.AUDIT_CHAIN_KEY)
            self.prev_hash = head.last_hash
            self.entry_hash = self._compute_hash()
            super().save(*args, **kwargs)
            head.last_hash = self.entry_hash
            head.save(update_fields=["last_hash"])

    def _compute_hash(self):
        return sha256_text(self.prev_hash + canonical_json({
            "actor": self.actor_id, "user": self.actor_username, "action": self.action, "model": self.model_name,
            "rec": self.record_identifier, "changes": self.changes, "details": self.details,
            "ip": self.ip_address, "ts": self.timestamp.isoformat(),
        }))

    @classmethod
    def verify_chain(cls):
        """Returns None if the chain is intact, else the id of the first tampered/missing entry."""
        prev = ""
        for e in cls.objects.order_by("id").iterator():
            if e.prev_hash != prev or e._compute_hash() != e.entry_hash:
                return e.pk
            prev = e.entry_hash
        return None

    def __str__(self):
        return f"[{self.timestamp:%Y-%m-%d %H:%M:%S}] {self.actor_username}: {self.action} ({self.model_name}#{self.record_identifier})"


# ---------------------------------------------------------
# Automatic audit wiring (old/new values for every regulated model)
# ---------------------------------------------------------
AUDIT_EXCLUDE = {"signature_pin_hash", "failed_pin_attempts", "pin_locked_until"}


def _audit_diff(old, new):
    diff = {}
    for f in new._meta.concrete_fields:
        if f.name in AUDIT_EXCLUDE:
            continue
        a = _norm(getattr(old, f.attname)) if old is not None else None
        b = _norm(getattr(new, f.attname))
        if a != b:
            diff[f.name] = [_s(a), _s(b)]
    return diff


def _audit_pre_save(sender, instance, **kwargs):
    instance._audit_old = None if instance._state.adding else sender._base_manager.filter(pk=instance.pk).first()


def _audit_post_save(sender, instance, created, **kwargs):
    diff = _audit_diff(None if created else getattr(instance, "_audit_old", None), instance)
    if diff:
        SystemAuditTrail.record(action="CREATE" if created else "UPDATE", instance=instance, changes=diff)


AUDITED_MODELS = [
    LabStaffProfile, Client, SampleBatch, Sample, ReagentStock, Instrument, MethodAuthorization,
    TestMethod, TestResult, OOSInvestigation, CertificateOfAnalysis,
]
for _m in AUDITED_MODELS:
    pre_save.connect(_audit_pre_save, sender=_m, dispatch_uid=f"audit_pre_{_m._meta.label}")
    post_save.connect(_audit_post_save, sender=_m, dispatch_uid=f"audit_post_{_m._meta.label}")


def _auto_open_oos(sender, instance, **kwargs):
    """Automatically opens an OOS case when a result breaches specification."""
    if instance.flag == "oos":
        OOSInvestigation.objects.get_or_create(test_result=instance, defaults={"investigated_by": instance.analyst})


post_save.connect(_auto_open_oos, sender=TestResult, dispatch_uid="auto_open_oos")


# =========================================================
# 9. DATABASE-LEVEL IMMUTABILITY (PostgreSQL) — use in a RunSQL migration
# =========================================================
def immutability_trigger_sql():
    """
    Returns (forward_sql_list, reverse_sql_list). Blocks UPDATE/DELETE/TRUNCATE on append-only ledgers,
    and blocks any change to finalised TestResult rows, even from raw SQL or the Django shell.
    Also revoke UPDATE/DELETE from the application DB role as defence in depth.
    """
    ledgers = [m._meta.db_table for m in (
        ChainOfCustodyLog, ElectronicSignature, ResultRevisionHistory,
        ReagentUsage, InstrumentUsageLog, SystemAuditTrail,
    )]
    result_table = TestResult._meta.db_table
    forward = [
        """CREATE OR REPLACE FUNCTION lims_block_mutation() RETURNS trigger AS $$
           BEGIN RAISE EXCEPTION 'Table % is append-only (ALCOA+ / 21 CFR Part 11)', TG_TABLE_NAME; END;
           $$ LANGUAGE plpgsql;""",
        """CREATE OR REPLACE FUNCTION lims_block_final_results() RETURNS trigger AS $$
           BEGIN
             IF OLD.stage IN ('approved', 'rejected_retest') THEN
               RAISE EXCEPTION 'Finalised test results are read-only';
             END IF;
             IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
             RETURN NEW;
           END; $$ LANGUAGE plpgsql;""",
        f'CREATE TRIGGER lims_final_results_guard BEFORE UPDATE OR DELETE ON "{result_table}" '
        f"FOR EACH ROW EXECUTE FUNCTION lims_block_final_results();",
    ]
    reverse = [
        f'DROP TRIGGER IF EXISTS lims_final_results_guard ON "{result_table}";',
        "DROP FUNCTION IF EXISTS lims_block_final_results();",
    ]
    for t in ledgers:
        forward.append(f'CREATE TRIGGER "{t}_no_mutation" BEFORE UPDATE OR DELETE ON "{t}" '
                       f"FOR EACH ROW EXECUTE FUNCTION lims_block_mutation();")
        forward.append(f'CREATE TRIGGER "{t}_no_truncate" BEFORE TRUNCATE ON "{t}" '
                       f"FOR EACH STATEMENT EXECUTE FUNCTION lims_block_mutation();")
        reverse.append(f'DROP TRIGGER IF EXISTS "{t}_no_mutation" ON "{t}";')
        reverse.append(f'DROP TRIGGER IF EXISTS "{t}_no_truncate" ON "{t}";')
    reverse.append("DROP FUNCTION IF EXISTS lims_block_mutation();")
    return forward, reverse