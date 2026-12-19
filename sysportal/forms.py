from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm

User = get_user_model()


class LMSRegistrationForm(UserCreationForm):
    ROLE_CHOICES = [
        ('LMS_Student', 'Student'),
        ('LMS_Instructor', 'Instructor (Requires Admin Approval)'),
    ]

    email = forms.EmailField(required=True)
    first_name = forms.CharField(max_length=150, required=True)
    last_name = forms.CharField(max_length=150, required=True)
    role = forms.ChoiceField(choices=ROLE_CHOICES, initial='LMS_Student')

    class Meta:
        model = User
        fields = [
            'username',
            'first_name',
            'last_name',
            'email',
            'role',
            'password1',
            'password2',
        ]