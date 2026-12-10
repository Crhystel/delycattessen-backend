"""Operational continuity (SCRUM-30, RNF-05): the POS keeps charging from the balance
already in our database while Payphone and Kushki are unreachable, and a recharge fails
in a controlled way without touching anything else."""
from decimal import Decimal
from unittest import mock

import pytest
import requests

from users.services import build_qr_token
from wallet.models import Transaction
from wallet.tasks import process_recharge_task

IDENTIFY = '/api/pos/identify/qr/'
SALES = '/api/pos/sales/'
RECHARGE = '/api/wallet/recharge/'

pytestmark = pytest.mark.django_db


@pytest.fixture
def gateways_down():
    """Every outgoing HTTP call (Payphone and Kushki) is refused, as when they are unreachable."""
    with mock.patch('requests.post', side_effect=requests.ConnectionError('refused')) as post:
        yield post


def identify(cashier, customer):
    token, _issued_at, _ttl = build_qr_token(customer)
    return cashier.post(IDENTIFY, {'token': token}, format='json')


def sell(cashier, world, method, customer=None, quantity=2):
    payload = {'payment_method': method, 'items': [{'menu_item_id': world.item_a.id, 'quantity': quantity}]}
    if customer is not None:
        payload['user_id'] = customer.id
    return cashier.post(SALES, payload, format='json')


def balance_of(wallet):
    wallet.refresh_from_db()
    return wallet.balance


# --- POS with both gateways down --------------------------------------------

def test_student_pays_with_wallet_while_gateways_are_down(security_world, client_for, gateways_down):
    cashier = client_for(security_world.operator_a)
    family = security_world.family_a

    assert identify(cashier, family.student_user).status_code == 200
    response = sell(cashier, security_world, 'WALLET', family.student_user)

    assert response.status_code == 201
    assert balance_of(family.wallet) == Decimal('8.00')
    charge = Transaction.objects.get(wallet=family.wallet, type=Transaction.Type.CONSUMPTION)
    assert (charge.status, charge.amount, charge.balance_after) == (
        Transaction.Status.SUCCESS, Decimal('2.00'), Decimal('8.00'),
    )
    gateways_down.assert_not_called()


def test_teacher_pays_on_credit_while_gateways_are_down(security_world, client_for, gateways_down):
    cashier = client_for(security_world.operator_a)

    assert identify(cashier, security_world.teacher_a).status_code == 200
    assert sell(cashier, security_world, 'CREDIT', security_world.teacher_a).status_code == 201
    gateways_down.assert_not_called()


def test_quick_cash_sale_while_gateways_are_down(security_world, client_for, gateways_down):
    cashier = client_for(security_world.operator_a)

    assert sell(cashier, security_world, 'CASH').status_code == 201
    gateways_down.assert_not_called()


# --- a failed recharge leaves the POS working -------------------------------

def test_failed_payphone_recharge_is_controlled_and_the_pos_keeps_selling(
    security_world, client_for, gateways_down,
):
    family = security_world.family_a
    cashier = client_for(security_world.operator_a)
    assert sell(cashier, security_world, 'WALLET', family.student_user, quantity=1).status_code == 201

    recharge = client_for(family.parent).post(
        RECHARGE, {'wallet_id': family.wallet.id, 'amount': '3.00'}, format='json',
    )

    assert recharge.status_code == 400
    assert 'Payphone no está disponible' in recharge.json()['detail']
    failed = Transaction.objects.get(wallet=family.wallet, type=Transaction.Type.RECHARGE)
    assert failed.status == Transaction.Status.FAILED
    assert balance_of(family.wallet) == Decimal('9.00')

    assert sell(cashier, security_world, 'WALLET', family.student_user, quantity=1).status_code == 201
    assert balance_of(family.wallet) == Decimal('8.00')


def test_failed_kushki_recharge_is_controlled_and_the_pos_keeps_selling(
    security_world, client_for, gateways_down, mock_celery_delay,
):
    family = security_world.family_a
    cashier = client_for(security_world.operator_a)

    queued = client_for(family.parent).post(
        RECHARGE, {'wallet_id': family.wallet.id, 'amount': '20.00', 'kushki_token': 'tok-1'}, format='json',
    )
    assert queued.status_code == 202
    pending = Transaction.objects.get(wallet=family.wallet, type=Transaction.Type.RECHARGE)

    # The worker's last attempt: Kushki is unreachable, so the recharge ends as FAILED.
    with mock.patch.object(process_recharge_task, 'max_retries', 0):
        process_recharge_task(pending.id, 'tok-1')

    pending.refresh_from_db()
    assert pending.status == Transaction.Status.FAILED
    assert balance_of(family.wallet) == Decimal('10.00')

    assert sell(cashier, security_world, 'WALLET', family.student_user).status_code == 201
    assert balance_of(family.wallet) == Decimal('8.00')


# --- gateways that answer badly must not turn into a 500 --------------------

def gateway_reply(status_code, body=b'', payload=None):
    reply = mock.Mock(status_code=status_code, content=body)
    if payload is None:
        reply.json.side_effect = ValueError('not json')
    else:
        reply.json.return_value = payload
    return reply


@pytest.mark.parametrize('reply', [
    gateway_reply(502, b'<html>Bad Gateway</html>'),
    gateway_reply(200, b'{}', payload={}),
    gateway_reply(200, b'{"paymentId": 7}', payload={'paymentId': 7}),
], ids=['html-502', 'empty-200', 'missing-payment-url'])
def test_payphone_bad_answer_is_a_controlled_error(security_world, client_for, reply):
    family = security_world.family_a

    with mock.patch('requests.post', return_value=reply):
        response = client_for(family.parent).post(
            RECHARGE, {'wallet_id': family.wallet.id, 'amount': '3.00'}, format='json',
        )

    assert response.status_code == 400
    assert Transaction.objects.get(wallet=family.wallet).status == Transaction.Status.FAILED
    assert balance_of(family.wallet) == Decimal('10.00')
