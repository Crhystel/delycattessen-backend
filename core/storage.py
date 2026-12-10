"""Encrypted-at-rest file storage for personal data (minors' photos, credit reports).

Layout of a stored file: MAGIC | version | nonce (12 bytes) | AES-256-GCM ciphertext+tag.
Files are only readable through `_open`; there is no public URL for them.
"""
import io
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

from .crypto import derive_key, require_secret

MAGIC = b'DLYE'
VERSION = b'\x01'
HEADER_LENGTH = len(MAGIC) + len(VERSION)
NONCE_LENGTH = 12
KEY_CONTEXT = b'delycattessen/personal-files/v1'
SEED_SETTING = 'PERSONAL_IMAGE_ENCRYPTION_KEY'


def is_encrypted(blob: bytes) -> bool:
    return blob.startswith(MAGIC + VERSION)


def encrypt_bytes(data: bytes, key: bytes | None = None) -> bytes:
    key = key or derive_key(require_secret(SEED_SETTING), KEY_CONTEXT)
    nonce = os.urandom(NONCE_LENGTH)
    return MAGIC + VERSION + nonce + AESGCM(key).encrypt(nonce, data, None)


def decrypt_bytes(blob: bytes, key: bytes | None = None) -> bytes:
    """Raises InvalidTag when the key is wrong or the file was tampered with."""
    key = key or derive_key(require_secret(SEED_SETTING), KEY_CONTEXT)
    nonce = blob[HEADER_LENGTH:HEADER_LENGTH + NONCE_LENGTH]
    return AESGCM(key).decrypt(nonce, blob[HEADER_LENGTH + NONCE_LENGTH:], None)


class EncryptedFileSystemStorage(FileSystemStorage):
    def _save(self, name, content):
        content.seek(0)
        return super()._save(name, ContentFile(encrypt_bytes(content.read())))

    def _open(self, name, mode='rb'):
        with super()._open(name, 'rb') as stored:
            blob = stored.read()
        # A file without the header is a legacy plaintext one waiting for
        # `encrypt_personal_images`; it is still readable so nothing is lost meanwhile.
        data = decrypt_bytes(blob) if is_encrypted(blob) else blob
        return ContentFile(data, name=name)

    def url(self, name):
        raise NotImplementedError('Personal files have no public URL; serve them through an authenticated view.')


def personal_file_storage():
    """Callable used by model fields so migrations do not freeze a storage instance."""
    return EncryptedFileSystemStorage()


def sniff_image_content_type(data: bytes) -> str:
    """MIME type of image bytes (JPEG after the resize, but a failed resize keeps the original)."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as image:
            return Image.MIME.get(image.format, 'application/octet-stream')
    except (UnidentifiedImageError, OSError):
        return 'application/octet-stream'
