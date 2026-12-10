import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.crypto import derive_key
from core.storage import KEY_CONTEXT, decrypt_bytes, encrypt_bytes, is_encrypted

# Folders that hold personal files (see EncryptedFileSystemStorage users).
PERSONAL_FOLDERS = ('profiles/students', 'exports')


class Command(BaseCommand):
    help = (
        "Cifra los archivos personales que siguen en texto plano (fotos de estudiantes y reportes "
        "exportados). Es idempotente: los ya cifrados se saltan. Con --rotate vuelve a cifrar con la "
        "clave actual los que estaban cifrados con OLD_PERSONAL_IMAGE_SEED."
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Solo cuenta; no escribe nada.')
        parser.add_argument(
            '--delete-orphans', action='store_true',
            help='Borra los archivos que ninguna fila de la base de datos usa (en vez de cifrarlos).',
        )
        parser.add_argument(
            '--rotate', action='store_true',
            help='Re-cifra con la clave actual los archivos cifrados con OLD_PERSONAL_IMAGE_SEED.',
        )

    def handle(self, *args, **options):
        old_key = None
        if options['rotate']:
            old_seed = os.environ.get('OLD_PERSONAL_IMAGE_SEED')
            if not old_seed:
                raise CommandError('Define OLD_PERSONAL_IMAGE_SEED con la clave anterior para usar --rotate.')
            old_key = derive_key(old_seed, KEY_CONTEXT)

        referenced = self._referenced_files()
        totals = {'encrypted': 0, 'rotated': 0, 'already': 0, 'orphans_deleted': 0, 'orphans_found': 0}
        root = Path(settings.MEDIA_ROOT)

        for folder in PERSONAL_FOLDERS:
            base = root / folder
            if not base.is_dir():
                continue
            for path in sorted(p for p in base.rglob('*') if p.is_file() and not p.name.endswith('.tmp')):
                relative = path.relative_to(root).as_posix()
                is_orphan = relative not in referenced
                if is_orphan:
                    totals['orphans_found'] += 1
                    if options['delete_orphans']:
                        if not options['dry_run']:
                            path.unlink()
                        totals['orphans_deleted'] += 1
                        continue
                self._convert(path, old_key, options['dry_run'], totals)

        mode = 'Dry run: ' if options['dry_run'] else ''
        self.stdout.write(self.style.SUCCESS(
            f"{mode}{totals['encrypted']} cifrado(s), {totals['rotated']} rotado(s), "
            f"{totals['already']} ya cifrado(s), {totals['orphans_found']} huérfano(s) "
            f"({totals['orphans_deleted']} borrado(s))."
        ))

    def _referenced_files(self):
        from pos.models import ReportExport
        from users.models import StudentProfile

        names = set(StudentProfile.objects.exclude(profile_picture='').values_list('profile_picture', flat=True))
        names |= set(ReportExport.objects.exclude(file='').values_list('file', flat=True))
        return names

    def _convert(self, path, old_key, dry_run, totals):
        blob = path.read_bytes()
        if is_encrypted(blob):
            if old_key is None:
                totals['already'] += 1
                return
            try:
                decrypt_bytes(blob)
                totals['already'] += 1  # already readable with the current key
                return
            except Exception:  # noqa: BLE001 - wrong key means it still uses the old one
                plain = decrypt_bytes(blob, old_key)
                totals['rotated'] += 1
        else:
            plain = blob
            totals['encrypted'] += 1
        if dry_run:
            return
        encrypted = encrypt_bytes(plain)
        if decrypt_bytes(encrypted) != plain:
            raise CommandError(f'La verificación falló para {path.name}; no se modificó el archivo.')
        temp = path.with_name(path.name + '.tmp')
        temp.write_bytes(encrypted)
        os.replace(temp, path)
