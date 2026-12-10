"""Deployment checks: `manage.py check --deploy` fails when personal data would be
encrypted with a missing or reused key."""
from django.conf import settings
from django.core.checks import Error, Tags, register

SEEDS = ('BIOMETRIC_ENCRYPTION_KEY', 'PERSONAL_IMAGE_ENCRYPTION_KEY')


@register(Tags.security, deploy=True)
def encryption_keys_are_set(app_configs, **kwargs):
    errors = []
    values = {name: getattr(settings, name, '') for name in SEEDS}
    for name, value in values.items():
        if not value:
            errors.append(Error(f'{name} is not set.', hint='Set a long random value in the environment.', id='core.E001'))
        elif value == settings.SECRET_KEY:
            errors.append(Error(f'{name} must differ from SECRET_KEY.', id='core.E002'))
    if values[SEEDS[0]] and values[SEEDS[0]] == values[SEEDS[1]]:
        errors.append(Error('The biometric and personal-image seeds must be different.', id='core.E003'))
    return errors
