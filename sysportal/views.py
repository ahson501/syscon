from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.contrib.auth.models import Group
from django.shortcuts import redirect, render

from .forms import LMSRegistrationForm

# Ordered by priority: first matching group wins
ROLE_REDIRECTS = [

    # ---- Network Security / FortiGate Reports ----
    ('netsec_viewer', 'fortireports:index'),

    # ---- QMS (Quality Management & Final Batch Release) ----
    ('qms_qp', 'qms:dashboard'),
    ('qms_qa_officer', 'qms:dashboard'),

    # ---- LIMS (Lab QC / Forensic Staff) ----
    ('lims_admin', 'lims:dashboard'),
    ('lims_qa_manager', 'lims:dashboard'),
    ('lims_in_charge', 'lims:dashboard'),
    ('lims_section_head', 'lims:dashboard'),
    ('lims_analyst', 'lims:dashboard'),
    ('lims_intake', 'lims:dashboard'),

    # ---- ERP (Procurement & Production Planning) ----
    ('erp_planner', 'erp:dashboard'),
    ('erp_procurement', 'erp:dashboard'),

    # ---- WMS (Warehouse, Quarantine & Dispatch) ----
    ('wms_manager', 'wms:dashboard'),
    ('wms_receiver', 'wms:dashboard'),

    # ---- MES (Manufacturing & Packaging) ----
    ('mes_supervisor', 'mes:dashboard'),
    ('mes_operator', 'mes:dashboard'),

    # ---- LMS (Learning Management System) ----
    ('LMS_HOD', 'hod_dashboard'),
    ('LMS_Accountant', 'accountant_dashboard'),
    ('LMS_admissions_officer', 'admissions_dashboard'),
    ('LMS_Instructor', 'instructor_dashboard'),
    ('LMS_VisitingFaculty', 'visiting_faculty_dashboard'),
    ('LMS_Student', 'student_dashboard'),
]



def _redirect_for_user(user):
    user_groups = set(user.groups.values_list('name', flat=True))
    for group_name, url_name in ROLE_REDIRECTS:
        if group_name in user_groups:
            return redirect(url_name)
    if user.is_superuser:
        return redirect('admin:index')
    return redirect('sysportal:profile')


def login_view(request):
    """Centralized login with single-query role-based redirect."""
    if request.user.is_authenticated:
        return _redirect_for_user(request.user)

    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)

            if getattr(user, 'profile', None) and user.profile.must_change_password:
                messages.info(request, 'You are logging in for the first time. Please update your password.')
                return redirect('sysportal:force_password_change')

            messages.success(request, f'Welcome, {user.username}!')
            return _redirect_for_user(user)
        messages.error(request, 'Invalid credentials. Please try again.')
    else:
        form = AuthenticationForm()

    return render(request, 'sysportal/login.html', {'form': form})


def logout_view(request):
    """Log user out and return straight to centralized login."""
    logout(request)
    messages.success(request, 'You have been logged out successfully.')
    return redirect('sysportal:sysportal_login')


def register_view(request):
    """Self-registration restricted strictly to LMS Students and Instructors."""
    if request.user.is_authenticated:
        return _redirect_for_user(request.user)

    if request.method == 'POST':
        form = LMSRegistrationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            role = form.cleaned_data['role']

            # Students active immediately; Instructors require admin approval
            if role == 'LMS_Instructor':
                user.is_active = False
            user.save()

            group, _ = Group.objects.get_or_create(name=role)
            user.groups.add(group)

            if role == 'LMS_Instructor':
                messages.info(
                    request,
                    'Registration submitted! Your instructor account is pending admin approval.',
                )
            else:
                messages.success(request, 'Account created successfully. You can now sign in.')
            return redirect('sysportal:sysportal_login')
    else:
        form = LMSRegistrationForm()

    return render(request, 'sysportal/register.html', {'form': form})


@login_required
def force_password_change_view(request):
    """Mandatory password change for first-time logins."""
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            if hasattr(user, 'profile'):
                user.profile.must_change_password = False
                user.profile.save(update_fields=['must_change_password'])
            messages.success(request, 'Your password has been updated.')
            return _redirect_for_user(user)
    else:
        form = PasswordChangeForm(request.user)

    return render(request, 'sysportal/force_password_change.html', {'form': form})


@login_required
def profile_view(request):
    """Fallback landing page for users without a mapped app group."""
    return render(request, 'sysportal/profile.html')