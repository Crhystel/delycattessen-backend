from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from users.models import AuditLog, UserBiometric
from users.services import revoke_biometrics


class Command(BaseCommand):
    help = (
        "Fin de ciclo escolar: elimina los vectores faciales (y las fotos de los estudiantes) "
        "registrados antes de una fecha. Las cuentas se conservan y cada eliminación queda en la auditoría."
    )

    def add_arguments(self, parser):
        parser.add_argument('--before', required=True, help='Fecha límite AAAA-MM-DD: se eliminan los registrados antes de ella.')
        parser.add_argument('--institution', type=int, help='Limita la purga a una sede (id).')
        parser.add_argument('--dry-run', action='store_true', help='Solo cuenta; no elimina nada.')

    def handle(self, *args, **options):
        try:
            cutoff = date.fromisoformat(options['before'])
        except ValueError:
            raise CommandError('--before debe tener el formato AAAA-MM-DD.')

        queryset = UserBiometric.objects.filter(created_at__date__lt=cutoff).select_related('user')
        if options['institution']:
            sede = options['institution']
            queryset = queryset.filter(Q(user__institution_id=sede) | Q(user__student_profile__institution_id=sede))
        users = [biometric.user for biometric in queryset]

        if options['dry_run']:
            self.stdout.write(f'Dry run: {len(users)} registro(s) biométrico(s) se eliminarían. No se borró nada.')
            return

        for user in users:
            revoke_biometrics(user, source=AuditLog.Source.SYSTEM, reason='school_cycle_end')
        self.stdout.write(self.style.SUCCESS(f'{len(users)} registro(s) biométrico(s) eliminados.'))
