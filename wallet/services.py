import urllib.parse
from abc import ABC, abstractmethod
from datetime import timedelta
from decimal import Decimal

import requests
from django.conf import settings
from django.db import transaction as db_transaction
from django.db.models import F
from django.utils import timezone
from kombu.exceptions import OperationalError
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from .models import Transaction, Wallet


def credit_wallet(wallet: Wallet, amount: Decimal) -> Decimal:
    """Adds `amount` in the database (not in Python) so a concurrent debit or
    recharge on the same wallet cannot be overwritten. Returns the new balance."""
    Wallet.objects.filter(pk=wallet.pk).update(balance=F('balance') + amount)
    wallet.refresh_from_db(fields=['balance'])
    return wallet.balance


def debit_wallet(wallet: Wallet, amount: Decimal, *, sale=None, pre_order=None) -> Wallet:
    """Charges `amount` to the wallet (row-locked so concurrent purchases cannot
    overspend it) and records the CONSUMPTION transaction linked to the sale or
    pre-order. Raises ValidationError when the balance is not enough."""
    locked = Wallet.objects.select_for_update().get(pk=wallet.pk)
    if locked.balance < amount:
        raise ValidationError(
            _('Saldo insuficiente. Tiene $%(balance)s y el total es $%(total)s') % {
                'balance': locked.balance, 'total': amount,
            }
        )
    locked.balance -= amount
    locked.save(update_fields=['balance', 'updated_at'])
    Transaction.objects.create(
        wallet=locked,
        amount=amount,
        status=Transaction.Status.SUCCESS,
        type=Transaction.Type.CONSUMPTION,
        balance_after=locked.balance,
        sale=sale,
        pre_order=pre_order,
    )
    return locked


class GatewayError(Exception):
    """Raised when an external payment gateway rejects or fails a charge request."""


class GatewayUnavailableError(GatewayError):
    """The request never reached the gateway, so retrying the charge is safe."""


class PaymentGateway(ABC):
    """Template Method: fixes the recharge flow (validate -> pending record ->
    charge -> confirm -> credit balance). Subclasses only implement the
    gateway-specific request step (Open/Closed)."""

    gateway_code: str = None

    def process_recharge(
        self, wallet: Wallet, amount: Decimal, token: str = None,
        document_type: str = None, document_number: str = None,
        phone_number: str = None, transaction: Transaction = None,
    ) -> Transaction:
        """`transaction` is the pending record created when the recharge was
        queued (see RechargeService); without it one is created here."""
        self._validate_amount(amount)
        queued = transaction is not None
        transaction = transaction or self._create_pending_transaction(wallet, amount)
        try:
            external_id = self._send_charge_request(
                wallet, amount, token=token,
                document_type=document_type, document_number=document_number,
                phone_number=phone_number,
            )
        except GatewayError as exc:
            # A queued recharge stays pending while the gateway is unreachable,
            # so the task's retry charges that same record.
            if queued and isinstance(exc, GatewayUnavailableError):
                raise
            transaction.status = Transaction.Status.FAILED
            transaction.save(update_fields=['status'])
            raise
        transaction.external_transaction_id = external_id
        transaction.status = Transaction.Status.SUCCESS
        transaction.save(update_fields=['external_transaction_id', 'status'])
        with db_transaction.atomic():
            transaction.balance_after = self._credit_balance(wallet, amount)
            transaction.save(update_fields=['balance_after'])

        from .tasks import send_recharge_confirmation_email
        send_recharge_confirmation_email.delay(transaction.id)

        return transaction

    def _validate_amount(self, amount: Decimal) -> None:
        if amount <= 0:
            raise ValueError('Recharge amount must be greater than zero.')

    def _create_pending_transaction(self, wallet: Wallet, amount: Decimal) -> Transaction:
        return Transaction.objects.create(
            wallet=wallet,
            amount=amount,
            gateway=self.gateway_code,
            status=Transaction.Status.PENDING,
            type=Transaction.Type.RECHARGE,
        )

    def _credit_balance(self, wallet: Wallet, amount: Decimal) -> Decimal:
        return credit_wallet(wallet, amount)

    @abstractmethod
    def _send_charge_request(
        self, wallet: Wallet, amount: Decimal, token: str = None,
        document_type: str = None, document_number: str = None,
        phone_number: str = None,
    ) -> str:
        """Send the charge to the external gateway and return its external
        transaction id. Must raise GatewayError on failure."""
        raise NotImplementedError


class KushkiGateway(PaymentGateway):
    gateway_code = Transaction.Gateway.KUSHKI

    def _send_charge_request(
        self, wallet: Wallet, amount: Decimal, token: str = None,
        document_type: str = None, document_number: str = None,
        phone_number: str = None,
    ) -> str:
        if not token:
            raise GatewayError(_('Falta el token de Kushki generado en el frontend.'))

        parent_user = wallet.student.parent.user

        try:
            response = requests.post(
                f'{settings.KUSHKI_API_URL}/card/v1/charges',
                json={
                    'token': token,
                    'amount': {
                        'subtotalIva': 0,
                        'subtotalIva0': float(amount),
                        'ice': 0,
                        'iva': 0,
                        'currency': 'USD',
                    },
                    'contactDetails': {
                        'documentType': document_type or 'CC',
                        'documentNumber': document_number or '',
                        'email': parent_user.email or '',
                        'firstName': parent_user.first_name,
                        'lastName': parent_user.last_name,
                        'phoneNumber': phone_number or '',
                    },
                },
                headers={
                    'Private-Merchant-Id': settings.KUSHKI_PRIVATE_MERCHANT_ID,
                    'Content-Type': 'application/json',
                },
                timeout=settings.GATEWAY_HTTP_TIMEOUT,
            )
            data = response.json()
        except requests.ConnectionError as exc:
            # Includes ConnectTimeout: the request never reached Kushki, retry is safe.
            raise GatewayUnavailableError(_('Kushki no está disponible.')) from exc
        except requests.RequestException as exc:
            # E.g. ReadTimeout or a non-JSON body: the charge may have gone through,
            # so it must NOT be retried automatically.
            raise GatewayError(_('Kushki no respondió al cobro.')) from exc

        if response.status_code not in (200, 201) or 'ticketNumber' not in data:
            raise GatewayError(data.get('message', _('Kushki rechazó el cobro.')))
        return data['ticketNumber']


class PayphoneGateway(PaymentGateway):
    """Not used directly in Payphone's real flow — that goes through
    PayphonePreparer (two-step Prepare/Confirm). This class only exists so
    GatewayRouter keeps a uniform interface between gateways; calling it by
    mistake must fail explicitly, not silently."""

    gateway_code = Transaction.Gateway.PAYPHONE

    def _send_charge_request(
        self, wallet: Wallet, amount: Decimal, token: str = None,
        document_type: str = None, document_number: str = None,
        phone_number: str = None,
    ) -> str:
        raise NotImplementedError('Payphone real usa PayphonePreparer, no este flujo síncrono.')


class GatewayRouter:
    """Decide which gateway to use with a thershold of $5"""

    def get_gateway(self, amount: Decimal) -> PaymentGateway:
        threshold = settings.WALLET_RECHARGE_GATEWAY_THRESHOLD
        if amount < threshold:
            return PayphoneGateway()
        return KushkiGateway()


class PayphonePreparer:

    def prepare(self, wallet: Wallet, amount: Decimal) -> dict:
        transaction = Transaction.objects.create(
            wallet=wallet,
            amount=amount,
            gateway=Transaction.Gateway.PAYPHONE,
            status=Transaction.Status.PENDING,
            type=Transaction.Type.RECHARGE,
        )
        try:
            response = requests.post(
                f'{settings.PAYPHONE_API_URL}/button/Prepare',
                json={
                    'amount': int(amount * 100),
                    'amountWithoutTax': int(amount * 100),
                    'clientTransactionId': str(transaction.id),
                    'currency': 'USD',
                    'storeId': settings.PAYPHONE_STORE_ID,
                    'reference': f'Recarga billetera #{wallet.id}',
                    'responseUrl': settings.PAYPHONE_RESPONSE_URL,
                },
                headers={
                    'Authorization': f'Bearer {settings.PAYPHONE_TOKEN}',
                    'Content-Type': 'application/json',
                },
                timeout=settings.GATEWAY_HTTP_TIMEOUT,
            )
        except requests.RequestException as exc:
            # Gateway unreachable: do not leave an orphan PENDING transaction.
            transaction.status = Transaction.Status.FAILED
            transaction.save(update_fields=['status'])
            raise GatewayError(_('Payphone no está disponible.')) from exc

        try:
            data = response.json() if response.content else {}
        except ValueError:
            # A proxy or outage page instead of JSON must not become a 500.
            data = {}
        if not isinstance(data, dict):
            data = {}

        if response.status_code != 200 or 'payWithCard' not in data or 'paymentId' not in data:
            transaction.status = Transaction.Status.FAILED
            transaction.save(update_fields=['status'])
            raise GatewayError(data.get('message', _('Payphone rechazó la recarga.')))

        payment_url = data['payWithCard']
        redirect_url = (
            f"{settings.PAYPHONE_REDIRECT_BASE_URL}?target={urllib.parse.quote(payment_url, safe='')}"
        )

        transaction.external_transaction_id = str(data['paymentId'])
        transaction.save(update_fields=['external_transaction_id'])

        return {
            'transaction_id': transaction.id,
            'payment_url': redirect_url,
        }

    def confirm(self, payphone_id: int, client_transaction_id: str) -> Transaction:
        with db_transaction.atomic():
            # Row lock: concurrent callbacks for the same transaction run one at a time.
            transaction = (
                Transaction.objects.select_for_update()
                .select_related('wallet')
                .get(pk=client_transaction_id)
            )
            if transaction.status == Transaction.Status.SUCCESS:
                # Already credited: a retried callback must not credit the wallet twice.
                return transaction

            response = requests.post(
                f'{settings.PAYPHONE_API_URL}/button/V2/Confirm',
                json={'id': payphone_id, 'clientTxId': client_transaction_id},
                headers={
                    'Authorization': f'Bearer {settings.PAYPHONE_TOKEN}',
                    'Content-Type': 'application/json',
                },
                timeout=settings.GATEWAY_HTTP_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()

            if data.get('transactionStatus') == 'Approved':
                transaction.status = Transaction.Status.SUCCESS
                transaction.balance_after = credit_wallet(transaction.wallet, transaction.amount)

                from .tasks import send_recharge_confirmation_email
                send_recharge_confirmation_email.delay(transaction.id)
            else:
                transaction.status = Transaction.Status.FAILED
            transaction.save(update_fields=['status', 'balance_after'])
            return transaction


class RechargeService:
    """Starts a recharge with whichever gateway handles the amount, so views do
    not branch per gateway. Returns (body, http_status); raises GatewayError
    when the recharge cannot start."""

    def start(self, wallet, amount, kushki_token=None, document_type=None, document_number=None, phone_number=None):
        gateway = GatewayRouter().get_gateway(amount)
        if gateway.gateway_code == Transaction.Gateway.PAYPHONE:
            result = PayphonePreparer().prepare(wallet, amount)
            return {'transaction_id': result['transaction_id'], 'payment_url': result['payment_url']}, 200

        if not kushki_token:
            raise GatewayError(_('Falta el token de Kushki.'))
        expire_unclaimed_recharges()
        # Recorded before queuing, so a recharge no worker takes can be failed
        # on time instead of being charged much later with an expired token.
        transaction = gateway._create_pending_transaction(wallet, amount)
        from .tasks import process_recharge_task
        try:
            process_recharge_task.delay(
                transaction.id, kushki_token, document_type, document_number, phone_number,
            )
        except (OperationalError, OSError) as exc:
            Transaction.objects.filter(pk=transaction.pk).update(status=Transaction.Status.FAILED)
            raise GatewayUnavailableError(
                _('El servicio de pagos no está disponible en este momento. Intenta de nuevo en unos minutos.')
            ) from exc
        return {'detail': _('Recarga recibida, procesando.')}, 202


def expire_unclaimed_recharges(now=None) -> int:
    """
    Fails the card recharges no Celery worker took within
    RECHARGE_QUEUE_TIMEOUT_SECONDS (the worker is down). They are never
    charged afterwards: claim_pending_recharge() refuses them. Runs whenever a
    recharge starts or the parent opens the movements, so the app always ends
    up showing a final state. Returns how many were failed.
    """
    deadline = (now or timezone.now()) - timedelta(seconds=settings.RECHARGE_QUEUE_TIMEOUT_SECONDS)
    return Transaction.objects.filter(
        type=Transaction.Type.RECHARGE,
        gateway=Transaction.Gateway.KUSHKI,
        status=Transaction.Status.PENDING,
        claimed_at__isnull=True,
        created_at__lt=deadline,
    ).update(status=Transaction.Status.FAILED)


def claim_pending_recharge(transaction_id: int):
    """Marks the queued recharge as taken by this worker and returns it, or
    None when it expired, failed or another worker already took it: in that
    case the card must not be charged."""
    expire_unclaimed_recharges()
    claimed = Transaction.objects.filter(
        pk=transaction_id, status=Transaction.Status.PENDING, claimed_at__isnull=True,
    ).update(claimed_at=timezone.now())
    if not claimed:
        return None
    return Transaction.objects.select_related('wallet').get(pk=transaction_id)


def release_recharge(transaction: Transaction) -> None:
    """Gives the recharge back to the queue before a retry (gateway unreachable)."""
    Transaction.objects.filter(pk=transaction.pk, status=Transaction.Status.PENDING).update(claimed_at=None)


def fail_recharge(transaction: Transaction) -> None:
    Transaction.objects.filter(pk=transaction.pk, status=Transaction.Status.PENDING).update(
        status=Transaction.Status.FAILED,
    )
