"""Black-box boundary values and state transitions of the POS (RNF-01/RF-06, Annex A of 7.3).

Every case drives the public API (or the documented validator) with an input and checks only the
observable output: status code, balance, stock and order state."""
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError

from catalog.models import DailyMenu, MonthlyMenu
from core.timezone import local_today
from pos.models import PreOrder
from users.models import ParentalControl
from users.validators import PasswordPolicyValidator

pytestmark = pytest.mark.django_db

SALES = '/api/pos/sales/'


def sell(cashier, world, quantity):
    return cashier.post(SALES, {
        'payment_method': 'WALLET', 'user_id': world.family_a.student_user.id,
        'items': [{'menu_item_id': world.item_a.id, 'quantity': quantity}],
    }, format='json')


# --- daily limit (parental control): limit - 0.01, limit, limit + 1 -----------------------------

@pytest.mark.parametrize('limit, quantity, expected', [
    ('3.99', 4, 400),   # 4.00 exceeds the limit by 0.01
    ('4.00', 4, 201),   # the purchase equals the limit
    ('4.00', 5, 400),   # 5.00 exceeds the limit
    ('1.00', 1, 201),   # lowest meaningful limit
], ids=['limit-0.01', 'limit-exact', 'limit+1', 'minimum'])
def test_daily_limit_boundary(security_world, client_for, limit, quantity, expected):
    world = security_world
    ParentalControl.objects.create(
        student=world.family_a.student, daily_limit_enabled=True, daily_limit_amount=Decimal(limit),
    )

    response = sell(client_for(world.operator_a), world, quantity)

    assert response.status_code == expected
    world.family_a.wallet.refresh_from_db()
    assert world.family_a.wallet.balance == Decimal('10.00') - (Decimal(quantity) if expected == 201 else 0)


# --- stock: stock - 1, stock, stock + 1 and a quantity of zero ---------------------------------------

@pytest.mark.parametrize('quantity, expected, stock_left', [
    (4, 201, 1), (5, 201, 0), (6, 400, 5), (0, 400, 5),
], ids=['stock-1', 'stock-exact', 'stock+1', 'zero'])
def test_stock_boundary(security_world, client_for, quantity, expected, stock_left):
    world = security_world

    response = sell(client_for(world.operator_a), world, quantity)

    assert response.status_code == expected
    world.item_a.refresh_from_db()
    assert world.item_a.stock == stock_left


# --- wallet balance: balance, balance + 0.01 ------------------------------------------------------------

@pytest.mark.parametrize('price, expected, balance_left', [
    ('10.00', 201, '0.00'),   # the price equals the balance
    ('10.01', 400, '10.00'),  # one cent above the balance: nothing is charged
], ids=['balance-exact', 'balance+0.01'])
def test_balance_boundary(security_world, client_for, price, expected, balance_left):
    world = security_world
    world.item_a.price = Decimal(price)
    world.item_a.save(update_fields=['price'])

    response = sell(client_for(world.operator_a), world, 1)

    assert response.status_code == expected
    world.family_a.wallet.refresh_from_db()
    assert world.family_a.wallet.balance == Decimal(balance_left)


# --- password policy: length 7 / 8 and each missing class ----------------------------------------------------

@pytest.mark.parametrize('password, valid', [
    ('Abcde1!', False),    # 7 characters
    ('Abcdef1!', True),    # 8 characters
    ('abcdef1!', False),   # no uppercase
    ('ABCDEF1!', False),   # no lowercase
    ('Abcdefg!', False),   # no digit
    ('Abcdefg1', False),   # no special character
], ids=['len-7', 'len-8', 'no-upper', 'no-lower', 'no-digit', 'no-special'])
def test_password_policy_boundary(password, valid):
    validator = PasswordPolicyValidator()

    if valid:
        validator.validate(password)
    else:
        with pytest.raises(ValidationError):
            validator.validate(password)


# --- pre-order delivery: only PENDING and only on its own day --------------------------------------------------

def make_pre_order(world, day, status=PreOrder.Status.PENDING):
    monthly, _created = MonthlyMenu.objects.get_or_create(
        institution=world.inst_a, year=day.year, month=day.month,
        defaults={'status': MonthlyMenu.Status.PUBLISHED},
    )
    daily, _created = DailyMenu.objects.get_or_create(monthly_menu=monthly, date=day)
    return PreOrder.objects.create(
        student=world.family_a.student, daily_menu=daily, total_amount=Decimal('2.00'), status=status,
    )


def deliver(cashier, pre_order):
    return cashier.patch(f'/api/pos/preorders/{pre_order.id}/deliver/')


def test_pending_pre_order_of_today_is_delivered(security_world, client_for):
    pre_order = make_pre_order(security_world, local_today())

    response = deliver(client_for(security_world.operator_a), pre_order)

    assert response.status_code == 200
    pre_order.refresh_from_db()
    assert pre_order.status == PreOrder.Status.DELIVERED


@pytest.mark.parametrize('state', [PreOrder.Status.DELIVERED, PreOrder.Status.CANCELED])
def test_a_closed_pre_order_cannot_be_delivered_again(security_world, client_for, state):
    pre_order = make_pre_order(security_world, local_today(), status=state)

    response = deliver(client_for(security_world.operator_a), pre_order)

    assert response.status_code == 400
    pre_order.refresh_from_db()
    assert pre_order.status == state


def test_a_pre_order_of_another_day_is_not_delivered(security_world, client_for):
    from datetime import timedelta

    pre_order = make_pre_order(security_world, local_today() + timedelta(days=1))

    response = deliver(client_for(security_world.operator_a), pre_order)

    assert response.status_code == 400
    pre_order.refresh_from_db()
    assert pre_order.status == PreOrder.Status.PENDING
