import logging
import time
from datetime import date, datetime, timedelta, timezone as dt_timezone
from typing import Callable, Dict, Optional, Set, Tuple

import requests
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from amplitude.models import PhoneActivity, PhoneActivityCursor
from utils.amplitude_client import AmplitudeExportClient
from utils.phone_utils import normalize_phone_number

logger = logging.getLogger(__name__)

PHONE_KEYS = ('phone', 'phone_number', 'phoneNumber', 'msisdn', 'mobile', 'number')
HOUR = timedelta(hours=1)
CHUNK_HOURS = 24
OVERLAP = timedelta(hours=2)
EXPORT_TIMEOUT_SECONDS = 900
ATTEMPTS = 4
RETRY_SECONDS = 20
STORE_BATCH = 2000


def event_local_date(event: dict) -> Optional[date]:
    millis = event.get('time')
    if isinstance(millis, (int, float)):
        moment = datetime.fromtimestamp(millis / 1000, tz=dt_timezone.utc)
    else:
        moment = parse_datetime(str(event.get('event_time') or ''))
        if moment is None:
            return None
        if timezone.is_naive(moment):
            moment = moment.replace(tzinfo=dt_timezone.utc)
    return timezone.localtime(moment).date()


def event_phones(event: dict) -> Set[str]:
    properties = event.get('user_properties')
    phones = set()
    for container in (event, properties if isinstance(properties, dict) else {}):
        for key in PHONE_KEYS:
            value = container.get(key)
            if value not in (None, ''):
                phone = normalize_phone_number(value)
                if phone:
                    phones.add(phone)
    return phones


def floor_hour(moment: datetime) -> datetime:
    return moment.astimezone(dt_timezone.utc).replace(minute=0, second=0, microsecond=0)


class PhoneActivitySyncService:
    """Keeps the latest active day per phone from Amplitude events of any type.

    Phones come from user properties; event properties may hold other people's numbers.
    """

    def __init__(self, client: Optional[AmplitudeExportClient] = None) -> None:
        self.client = client or AmplitudeExportClient()

    def sync_recent(self) -> dict:
        """Loads what is new since the saved cursor (the last local day on the first run)."""
        now_hour = floor_hour(timezone.now())
        cursor = PhoneActivityCursor.objects.first()
        if cursor:
            start = cursor.synced_through - OVERLAP
        else:
            yesterday = timezone.localdate() - timedelta(days=1)
            start = floor_hour(timezone.make_aware(datetime.combine(yesterday, datetime.min.time())))
        return self._run(start, now_hour, move_cursor=True)

    def sync_range(
        self,
        start_date: date,
        end_date: date,
        progress: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        """Loads the local days start_date..end_date; does not touch the cursor, so it is safe to repeat."""
        current_tz = timezone.get_current_timezone()
        first = timezone.make_aware(datetime.combine(start_date, datetime.min.time()), current_tz)
        after_last = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), datetime.min.time()), current_tz)
        end = min(floor_hour(after_last) - HOUR, floor_hour(timezone.now()))
        return self._run(floor_hour(first), end, progress=progress)

    def _run(self, start: datetime, end: datetime, progress=None, move_cursor: bool = False) -> dict:
        events = phones = 0
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(hours=CHUNK_HOURS - 1), end)
            seen, chunk_events = self._load_chunk(chunk_start, chunk_end)
            with transaction.atomic():
                self._store(seen)
                if move_cursor:
                    self._move_cursor(chunk_end + HOUR)
            events += chunk_events
            phones += len(seen)
            if progress:
                progress({'from': chunk_start.isoformat(), 'to': chunk_end.isoformat(), 'events': chunk_events, 'phones': len(seen)})
            chunk_start = chunk_end + HOUR

        result = {'from': start.isoformat(), 'to': end.isoformat(), 'events': events, 'phones': phones}
        logger.info('phone_activity_sync_done from=%s to=%s events=%s phones=%s', result['from'], result['to'], events, phones)
        return result

    def _load_chunk(self, start: datetime, end: datetime) -> Tuple[Dict[str, date], int]:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                seen: Dict[str, date] = {}
                events = 0
                for event in self.client.fetch_events(start, end, timeout=EXPORT_TIMEOUT_SECONDS):
                    events += 1
                    self._collect(event, seen)
                return seen, events
            except requests.RequestException as exc:
                if getattr(exc.response, 'status_code', None) == 404:
                    return {}, 0
                if attempt == ATTEMPTS:
                    raise
                logger.warning('phone_activity_fetch_retry from=%s attempt=%s error=%s', start.isoformat(), attempt, exc)
                time.sleep(RETRY_SECONDS * attempt)
        return {}, 0

    @staticmethod
    def _collect(event: dict, seen: Dict[str, date]) -> None:
        day = event_local_date(event)
        if day is None:
            return
        for phone in event_phones(event):
            if day > seen.get(phone, date.min):
                seen[phone] = day

    @staticmethod
    def _store(seen: Dict[str, date]) -> None:
        phones = list(seen)
        for offset in range(0, len(phones), STORE_BATCH):
            batch = phones[offset:offset + STORE_BATCH]
            existing = {row.phone_normalized: row for row in PhoneActivity.objects.filter(phone_normalized__in=batch)}
            new_rows, changed_rows = [], []
            for phone in batch:
                row = existing.get(phone)
                if row is None:
                    new_rows.append(PhoneActivity(phone_normalized=phone, last_active_date=seen[phone]))
                elif seen[phone] > row.last_active_date:
                    row.last_active_date = seen[phone]
                    changed_rows.append(row)
            PhoneActivity.objects.bulk_create(new_rows, ignore_conflicts=True)
            PhoneActivity.objects.bulk_update(changed_rows, ['last_active_date'])

    @staticmethod
    def _move_cursor(value: datetime) -> None:
        cursor = PhoneActivityCursor.objects.first()
        if cursor is None:
            PhoneActivityCursor.objects.create(synced_through=value)
        elif value > cursor.synced_through:
            cursor.synced_through = value
            cursor.save(update_fields=['synced_through', 'updated_at'])
