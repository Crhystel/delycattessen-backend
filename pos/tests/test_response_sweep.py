"""RNF-04: no API route returns facial data. Every parameterless GET route of the API is
called with each role, and no answer may carry the embedding, its ciphertext or its keys."""

import pytest
from django.urls import URLPattern, URLResolver, get_resolver

pytestmark = pytest.mark.django_db

BIOMETRIC_KEYS = {'embedding', 'encrypted_embedding', 'nonce', 'tag', 'vector'}
SKIPPED = ('/media/', '/static/', '/admin/')


def parameterless_routes():
    """Route strings of the API that need no URL arguments."""
    routes = []

    def walk(patterns, prefix):
        for pattern in patterns:
            text = prefix + str(pattern.pattern)
            if isinstance(pattern, URLResolver):
                walk(pattern.url_patterns, text)
            elif isinstance(pattern, URLPattern):
                clean = text.replace('^', '').replace('$', '')
                if any(char in clean for char in '<(?\\'):
                    continue
                routes.append('/' + clean.lstrip('/'))

    walk(get_resolver().url_patterns, '')
    return sorted({route for route in routes if route.startswith('/api/') and not route.startswith(SKIPPED)})


def keys_of(value):
    if isinstance(value, dict):
        return set(value) | set().union(*(keys_of(item) for item in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(keys_of(item) for item in value)) if value else set()
    return set()


def test_the_sweep_finds_a_meaningful_number_of_routes():
    assert len(parameterless_routes()) >= 15


def test_no_route_ever_returns_facial_data(security_world, client_for, store_face):
    world = security_world
    store_face(world.family_a.student_user, seed=1)
    store_face(world.teacher_a, seed=2)
    from users.models import UserBiometric

    ciphertexts = [bytes(row.encrypted_embedding).hex() for row in UserBiometric.objects.all()]
    users = [
        world.admin_a, world.operator_a, world.teacher_a, world.family_a.parent, world.family_a.student_user,
    ]
    checked = 0

    for user in users:
        client = client_for(user)
        for route in parameterless_routes():
            response = client.get(route)
            if response.status_code != 200 or 'json' not in response.get('Content-Type', ''):
                continue
            checked += 1
            assert not keys_of(response.json()) & BIOMETRIC_KEYS, f'{route} as {user.role}'
            body = response.content.decode()
            assert not any(hex_value in body for hex_value in ciphertexts), f'{route} as {user.role}'

    assert checked >= 20
