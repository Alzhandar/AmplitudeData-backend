import logging
from datetime import date
from typing import Any, Dict, List, Optional

from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from amplitude.models import MobileRegistration
from utils.mobile_client import MobileClient
from utils.phone_utils import normalize_phone_number

logger = logging.getLogger(__name__)

REPORT_START_DATE = date(2025, 9, 22)
PAGE_SIZE = 5000
MAX_PAGES = 500
SAVED_FIELDS = ['phone_normalized', 'country', 'registered_at', 'registered_date', 'registration_device_id']


def country_of(phone: str) -> str:
    if phone.startswith('998'):
        return MobileRegistration.Country.UZ
    if phone.startswith('7'):
        return MobileRegistration.Country.KZ
    return MobileRegistration.Country.OTHER


class MobileRegistrationSyncService:
    """Copies registrations from the mobile app backend.

    A normal run fetches only ids above the saved maximum; refresh=True re-reads everything and updates saved rows.
    """

    def __init__(self, mobile_client: Optional[MobileClient] = None) -> None:
        self.mobile_client = mobile_client or MobileClient()

    def sync(self, since: Optional[date] = None, until: Optional[date] = None, refresh: bool = False) -> Dict[str, Any]:
        start_date = since or REPORT_START_DATE
        end_date = until or timezone.localdate()
        after_id = 0 if refresh else MobileRegistration.objects.aggregate(last=Max('mobile_user_id'))['last'] or 0

        fetched = created = pages = 0
        while pages < MAX_PAGES:
            page = self.mobile_client.list_registrations(
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                after_id=after_id,
                limit=PAGE_SIZE,
            )
            pages += 1
            items = page.get('results') or []
            fetched += len(items)
            rows = self._to_models(items)
            if rows:
                before = MobileRegistration.objects.count()
                MobileRegistration.objects.bulk_create(
                    rows,
                    batch_size=2000,
                    update_conflicts=True,
                    unique_fields=['mobile_user_id'],
                    update_fields=SAVED_FIELDS,
                )
                created += MobileRegistration.objects.count() - before

            next_after_id = page.get('next_after_id')
            if next_after_id is None:
                break
            if int(next_after_id) <= after_id:
                raise ValueError(f'invalid_upstream_payload: next_after_id {next_after_id} does not advance past {after_id}')
            after_id = int(next_after_id)
        else:
            logger.warning('mobile_registrations_sync_page_limit_reached pages=%s', pages)

        result = {'fetched': fetched, 'created': created, 'pages': pages, 'last_mobile_user_id': after_id}
        logger.info('mobile_registrations_sync_done fetched=%s created=%s pages=%s', fetched, created, pages)
        return result

    @staticmethod
    def _to_models(items: List[Dict[str, Any]]) -> List[MobileRegistration]:
        rows = []
        for item in items:
            registered_at = parse_datetime(str(item.get('created_at') or ''))
            if registered_at is None or item.get('id') is None:
                continue
            if timezone.is_naive(registered_at):
                registered_at = timezone.make_aware(registered_at, timezone.get_current_timezone())

            raw_phone = str(item.get('phone_number') or '')
            phone = normalize_phone_number(raw_phone) or ''.join(ch for ch in raw_phone if ch.isdigit())
            rows.append(MobileRegistration(
                mobile_user_id=int(item['id']),
                phone_normalized=phone,
                country=country_of(phone),
                registered_at=registered_at,
                registered_date=timezone.localtime(registered_at).date(),
                registration_device_id=str(item.get('registration_device_id') or '').strip(),
            ))
        return rows
