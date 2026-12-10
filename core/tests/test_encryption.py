"""RNF-04: how the personal data is encrypted. AES-256-GCM for the embeddings and personal
files (never reusing SECRET_KEY) and PBKDF2 for passwords."""
import numpy as np
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.apps import apps
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ImproperlyConfigured

from core.biometrics import BiometricValidationMixin
from core.checks import encryption_keys_are_set
from core.crypto import derive_key, require_secret
from core.storage import KEY_CONTEXT, MAGIC, VERSION, decrypt_bytes, encrypt_bytes, is_encrypted


@pytest.fixture
def vector():
    return np.random.default_rng(7).normal(size=128).astype(np.float32)


# --- files ---------------------------------------------------------------------------

def test_file_encryption_round_trips():
    data = b'\xff\xd8 a face ' * 100

    blob = encrypt_bytes(data)

    assert is_encrypted(blob)
    assert blob.startswith(MAGIC + VERSION)
    assert data not in blob
    assert decrypt_bytes(blob) == data


def test_file_nonce_is_never_repeated():
    nonces = {encrypt_bytes(b'same bytes')[len(MAGIC + VERSION):len(MAGIC + VERSION) + 12] for _ in range(300)}

    assert len(nonces) == 300


def test_file_with_a_wrong_key_does_not_decrypt():
    blob = encrypt_bytes(b'secret photo')

    with pytest.raises(InvalidTag):
        decrypt_bytes(blob, derive_key('another seed', KEY_CONTEXT))


@pytest.mark.parametrize('offset', [-1, -20, 20])
def test_file_with_a_flipped_byte_is_rejected(offset):
    blob = bytearray(encrypt_bytes(b'secret photo ' * 10))
    blob[offset] ^= 0x01

    with pytest.raises(InvalidTag):
        decrypt_bytes(bytes(blob))


# --- embeddings -------------------------------------------------------------------------

def test_embedding_round_trips_and_is_not_stored_in_clear(vector):
    cipher = BiometricValidationMixin()

    ciphertext, nonce, tag = cipher.encrypt_embedding(vector)

    assert vector.tobytes() not in ciphertext
    assert len(nonce) == 12 and len(tag) == 16
    assert np.array_equal(cipher.decrypt_embedding(ciphertext, nonce, tag), vector)


def test_embedding_nonce_is_never_repeated(vector):
    cipher = BiometricValidationMixin()

    nonces = {cipher.encrypt_embedding(vector)[1] for _ in range(300)}

    assert len(nonces) == 300


def test_embedding_with_a_wrong_key_does_not_decrypt(vector, settings):
    ciphertext, nonce, tag = BiometricValidationMixin().encrypt_embedding(vector)
    settings.BIOMETRIC_ENCRYPTION_KEY = 'a different seed'

    with pytest.raises(InvalidTag):
        BiometricValidationMixin().decrypt_embedding(ciphertext, nonce, tag)


def test_embedding_with_a_flipped_tag_is_rejected(vector):
    cipher = BiometricValidationMixin()
    ciphertext, nonce, tag = cipher.encrypt_embedding(vector)
    tampered = bytes([tag[0] ^ 1]) + tag[1:]

    with pytest.raises(InvalidTag):
        cipher.decrypt_embedding(ciphertext, nonce, tampered)


def test_embedding_is_aes_256_gcm(vector):
    cipher = BiometricValidationMixin()
    key = cipher._get_encryption_key()
    ciphertext, nonce, tag = cipher.encrypt_embedding(vector)

    assert len(key) == 32
    assert AESGCM(key).decrypt(nonce, ciphertext + tag, None) == vector.tobytes()


# --- keys: no silent fallback ------------------------------------------------------------

@pytest.mark.parametrize('name', ['BIOMETRIC_ENCRYPTION_KEY', 'PERSONAL_IMAGE_ENCRYPTION_KEY'])
def test_an_empty_seed_fails_instead_of_falling_back(settings, name):
    setattr(settings, name, '')

    with pytest.raises(ImproperlyConfigured):
        require_secret(name)


@pytest.mark.parametrize('name', ['BIOMETRIC_ENCRYPTION_KEY', 'PERSONAL_IMAGE_ENCRYPTION_KEY'])
def test_a_seed_equal_to_secret_key_is_refused(settings, name):
    setattr(settings, name, settings.SECRET_KEY)

    with pytest.raises(ImproperlyConfigured):
        require_secret(name)


def test_encrypting_without_the_biometric_seed_fails(settings, vector):
    settings.BIOMETRIC_ENCRYPTION_KEY = ''

    with pytest.raises(ImproperlyConfigured):
        BiometricValidationMixin().encrypt_embedding(vector)


def test_encrypting_a_file_without_its_seed_fails(settings):
    settings.PERSONAL_IMAGE_ENCRYPTION_KEY = ''

    with pytest.raises(ImproperlyConfigured):
        encrypt_bytes(b'x')


def test_deploy_check_accepts_two_distinct_seeds():
    assert encryption_keys_are_set(None) == []


def test_deploy_check_reports_every_bad_seed(settings):
    settings.BIOMETRIC_ENCRYPTION_KEY = ''
    settings.PERSONAL_IMAGE_ENCRYPTION_KEY = settings.SECRET_KEY

    assert {error.id for error in encryption_keys_are_set(None)} == {'core.E001', 'core.E002'}


def test_deploy_check_refuses_one_seed_for_both_purposes(settings):
    settings.PERSONAL_IMAGE_ENCRYPTION_KEY = settings.BIOMETRIC_ENCRYPTION_KEY

    assert [error.id for error in encryption_keys_are_set(None)] == ['core.E003']


# --- passwords and card data ---------------------------------------------------------------

def test_passwords_are_stored_with_pbkdf2_sha256(settings):
    from django.conf import global_settings

    import delycattessen_backend.settings as project_settings

    assert 'PASSWORD_HASHERS' not in vars(project_settings), 'the project must keep Django default hashers'
    settings.PASSWORD_HASHERS = global_settings.PASSWORD_HASHERS

    stored = make_password('Str0ng-Passw0rd!')

    assert stored.startswith('pbkdf2_sha256$')
    assert 'Str0ng-Passw0rd!' not in stored


def test_wallet_models_have_no_field_for_card_data():
    forbidden = ('card', 'pan', 'cvv', 'cvc', 'expiry', 'expiration', 'kushki_token')

    fields = [
        field.name for model in apps.get_app_config('wallet').get_models() for field in model._meta.get_fields()
    ]

    assert [name for name in fields if any(word in name.lower() for word in forbidden)] == []


# --- the vector is bound to its owner ------------------------------------------------------

def test_a_vector_bound_to_one_user_does_not_decrypt_for_another(vector):
    cipher = BiometricValidationMixin()
    ciphertext, nonce, tag = cipher.encrypt_embedding(vector, user_id=10)

    assert np.array_equal(cipher.decrypt_embedding(ciphertext, nonce, tag, user_id=10), vector)
    with pytest.raises(InvalidTag):
        cipher.decrypt_embedding(ciphertext, nonce, tag, user_id=11)
    with pytest.raises(InvalidTag):
        cipher.decrypt_embedding(ciphertext, nonce, tag)


def test_a_vector_stored_before_the_binding_still_decrypts(vector):
    cipher = BiometricValidationMixin()
    legacy = cipher.encrypt_embedding(vector)

    assert np.array_equal(cipher.decrypt_embedding(*legacy, user_id=10), vector)
