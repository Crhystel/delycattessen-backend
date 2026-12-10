"""RNF-04: consent revocation and end-of-cycle purge erase the facial data."""
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.test import APIClient

from pos.tests.test_personal_photos import disk_path, give_photo
from users.models import AuditLog, CustomUser, UserBiometric

pytestmark = pytest.mark.django_db

EXTRACT = 'core.biometrics.BiometricValidationMixin.extract_face_embedding'


def revoke_url(student):
    return f'/api/users/children/{student.id}/biometrics/'


@pytest.fixture
def enrolled(security_world, store_face):
    """Family A's child with a stored photo and an encrypted face vector."""
    student = security_world.family_a.student
    give_photo(student)
    vector = store_face(security_world.family_a.student_user, seed=1)
    return security_world, student, vector


@pytest.fixture
def admin_b(security_world):
    return CustomUser.objects.create_user(
        username='admin_b', email='admin_b@test.com', password='test1234',
        role=CustomUser.Role.ADMIN, institution=security_world.inst_b,
    )


def test_parent_revokes_consent_and_the_face_data_is_erased(enrolled, client_for, django_capture_on_commit_callbacks):
    world, student, _vector = enrolled
    path = disk_path(student)

    with django_capture_on_commit_callbacks(execute=True):
        response = client_for(world.family_a.parent).delete(revoke_url(student))

    assert response.status_code == 200
    assert response.json() == {'biometric_registered': False}
    assert not UserBiometric.objects.filter(user=student.user).exists()
    student.refresh_from_db()
    assert not student.profile_picture
    assert not path.exists()
    student.user.refresh_from_db()
    assert student.user.is_active and student.user.deleted_at is None, 'the account stays'


def test_after_revoking_the_pos_no_longer_recognises_the_face(enrolled, client_for, photo):
    world, student, vector = enrolled
    cashier = client_for(world.operator_a)
    with mock.patch(EXTRACT, return_value=vector):
        assert cashier.post('/api/pos/identify/face/', {'photo': photo()}, format='multipart').status_code == 200

    client_for(world.family_a.parent).delete(revoke_url(student))

    with mock.patch(EXTRACT, return_value=vector):
        response = cashier.post('/api/pos/identify/face/', {'photo': photo()}, format='multipart')
    assert response.status_code != 200


def test_the_revocation_is_audited_without_secrets(enrolled, client_for):
    world, student, _vector = enrolled

    client_for(world.family_a.parent).delete(revoke_url(student))

    entry = AuditLog.objects.get(action=AuditLog.Action.BIOMETRIC_REVOKED)
    assert entry.actor_id == world.family_a.parent.id
    assert entry.target_id == student.user_id
    assert entry.source == AuditLog.Source.API
    assert entry.detail == {'reason': 'consent_revoked'}


def test_sede_admin_can_revoke(enrolled, client_for):
    world, student, _vector = enrolled

    assert client_for(world.admin_a).delete(revoke_url(student)).status_code == 200
    assert not UserBiometric.objects.filter(user=student.user).exists()


@pytest.mark.parametrize('who', ['other_parent', 'foreign_parent', 'cashier', 'teacher', 'foreign_admin', 'child'])
def test_nobody_else_can_revoke_and_nothing_changes(enrolled, client_for, admin_b, who):
    world, student, _vector = enrolled
    user = {
        'other_parent': world.family_a2.parent, 'foreign_parent': world.family_b.parent,
        'cashier': world.operator_a, 'teacher': world.teacher_a, 'foreign_admin': admin_b,
        'child': world.family_a.student_user,
    }[who]

    response = client_for(user).delete(revoke_url(student))

    assert response.status_code == 403
    assert UserBiometric.objects.filter(user=student.user).exists()
    student.refresh_from_db()
    assert student.profile_picture


def test_anonymous_cannot_revoke(enrolled):
    _world, student, _vector = enrolled

    assert APIClient().delete(revoke_url(student)).status_code == 401


# --- end of school cycle ---------------------------------------------------------------

def run_purge(*args):
    out = StringIO()
    call_command('purge_biometrics', *args, stdout=out)
    return out.getvalue()


def age_biometrics(days):
    UserBiometric.objects.update(created_at=timezone.now() - timedelta(days=days))


def test_purge_dry_run_only_counts(enrolled):
    _world, student, _vector = enrolled
    age_biometrics(400)

    output = run_purge('--before', timezone.now().date().isoformat(), '--dry-run')

    assert '1 registro' in output
    assert UserBiometric.objects.filter(user=student.user).exists()


def test_purge_erases_old_biometrics_and_photos(enrolled, django_capture_on_commit_callbacks):
    _world, student, _vector = enrolled
    path = disk_path(student)
    age_biometrics(400)

    with django_capture_on_commit_callbacks(execute=True):
        run_purge('--before', timezone.now().date().isoformat())

    assert not UserBiometric.objects.exists()
    assert not path.exists()
    entry = AuditLog.objects.get(action=AuditLog.Action.BIOMETRIC_REVOKED)
    assert entry.source == AuditLog.Source.SYSTEM
    assert entry.detail == {'reason': 'school_cycle_end'}


def test_purge_keeps_recent_biometrics(enrolled):
    _world, student, _vector = enrolled

    run_purge('--before', (timezone.now() - timedelta(days=30)).date().isoformat())

    assert UserBiometric.objects.filter(user=student.user).exists()


def test_purge_can_be_limited_to_one_sede(security_world, store_face):
    world = security_world
    store_face(world.family_a.student_user, seed=1)
    store_face(world.family_b.student_user, seed=2)
    age_biometrics(400)

    run_purge('--before', timezone.now().date().isoformat(), '--institution', str(world.inst_a.id))

    assert not UserBiometric.objects.filter(user=world.family_a.student_user).exists()
    assert UserBiometric.objects.filter(user=world.family_b.student_user).exists()


def test_purge_rejects_a_bad_date():
    with pytest.raises(CommandError):
        run_purge('--before', 'yesterday')
