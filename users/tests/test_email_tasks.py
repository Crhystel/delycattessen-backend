"""The password e-mails: the reset code reaches the right inbox and nothing secret is in the child notice."""
import pytest
from django.core import mail

from users.tasks import send_child_password_changed_email, send_password_reset_email

pytestmark = pytest.mark.django_db


def test_reset_email_carries_the_code_to_the_requested_address():
    send_password_reset_email('parent@example.com', '482913')

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ['parent@example.com']
    assert '482913' in message.body
    assert '482913' in message.alternatives[0][0]
    assert 'vence en 15 minutos' in message.body


def test_child_password_notice_names_the_child_but_never_a_password():
    send_child_password_changed_email('parent@example.com', 'Ana', 'LUIS PEREZ', 'luis_perez')

    message = mail.outbox[0]
    assert message.to == ['parent@example.com']
    assert 'LUIS PEREZ' in message.body and 'luis_perez' in message.body
    assert 'Hola, Ana' in message.body
    assert 'contraseña es' not in message.body.lower()
    assert message.alternatives, 'the HTML version is attached'
