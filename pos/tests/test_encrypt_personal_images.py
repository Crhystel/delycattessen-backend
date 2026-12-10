"""Migration command: encrypts the personal files that were stored in plaintext."""
import io
from io import StringIO
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.core.management import call_command
from django.core.management.base import CommandError
from PIL import Image

from core.crypto import derive_key
from core.storage import KEY_CONTEXT, decrypt_bytes, encrypt_bytes, is_encrypted
from users.models import StudentProfile

pytestmark = pytest.mark.django_db


def jpeg():
    buffer = io.BytesIO()
    Image.new('RGB', (16, 16), 'green').save(buffer, format='JPEG')
    return buffer.getvalue()


def plaintext_file(relative, data=None):
    path = Path(django_settings.MEDIA_ROOT) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data or jpeg())
    return path


def run(*args):
    out = StringIO()
    call_command('encrypt_personal_images', *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def legacy_photo(security_world):
    """A student whose photo is still a plaintext file (as before the encryption)."""
    student = security_world.family_a.student
    path = plaintext_file('profiles/students/legacy.jpg')
    StudentProfile.objects.filter(pk=student.pk).update(profile_picture='profiles/students/legacy.jpg')
    return student, path


def test_legacy_plaintext_is_still_readable_before_the_migration(legacy_photo):
    student, path = legacy_photo
    student.refresh_from_db()

    with student.profile_picture.open('rb') as stored:
        assert stored.read() == path.read_bytes()


def test_dry_run_writes_nothing(legacy_photo):
    _student, path = legacy_photo
    before = path.read_bytes()

    output = run('--dry-run')

    assert '1 cifrado' in output
    assert path.read_bytes() == before


def test_the_command_encrypts_and_the_photo_still_opens(legacy_photo):
    student, path = legacy_photo
    original = path.read_bytes()

    run()

    assert is_encrypted(path.read_bytes())
    assert original not in path.read_bytes()
    student.refresh_from_db()
    with student.profile_picture.open('rb') as stored:
        assert stored.read() == original
    assert not list(path.parent.glob('*.tmp'))


def test_running_it_twice_changes_nothing(legacy_photo):
    _student, path = legacy_photo
    run()
    first = path.read_bytes()

    output = run()

    assert '0 cifrado' in output and '1 ya cifrado' in output
    assert path.read_bytes() == first


def test_orphan_files_are_encrypted_too_or_deleted_on_request(legacy_photo):
    _student, _path = legacy_photo
    orphan = plaintext_file('profiles/students/orphan.jpg')

    run()
    assert is_encrypted(orphan.read_bytes()), 'an unreferenced face must not stay in plaintext either'

    plaintext_file('profiles/students/orphan2.jpg')
    output = run('--delete-orphans')
    assert not (orphan.parent / 'orphan2.jpg').exists()
    assert '2 huérfano' in output


def test_exports_are_encrypted(security_world):
    path = plaintext_file('exports/report.xlsx', b'PK\x03\x04 credit report')

    run()

    assert is_encrypted(path.read_bytes())


def test_rotation_re_encrypts_with_the_current_key(legacy_photo, monkeypatch):
    student, path = legacy_photo
    original = path.read_bytes()
    old_key = derive_key('old-personal-seed', KEY_CONTEXT)
    path.write_bytes(encrypt_bytes(original, old_key))
    monkeypatch.setenv('OLD_PERSONAL_IMAGE_SEED', 'old-personal-seed')

    output = run('--rotate')

    assert '1 rotado' in output
    assert decrypt_bytes(path.read_bytes()) == original


def test_rotation_requires_the_old_seed(monkeypatch):
    monkeypatch.delenv('OLD_PERSONAL_IMAGE_SEED', raising=False)

    with pytest.raises(CommandError):
        run('--rotate')
