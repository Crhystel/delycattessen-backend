"""Key handling shared by every at-rest encryption of the backend."""
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def require_secret(setting_name: str) -> str:
    """Value of an encryption seed. Refuses an empty seed and one equal to SECRET_KEY,
    so a missing variable never silently reuses the JWT signing key."""
    value = getattr(settings, setting_name, '') or ''
    if not value:
        raise ImproperlyConfigured(f'{setting_name} is not set.')
    if value == settings.SECRET_KEY:
        raise ImproperlyConfigured(f'{setting_name} must differ from SECRET_KEY.')
    return value


def derive_key(seed: str, context: bytes) -> bytes:
    """256-bit key from `seed`; `context` keeps the keys of different data types apart."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=context).derive(seed.encode('utf-8'))
