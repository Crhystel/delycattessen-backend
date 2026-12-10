"""Personal photos (RNF-04): minors' faces are encrypted at rest, have no public URL and are
readable only through an authenticated, sede-scoped endpoint."""
import io
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
from django.conf import settings as django_settings
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from rest_framework.test import APIClient

from core.storage import HEADER_LENGTH, MAGIC, VERSION
from users.models import CustomUser, StudentProfile

pytestmark = pytest.mark.django_db

EXTRACT = 'core.biometrics.BiometricValidationMixin.extract_face_embedding'


def jpeg_bytes(color='red', size=(24, 24)):
    buffer = io.BytesIO()
    Image.new('RGB', size, color).save(buffer, format='JPEG')
    return buffer.getvalue()


def give_photo(student, data=None):
    data = data or jpeg_bytes()
    student.profile_picture.save('face.jpg', ContentFile(data), save=True)
    return data


def disk_path(student):
    return Path(django_settings.MEDIA_ROOT) / student.profile_picture.name


def photo_url(student):
    return f'/api/users/children/{student.id}/photo/'


@pytest.fixture
def admin_b(security_world):
    return CustomUser.objects.create_user(
        username='admin_b', email='admin_b@test.com', password='test1234',
        role=CustomUser.Role.ADMIN, institution=security_world.inst_b,
    )


# --- encrypted at rest ---------------------------------------------------------

def test_photo_is_stored_encrypted_on_disk(security_world):
    student = security_world.family_a.student
    original = give_photo(student)

    raw = disk_path(student).read_bytes()

    assert raw.startswith(MAGIC + VERSION)
    assert not raw.startswith(b'\xff\xd8'), 'a JPEG header means the file is plaintext'
    assert original not in raw
    assert len(raw) > HEADER_LENGTH + 12 + 16


def test_stored_photo_reads_back_decrypted(security_world):
    student = security_world.family_a.student
    original = give_photo(student)

    with student.profile_picture.open('rb') as stored:
        assert stored.read() == original


def test_two_saves_of_the_same_photo_never_produce_the_same_bytes(security_world):
    first, second = security_world.family_a.student, security_world.family_a2.student
    data = jpeg_bytes()
    give_photo(first, data)
    give_photo(second, data)

    assert disk_path(first).read_bytes() != disk_path(second).read_bytes()


def test_a_photo_has_no_public_url(security_world):
    student = security_world.family_a.student
    give_photo(student)

    with pytest.raises(NotImplementedError):
        student.profile_picture.url


# --- the authenticated endpoint ---------------------------------------------------

def test_parent_reads_their_childs_photo(security_world, client_for):
    student = security_world.family_a.student
    original = give_photo(student)

    response = client_for(security_world.family_a.parent).get(photo_url(student))

    assert response.status_code == 200
    assert response.content == original
    assert response['Content-Type'] == 'image/jpeg'
    assert response['Cache-Control'] == 'private, no-store'
    assert response['X-Content-Type-Options'] == 'nosniff'


def test_an_image_client_accept_header_is_answered(security_world, client_for):
    student = security_world.family_a.student
    give_photo(student)

    response = client_for(security_world.family_a.parent).get(photo_url(student), HTTP_ACCEPT='image/avif,image/webp,*/*')

    assert response.status_code == 200


def test_sede_admin_reads_the_photo(security_world, client_for):
    student = security_world.family_a.student
    give_photo(student)

    assert client_for(security_world.admin_a).get(photo_url(student)).status_code == 200


@pytest.mark.parametrize('who', ['other_parent', 'foreign_parent', 'cashier', 'teacher', 'foreign_admin', 'child'])
def test_everyone_else_is_refused(security_world, client_for, admin_b, who):
    world = security_world
    student = world.family_a.student
    give_photo(student)
    user = {
        'other_parent': world.family_a2.parent, 'foreign_parent': world.family_b.parent,
        'cashier': world.operator_a, 'teacher': world.teacher_a, 'foreign_admin': admin_b,
        'child': world.family_a.student_user,
    }[who]

    response = client_for(user).get(photo_url(student))

    assert response.status_code == 403


def test_anonymous_gets_401(security_world):
    student = security_world.family_a.student
    give_photo(student)

    assert APIClient().get(photo_url(student)).status_code == 401


def test_a_student_without_photo_answers_404(security_world, client_for):
    student = security_world.family_a.student

    assert client_for(security_world.family_a.parent).get(photo_url(student)).status_code == 404


# --- the URL the clients receive ---------------------------------------------------

def test_children_list_points_to_the_authenticated_endpoint(security_world, client_for):
    student = security_world.family_a.student
    give_photo(student)

    body = client_for(security_world.family_a.parent).get('/api/users/children/').json()

    url = body[0]['profile_picture'] if isinstance(body, list) else body['results'][0]['profile_picture']
    assert url.startswith('http://testserver/api/users/children/')
    assert '/photo/?v=' in url
    assert '/media/' not in url


def test_children_list_has_no_url_when_there_is_no_photo(security_world, client_for):
    body = client_for(security_world.family_a.parent).get('/api/users/children/').json()

    rows = body if isinstance(body, list) else body['results']
    assert rows[0]['profile_picture'] is None


def test_the_photo_url_changes_when_the_photo_changes(security_world, client_for):
    student = security_world.family_a.student
    give_photo(student, jpeg_bytes('red'))
    parent = client_for(security_world.family_a.parent)
    first = parent.get('/api/users/children/').json()
    first = (first if isinstance(first, list) else first['results'])[0]['profile_picture']

    give_photo(student, jpeg_bytes('blue'))
    second = parent.get('/api/users/children/').json()
    second = (second if isinstance(second, list) else second['results'])[0]['profile_picture']

    assert first != second


# --- replacing the photo ---------------------------------------------------------------

def test_replacing_the_photo_deletes_the_old_file(security_world, client_for, django_capture_on_commit_callbacks):
    student = security_world.family_a.student
    give_photo(student)
    old_path = disk_path(student)
    upload = SimpleUploadedFile('new.jpg', jpeg_bytes('blue'), content_type='image/jpeg')
    vector = np.ones(128, dtype=np.float32) / np.sqrt(128)

    with mock.patch(EXTRACT, return_value=vector), django_capture_on_commit_callbacks(execute=True):
        response = client_for(security_world.family_a.parent).patch(
            photo_url(student), {'profile_picture': upload, 'accept_terms': 'true'}, format='multipart',
        )

    assert response.status_code == 200, response.content
    student = StudentProfile.objects.get(pk=student.pk)
    assert not old_path.exists(), 'the replaced face must not stay on disk'
    assert disk_path(student).read_bytes().startswith(MAGIC + VERSION)
    assert response.json()['profile_picture'].startswith('http://testserver/api/users/children/')


def test_biometric_registration_never_keeps_the_raw_picture(security_world, client_for, photo):
    world = security_world
    unit = np.ones(128, dtype=np.float32) / np.sqrt(128)

    with mock.patch(EXTRACT, return_value=unit):
        response = client_for(world.family_a.parent).post(
            '/api/users/biometrics/register/',
            {'photo': photo(), 'target_user_id': world.family_a.student_user.id}, format='multipart',
        )

    assert response.status_code == 201, response.content
    media = Path(django_settings.MEDIA_ROOT)
    assert not any(media.rglob('*')), 'registering a face must not write any file'


def test_no_route_serves_personal_files_even_in_debug(settings):
    """With DEBUG on, the development `/media/` route only exposes the public catalog images."""
    import importlib

    from django.urls import Resolver404, clear_url_caches, resolve

    import delycattessen_backend.urls as root_urls

    settings.DEBUG = True
    importlib.reload(root_urls)
    clear_url_caches()
    try:
        assert resolve('/media/catalog/menu_items/pan.jpg')
        for personal in ('/media/profiles/students/face.jpg', '/media/exports/report.xlsx'):
            with pytest.raises(Resolver404):
                resolve(personal)
    finally:
        settings.DEBUG = False
        importlib.reload(root_urls)
        clear_url_caches()
