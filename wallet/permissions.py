import secrets

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework.permissions import BasePermission


class IsWalletOwnerParent(BasePermission):
    """Only a father or mother can access the wallet of their child."""
    message = _('No tienes permiso para operar sobre esta billetera.')

    def has_object_permission(self, request, view, obj):
        student = obj.student
        # A removed child no longer has a wallet the parent can operate.
        return student.parent.user_id == request.user.id and student.user.deleted_at is None


class HasKushkiWebhookSecret(BasePermission):
    """Kushki webhook guard: the call must carry KUSHKI_WEBHOOK_SECRET in the
    X-Webhook-Secret header. With no secret configured the webhook is closed,
    so a missing variable never leaves it open to anyone."""
    message = _('Webhook no autorizado.')

    def has_permission(self, request, view):
        expected = settings.KUSHKI_WEBHOOK_SECRET
        if not expected:
            return False
        received = request.headers.get('X-Webhook-Secret', '')
        return secrets.compare_digest(received, expected)
