from datetime import datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from amplitude.services.store_stats_sync_service import RECENT_DAYS, StoreStatsSyncService


class Command(BaseCommand):
    help = 'Загрузить скачивания и удаления приложения из магазинов (по умолчанию за последние %d дней)' % RECENT_DAYS

    def add_arguments(self, parser):
        parser.add_argument('--since', help='С какой даты загружать, YYYY-MM-DD (по умолчанию %d дней назад)' % RECENT_DAYS)
        parser.add_argument('--until', help='По какую дату, YYYY-MM-DD (по умолчанию сегодня)')
        parser.add_argument(
            '--store',
            choices=('all', 'app_store', 'google_play'),
            default='all',
            help='Какой магазин загружать (по умолчанию оба)',
        )

    @staticmethod
    def _parse(value):
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError as exc:
            raise CommandError(f'Неверный формат даты: {exc}') from exc

    def handle(self, *args, **options):
        today = timezone.localdate()
        until = self._parse(options['until']) if options['until'] else today
        since = self._parse(options['since']) if options['since'] else until - timedelta(days=RECENT_DAYS - 1)
        if since > until:
            raise CommandError('--since не может быть позже --until')

        service = StoreStatsSyncService()
        steps = {'app_store': ('App Store', service.sync_app_store), 'google_play': ('Google Play', service.sync_google_play)}
        for store, (title, sync) in steps.items():
            if options['store'] in ('all', store):
                result = sync(since, until)
                self.stdout.write(self.style.SUCCESS(f'{title} за {since}..{until}: {result}'))
