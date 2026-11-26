from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from amplitude.services.mobile_registration_sync_service import MobileRegistrationSyncService


class Command(BaseCommand):
    help = 'Загрузить регистрации из бэка мобильного приложения (по умолчанию докачивает только новые)'

    def add_arguments(self, parser):
        parser.add_argument('--since', help='С какой даты загружать, YYYY-MM-DD (по умолчанию 2025-09-22)')
        parser.add_argument('--refresh', action='store_true', help='Перечитать все регистрации и обновить уже сохранённые')

    def handle(self, *args, **options):
        since = None
        if options['since']:
            try:
                since = datetime.strptime(options['since'], '%Y-%m-%d').date()
            except ValueError as exc:
                raise CommandError(f'Неверный формат даты: {exc}') from exc

        result = MobileRegistrationSyncService().sync(since=since, refresh=options['refresh'])
        self.stdout.write(self.style.SUCCESS(f'Готово: {result}'))
