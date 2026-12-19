from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from . import views

app_name = 'sysportal'

urlpatterns = [
    # Core auth
    path('login/', views.login_view, name='sysportal_login'),
    path('logout/', views.logout_view, name='sysportal_logout'),
    path('register/', views.register_view, name='register'),
    path('profile/', views.profile_view, name='profile'),
    path('force-password-change/', views.force_password_change_view, name='force_password_change'),

    # Logged-in password change
    path(
        'password-change/',
        auth_views.PasswordChangeView.as_view(
            template_name='sysportal/change_password.html',
            success_url=reverse_lazy('sysportal:password_change_done'),
        ),
        name='password_change',
    ),
    path(
        'password-change/done/',
        auth_views.PasswordChangeDoneView.as_view(
            template_name='sysportal/password_change_done.html',
        ),
        name='password_change_done',
    ),

    # Email-based password reset
    path(
        'password-reset/',
        auth_views.PasswordResetView.as_view(
            template_name='sysportal/password_reset.html',
            email_template_name='sysportal/password_reset_email.html',
            subject_template_name='sysportal/password_reset_subject.txt',
            success_url=reverse_lazy('sysportal:password_reset_done'),
        ),
        name='password_reset',
    ),
    path(
        'password-reset/done/',
        auth_views.PasswordResetDoneView.as_view(
            template_name='sysportal/password_reset_done.html',
        ),
        name='password_reset_done',
    ),
    path(
        'reset/<uidb64>/<token>/',
        auth_views.PasswordResetConfirmView.as_view(
            template_name='sysportal/password_reset_confirm.html',
            success_url=reverse_lazy('sysportal:password_reset_complete'),
        ),
        name='password_reset_confirm',
    ),
    path(
        'reset/done/',
        auth_views.PasswordResetCompleteView.as_view(
            template_name='sysportal/password_reset_complete.html',
        ),
        name='password_reset_complete',
    ),
]