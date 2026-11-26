from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from amplitude.services.phone_activity_sync_service import PhoneActivitySyncService


def parse_date(value: str):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError as exc:
        raise CommandError(f'Неверный формат даты: {exc}') from exc


class Command(BaseCommand):
    help = (
        'Загрузить из Amplitude последний день активности по каждому номеру. '
        'Без параметров докачивает новое; с --since загружает историю за дни (можно повторять, курсор не меняется).'
    )

    def add_arguments(self, parser):
        parser.add_argument('--since', help='Первый день истории, YYYY-MM-DD (например 2025-09-22)')
        parser.add_argument('--until', help='Последний день, YYYY-MM-DD (по умолчанию сегодня)')

    def handle(self, *args, **options):
        service = PhoneActivitySyncService()
        if not options['since']:
            self.stdout.write(self.style.SUCCESS(f'Готово: {service.sync_recent()}'))
            return

        since = parse_date(options['since'])
        until = parse_date(options['until']) if options['until'] else timezone.localdate()
        if since > until:
            raise CommandError('--since должна быть <= --until')

        def show(chunk: dict) -> None:
            self.stdout.write(f"{chunk['from'][:13]} .. {chunk['to'][:13]} UTC: событий {chunk['events']}, номеров {chunk['phones']}")

        result = service.sync_range(since, until, progress=show)
        self.stdout.write(self.style.SUCCESS(f'Готово: событий {result["events"]}'))
