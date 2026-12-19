from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models.signals import m2m_changed, post_migrate
from django.dispatch import receiver
from .models import LabStaffProfile

User = get_user_model()

GROUP_TO_LIMS_ROLE = {
    "lims_admin": "admin",
    "lims_qa_manager": "qa_manager",
    "lims_section_head": "section_head",
    "lims_analyst": "analyst",
    "lims_intake": "intake_officer",
}


def _generate_unique_employee_id(user):
    base = f"EMP-{user.pk:04d}"
    if not LabStaffProfile.objects.filter(employee_id=base).exists():
        return base
    suffix = 1
    while LabStaffProfile.objects.filter(employee_id=f"{base}-{suffix}").exists():
        suffix += 1
    return f"{base}-{suffix}"


def sync_user_lab_profile(user):
    """Align a User's LabStaffProfile with their highest-priority LIMS group."""
    user_groups = set(user.groups.values_list("name", flat=True))

    for grp_name, role_code in GROUP_TO_LIMS_ROLE.items():
        if grp_name in user_groups:
            profile = getattr(user, "lab_profile", None)
            if profile is None:
                profile, _ = LabStaffProfile.objects.get_or_create(
                    user=user,
                    defaults={
                        "role": role_code,
                        "employee_id": _generate_unique_employee_id(user),
                        "is_active_staff": True,
                    },
                )
            elif profile.role != role_code or not profile.is_active_staff:
                profile.role = role_code
                profile.is_active_staff = True
                profile.save(update_fields=["role", "is_active_staff"])
            return profile

    # User has no LIMS groups left: deactivate profile (never delete due to PROTECT FKs)
    LabStaffProfile.objects.filter(user=user, is_active_staff=True).update(is_active_staff=False)
    return None


@receiver(m2m_changed, sender=User.groups.through)
def sync_lab_staff_profile_from_groups(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in ("post_add", "post_remove", "post_clear"):
        return

    if not reverse:
        sync_user_lab_profile(instance)
    else:
        if instance.name in GROUP_TO_LIMS_ROLE:
            users = User.objects.filter(pk__in=pk_set) if pk_set else User.objects.filter(lab_profile__isnull=False)
            for user in users:
                sync_user_lab_profile(user)


@receiver(post_migrate)
def ensure_lims_groups_exist(sender, **kwargs):
    """Automatically creates the 5 LIMS role groups in Django Admin after migrate."""
    if sender.label == "LIMS":
        for group_name in GROUP_TO_LIMS_ROLE:
            Group.objects.get_or_create(name=group_name)