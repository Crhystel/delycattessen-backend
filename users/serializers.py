import hashlib
import logging
import secrets

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from catalog.models import Allergen

from .models import CustomUser, Institution, ParentalControl, ParentProfile, StudentProfile, TermsAcceptance
from .mixins import (
    CODE_TTL_SECONDS, MAX_CODE_ATTEMPTS, UppercaseNamesMixin, reset_attempts_key, reset_code_key,
)
from .fields import AcceptTermsField, PasswordField
from .services import record_terms_acceptance, register_student

logger = logging.getLogger(__name__)

User = get_user_model()


class CreateStaffSerializer(UppercaseNamesMixin, serializers.ModelSerializer):
    uppercase_fields = ('first_name', 'second_name', 'last_name', 'second_last_name')
    role = serializers.ChoiceField(
        choices=[(User.Role.TEACHER, _('Docente')), (User.Role.OPERATIONS_STAFF, _('Personal Operativo'))]
    )
    institution_id = serializers.PrimaryKeyRelatedField(
        queryset=Institution.objects.filter(is_active=True), source='institution', write_only=True, required=False
    )
    institution_name = serializers.CharField(source='institution.name', read_only=True)

    class Meta:
        model = User
        fields = (
            'id', 'email', 'first_name', 'second_name', 'last_name', 'second_last_name',
            'role', 'institution_id', 'institution_name', 'is_active', 'must_change_password',
        )
        read_only_fields = ('must_change_password',)
        extra_kwargs = {
            'email': {'required': True},
            'first_name': {'required': True},
            'last_name': {'required': True},
            'second_name': {'required': False},
            'second_last_name': {'required': False},
            'is_active': {'required': False},
        }

    def validate_email(self, value):
        return value.lower()


class UpdateStaffSerializer(UppercaseNamesMixin, serializers.ModelSerializer):
    """Edit of a staff account by the admin. Role and institution never change.
    The email of an account that already activated can only change through the
    owner's verification flow, so here it is accepted only while the account is
    still pending activation (the admin is correcting a typo)."""
    uppercase_fields = ('first_name', 'second_name', 'last_name', 'second_last_name')
    role = serializers.CharField(read_only=True)
    institution_name = serializers.CharField(source='institution.name', read_only=True)

    class Meta:
        model = User
        fields = (
            'id', 'email', 'first_name', 'second_name', 'last_name', 'second_last_name',
            'role', 'institution_name', 'is_active', 'must_change_password',
        )
        read_only_fields = ('must_change_password',)

    def validate_email(self, value):
        value = value.lower()
        if value != self.instance.email and not self.instance.must_change_password:
            raise serializers.ValidationError(
                _('El correo de una cuenta activa solo puede cambiarse con verificación del propietario.')
            )
        return value

    def update(self, instance, validated_data):
        if 'email' in validated_data:
            # Staff accounts use the email as username (see CreateStaffSerializer).
            validated_data['username'] = validated_data['email']
        return super().update(instance, validated_data)

class PasswordResetRequestSerializer(serializers.Serializer):
    # No existence check on purpose: answering differently for unknown emails
    # would let anyone discover which emails are registered.
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(max_length=6, min_length=6)
    new_password = PasswordField(required=True)
    confirm_password = serializers.CharField(
        write_only=True, required=True, trim_whitespace=False, style={'input_type': 'password'}
    )

    def validate(self, attrs: dict) -> dict:
        email = attrs.get('email')
        code = attrs.get('code')
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError(_('Las contraseñas no coinciden.'))

        cached_code = cache.get(reset_code_key(email))
        attempts_key = reset_attempts_key(email)
        if cached_code is None or cache.get(attempts_key, 0) >= MAX_CODE_ATTEMPTS:
            raise serializers.ValidationError(_('El código es inválido o ha expirado.'))
        if not secrets.compare_digest(cached_code, code):
            cache.add(attempts_key, 0, timeout=CODE_TTL_SECONDS)
            cache.incr(attempts_key)
            raise serializers.ValidationError(_('El código es inválido o ha expirado.'))

        try:
            user = User.objects.get(email=email, is_active=True)
        except User.DoesNotExist:
            raise serializers.ValidationError(_('Usuario no encontrado.'))

        attrs['user'] = user
        return attrs

    @transaction.atomic
    def save(self, **kwargs):
        user = self.validated_data['user']
        email = self.validated_data['email']
        user.set_password(self.validated_data['new_password'])
        user.must_change_password = False
        user.save()
        cache.delete(reset_code_key(email))
        cache.delete(reset_attempts_key(email))
        return user


class InstitutionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Institution
        fields = ('id', 'name', 'is_active')


class MeSerializer(serializers.ModelSerializer):
    institution_name = serializers.CharField(source='institution.name', read_only=True)
    has_children = serializers.SerializerMethodField()
    has_payment_pin = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id', 'email', 'first_name', 'second_name', 'last_name', 'second_last_name',
            'role', 'institution', 'institution_name', 'has_children', 'has_payment_pin',
            'must_change_password',
        )
    def get_has_children(self, obj):
        return hasattr(obj, 'parent_profile') and obj.parent_profile.children.active().exists()

    def get_has_payment_pin(self, obj):
        return hasattr(obj, 'parent_profile') and bool(obj.parent_profile.payment_pin_hash)

class EmailTokenObtainSerializer(TokenObtainPairSerializer):
    default_error_messages = {
        'no_active_account': _('No existe una cuenta activa con las credenciales proporcionadas.')
    }

class ParentRegistrationSerializer(serializers.Serializer):

    email = serializers.EmailField()
    password = PasswordField()
    password_confirm = serializers.CharField(write_only=True, trim_whitespace=False)
    accept_terms = AcceptTermsField()

    def validate_email(self, value):
        value = value.lower()
        if CustomUser.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(_('Ya existe una cuenta con este correo.'))
        return value

    def validate(self, attrs):
        if attrs['password'] != attrs['password_confirm']:
            raise serializers.ValidationError({'password_confirm': 'Las contraseñas no coinciden.'})
        return attrs

    def create(self, validated_data):
        email = validated_data['email']
        username = self._generate_unique_username(email)
        user = CustomUser.objects.create_user(
            username=username,
            email=email,
            password=validated_data['password'],
            role=CustomUser.Role.PARENT,
        )
        ParentProfile.objects.create(user=user)
        record_terms_acceptance(
            user, TermsAcceptance.Document.PARENT_REGISTRATION, self.context.get('request'),
        )
        return user

    @staticmethod
    def _generate_unique_username(email: str) -> str:
        base = email.split('@')[0]
        username = base
        suffix = 1
        while CustomUser.objects.filter(username=username).exists():
            username = f'{base}{suffix}'
            suffix += 1
        return username
    
class StudentRegistrationSerializer(UppercaseNamesMixin,serializers.Serializer):
    uppercase_fields = ('first_name', 'second_name', 'first_last_name', 'second_last_name')
    first_name = serializers.CharField(max_length=150)
    second_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    first_last_name = serializers.CharField(max_length=150)
    second_last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    institution_id = serializers.PrimaryKeyRelatedField(
        queryset=Institution.objects.filter(is_active=True), source='institution',
    )
    username = serializers.CharField(max_length=150)
    password = PasswordField()
    profile_picture = serializers.ImageField()
    accept_terms = AcceptTermsField()

    def validate_username(self, value):
        if CustomUser.objects.filter(username=value).exists():
            raise serializers.ValidationError(_('Ese nombre de usuario ya está en uso.'))
        return value
    
    def validate(self, attrs):
        attrs = super().validate(attrs)  # applies UppercaseNamesMixin
        parent_profile = self.context['parent_profile']
        institution = attrs.get('institution')
        existing_institution_id = (
            parent_profile.children.active().values_list('institution_id', flat=True).first()
        )
        if existing_institution_id and institution and existing_institution_id != institution.id:
            raise serializers.ValidationError({
                'institution_id': _('No puedes registrar hijos en instituciones diferentes')
            })
        return attrs

    def create(self, validated_data):
        validated_data.pop('accept_terms')
        parent_profile = self.context['parent_profile']
        student_profile = register_student(parent_profile, validated_data)
        record_terms_acceptance(
            parent_profile.user, TermsAcceptance.Document.STUDENT_REGISTRATION,
            self.context.get('request'), student=student_profile,
        )
        return student_profile


class TermsConsentSerializer(serializers.Serializer):
    """Only the terms checkbox, for actions without other input (a new photo)."""
    accept_terms = AcceptTermsField()


class ProfileUpdateSerializer(UppercaseNamesMixin, serializers.ModelSerializer):
    """
    Own profile of a parent or teacher: the four name parts (uppercased like
    every registered name) and the email, which is also the login, so it must
    stay unique.
    """
    uppercase_fields = ('first_name', 'second_name', 'last_name', 'second_last_name')
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    # Only needed (and checked) when the email changes; it is never stored.
    current_password = serializers.CharField(
        write_only=True, required=False, trim_whitespace=False, style={'input_type': 'password'}
    )

    class Meta:
        model = User
        fields = (
            'first_name', 'second_name', 'last_name', 'second_last_name', 'email', 'current_password',
        )

    def validate_email(self, value):
        value = value.lower()
        taken = CustomUser.objects.filter(email__iexact=value).exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError(_('Ya existe una cuenta con este correo.'))
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        current_password = attrs.pop('current_password', None)
        new_email = attrs.get('email')
        if new_email is not None and new_email != (self.instance.email or '').lower():
            # The email is also the login: changing it needs the current credentials.
            if not current_password:
                raise serializers.ValidationError({
                    'current_password': _('Ingresa tu contraseña actual para cambiar el correo.'),
                })
            if not self.instance.check_password(current_password):
                raise serializers.ValidationError({
                    'current_password': _('La contraseña actual es incorrecta.'),
                })
        return attrs


class ChildProfileUpdateSerializer(UppercaseNamesMixin, serializers.ModelSerializer):
    """Data of a child the parent can edit: name parts and username (the
    photo has its own endpoint because it also updates the biometrics)."""
    uppercase_fields = ('first_name', 'second_name', 'last_name', 'second_last_name')
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)

    class Meta:
        model = User
        fields = ('first_name', 'second_name', 'last_name', 'second_last_name', 'username')

    def validate_username(self, value):
        if CustomUser.objects.filter(username=value).exclude(pk=self.instance.pk).exists():
            raise serializers.ValidationError(_('Ese nombre de usuario ya está en uso.'))
        return value


class ChildSerializer(serializers.ModelSerializer):
    first_name = serializers.CharField(source='user.first_name')
    second_name = serializers.CharField(source='user.second_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name')
    second_last_name = serializers.CharField(source='user.second_last_name', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    institution_name = serializers.CharField(source='institution.name', read_only=True)
    profile_picture = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    wallet_id = serializers.SerializerMethodField()
    low_balance_alert_amount = serializers.SerializerMethodField()

    class Meta:
        model = StudentProfile
        fields = (
            'id', 'first_name', 'second_name', 'last_name', 'second_last_name', 'username',
            'institution_name', 'profile_picture', 'balance', 'wallet_id', 'low_balance_alert_amount',
        )

    def get_profile_picture(self, obj):
        """URL of the authenticated photo endpoint (the file itself is encrypted and has no
        public URL). `v` changes with the stored file so clients drop their cached copy."""
        if not obj.profile_picture:
            return None
        path = reverse('child_photo_update', kwargs={'student_id': obj.pk})
        version = hashlib.sha1(obj.profile_picture.name.encode('utf-8')).hexdigest()[:10]
        request = self.context.get('request')
        base = request.build_absolute_uri(path) if request else path
        return f'{base}?v={version}'

    def get_balance(self, obj):
        wallet = getattr(obj, 'wallet', None)
        return str(wallet.balance) if wallet else None

    def get_wallet_id(self, obj):
        wallet = getattr(obj, 'wallet', None)
        return wallet.id if wallet else None

    def get_low_balance_alert_amount(self, obj):
        """The amount the parent chose to be warned at; None while the alert is off."""
        control = getattr(obj, 'parental_control', None)
        if control is None or not control.low_balance_alert_enabled:
            return None
        return str(control.low_balance_alert_amount)
    
class AllergenSerializer(serializers.ModelSerializer):
    class Meta:
        model = Allergen
        fields = ('id','name')
    

class SetPaymentPinSerializer(serializers.Serializer):
    pin = serializers.RegexField(regex=r'^\d{4}$', error_messages={'invalid': _('El PIN debe tener exactamente 4 dígitos.')})


class VerifyPaymentPinSerializer(serializers.Serializer):
    pin = serializers.CharField(max_length=4)

class ParentalControlSerializer(serializers.ModelSerializer):
    class Meta:
        model = ParentalControl
        fields = [
            'daily_limit_enabled', 'daily_limit_amount', 'allowed_days_enabled', 'allowed_days',
            'low_balance_alert_enabled', 'low_balance_alert_amount',
        ]

    def validate_low_balance_alert_amount(self, value):
        if value < 0:
            raise serializers.ValidationError(_('El monto del aviso de saldo bajo no puede ser negativo.'))
        return value


class ChildPasswordChangeSerializer(serializers.Serializer):
    """The parent sets their child's password. The parent confirms with their OWN
    password: they do not know the child's current one. A wrong confirmation is a
    400 (never a 401, which would make the app sign the parent out)."""
    parent_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = PasswordField()
    confirm_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_parent_password(self, value):
        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(_('Tu contraseña es incorrecta.'))
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({'confirm_password': _('Las contraseñas no coinciden.')})
        return attrs


class ChildRemovalSerializer(serializers.Serializer):
    """Removing a child is irreversible: the parent confirms with their OWN password
    (a wrong one is a 400, never a 401 that would sign the parent out)."""
    parent_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_parent_password(self, value):
        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(_('Tu contraseña es incorrecta.'))
        return value


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = PasswordField()
    confirm_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_current_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError(_('La contraseña actual es incorrecta.'))
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({'confirm_password': _('Las contraseñas no coinciden.')})
        if attrs['new_password'] == attrs['current_password']:
            raise serializers.ValidationError({'new_password': _('La nueva contraseña debe ser diferente a la actual.')})
        return attrs

    @transaction.atomic
    def save(self, **kwargs):
        user = self.context['request'].user
        user.set_password(self.validated_data['new_password'])
        user.must_change_password = False
        user.save(update_fields=['password', 'must_change_password'])
        return user