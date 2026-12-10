"""Regression tests for fixed defects that had no test of their own. Each one names the
commit that fixed the defect, so the history explains why the case exists."""
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from catalog.models import Ingredient
from core.timezone import LOCAL_TIMEZONE, local_today
from users.models import ParentalControl
from users.backends import EmailBackend
from wallet.models import Transaction

pytestmark = pytest.mark.django_db

SALES = '/api/pos/sales/'
INGREDIENTS = '/api/catalog/ingredients/'


def sell(cashier, world, user, quantity):
    return cashier.post(SALES, {
        'payment_method': 'WALLET', 'user_id': user.id,
        'items': [{'menu_item_id': world.item_a.id, 'quantity': quantity}],
    }, format='json')


# --- 020df4f: the daily limit counts the LOCAL day, not the UTC date -----------------------

def test_a_purchase_made_at_8pm_local_still_counts_toward_the_daily_limit(security_world, client_for):
    """20:00 in Guayaquil is already the next day in UTC; the limit must still see it."""
    world = security_world
    family = world.family_a
    ParentalControl.objects.create(
        student=family.student, daily_limit_enabled=True, daily_limit_amount=Decimal('3.00'),
    )
    earlier = Transaction.objects.create(
        wallet=family.wallet, amount=Decimal('2.00'), status=Transaction.Status.SUCCESS,
        type=Transaction.Type.CONSUMPTION, balance_after=Decimal('8.00'),
    )
    evening = datetime.combine(local_today(), time(20, 0), tzinfo=LOCAL_TIMEZONE)
    Transaction.objects.filter(pk=earlier.pk).update(created_at=evening)

    response = sell(client_for(world.operator_a), world, family.student_user, quantity=2)

    assert response.status_code == 400
    assert 'límite diario' in str(response.json())


def test_a_purchase_from_yesterday_does_not_count_today(security_world, client_for):
    world = security_world
    family = world.family_a
    ParentalControl.objects.create(
        student=family.student, daily_limit_enabled=True, daily_limit_amount=Decimal('3.00'),
    )
    old = Transaction.objects.create(
        wallet=family.wallet, amount=Decimal('2.00'), status=Transaction.Status.SUCCESS,
        type=Transaction.Type.CONSUMPTION, balance_after=Decimal('8.00'),
    )
    late_yesterday = datetime.combine(
        local_today() - timedelta(days=1), time(23, 30), tzinfo=LOCAL_TIMEZONE,
    )
    Transaction.objects.filter(pk=old.pk).update(created_at=late_yesterday)

    assert sell(client_for(world.operator_a), world, family.student_user, quantity=2).status_code == 201


# --- c588b63: ingredient endpoints belong to the administrator ----------------------------

@pytest.mark.parametrize('method', ['get', 'post'])
def test_ingredients_are_closed_to_everyone_but_the_admin(security_world, client_for, method):
    world = security_world
    payload = {'name': 'Harina'} if method == 'post' else None

    def call(user):
        client = client_for(user)
        return client.post(INGREDIENTS + 'create/', payload, format='json') if method == 'post' \
            else client.get(INGREDIENTS)

    for user in (world.family_a.parent, world.operator_a, world.teacher_a, world.family_a.student_user):
        assert call(user).status_code == 403, user.role
    assert call(world.admin_a).status_code in (200, 201)


def test_ingredients_require_a_login(security_world):
    assert APIClient().get(INGREDIENTS).status_code == 401


def test_ingredient_detail_is_admin_only(security_world, client_for):
    world = security_world
    ingredient = Ingredient.objects.create(name='Leche', allergens_reviewed=True)
    url = f'{INGREDIENTS}{ingredient.id}/'

    assert client_for(world.operator_a).get(url).status_code == 403
    assert client_for(world.family_a.parent).patch(url, {'allergens_reviewed': False}, format='json').status_code == 403
    assert client_for(world.admin_a).get(url).status_code == 200


# --- the API is closed by default -------------------------------------------------------------

def test_the_default_permission_is_authenticated():
    """DEFAULT_PERMISSION_CLASSES is IsAuthenticated: a new view is never public by accident."""
    from django.conf import settings

    assert settings.REST_FRAMEWORK['DEFAULT_PERMISSION_CLASSES'] == ('rest_framework.permissions.IsAuthenticated',)


def test_a_view_without_permission_classes_is_not_public():
    from rest_framework.response import Response
    from rest_framework.test import APIRequestFactory
    from rest_framework.views import APIView

    class Unprotected(APIView):
        def get(self, request):
            return Response({'secret': 1})

    response = Unprotected.as_view()(APIRequestFactory().get('/x/'))

    assert response.status_code == 401


# --- authentication backend: inputs that carry no credentials --------------------------------

def test_the_email_backend_ignores_a_call_without_username_and_password():
    backend = EmailBackend()

    assert backend.authenticate(None, email='someone@example.com', password='x') is None
    assert backend.authenticate(None, username='someone@example.com', password=None) is None
    assert backend.authenticate(None, username=None, password='x') is None
