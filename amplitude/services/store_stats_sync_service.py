import logging
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

from django.utils import timezone

from amplitude.models import StoreDailyStat
from utils.appstore_client import (
    FIRST_TIME_DOWNLOAD_TYPES,
    REDOWNLOAD_TYPES,
    AppStoreConnectClient,
)

logger = logging.getLogger(__name__)

RECENT_DAYS = 14
APP_STORE_DELETION_REPORT = 'App Store Installation and Deletion Standard'


def _to_int(value: Any) -> int:
    try:
        return int(str(value).strip() or 0)
    except ValueError:
        return 0


def _days(since: date, until: date) -> Iterable[date]:
    current = since
    while current <= until:
        yield current
        current += timedelta(days=1)


class StoreStatsSyncService:
    """Copies downloads and deletions from the app stores' reports into StoreDailyStat.

    App Store: first-time downloads and redownloads come from the daily sales report, deletions from the
    analytics report «Installation and Deletion». Deletions are counted only for users who share usage data with
    Apple, so they are a subset of all deletions.
    """

    def __init__(self, app_store_client: Optional[AppStoreConnectClient] = None) -> None:
        self.app_store_client = app_store_client or AppStoreConnectClient()

    def sync_recent(self) -> Dict[str, Any]:
        today = timezone.localdate()
        return {'app_store': self.sync_app_store(today - timedelta(days=RECENT_DAYS - 1), today)}

    def sync_app_store(self, since: date, until: date) -> Dict[str, Any]:
        client = self.app_store_client
        if not client.configured:
            return {'status': 'skipped', 'reason': 'not_configured'}

        result: Dict[str, Any] = {'status': 'ok'}
        errors: List[str] = []
        for name, step in (('sales', self._sync_app_store_sales), ('deletions', self._sync_app_store_deletions)):
            try:
                result[name] = step(since, until)
            except Exception as exc:  # one failing report must not block the other
                logger.exception('app_store_%s_sync_failed', name)
                errors.append(f'{name}: {exc}')
        if errors:
            result['status'] = 'error'
            result['errors'] = errors
        logger.info('app_store_sync_done result=%s', result)
        return result

    def _sync_app_store_sales(self, since: date, until: date) -> Dict[str, int]:
        client = self.app_store_client
        saved = unpublished = 0
        for day in _days(since, until):
            rows = client.sales_report(day)
            if rows is None:
                unpublished += 1
                continue
            first_time = redownloads = 0
            for row in rows:
                if row.get('Apple Identifier') != client.app_id:
                    continue
                units = _to_int(row.get('Units'))
                kind = row.get('Product Type Identifier', '')
                if kind in FIRST_TIME_DOWNLOAD_TYPES:
                    first_time += units
                elif kind in REDOWNLOAD_TYPES:
                    redownloads += units
            StoreDailyStat.objects.update_or_create(
                store=StoreDailyStat.Store.APP_STORE,
                date=day,
                defaults={'downloads': first_time, 'redownloads': redownloads},
            )
            saved += 1
        return {'days_saved': saved, 'days_unpublished': unpublished}

    def _sync_app_store_deletions(self, since: date, until: date) -> Dict[str, Any]:
        """Each daily analytics instance also repeats the previous few days with late corrections.

        The newest instance that mentions a day holds its latest figure, so instances are read newest first and
        every day is taken once; adding instances together would count the same deletion several times.
        """
        client = self.app_store_client
        request_id = client.ongoing_analytics_request_id()
        if request_id is None:
            return {'status': 'no_analytics_request'}
        report_id = client.analytics_report_id(request_id, APP_STORE_DELETION_REPORT)
        if report_id is None:
            return {'status': 'no_deletion_report'}

        deletions: Dict[date, int] = {}
        instances_read = 0
        for instance in client.daily_instances(report_id):
            if instance['processing_date'] < since:
                continue
            instances_read += 1
            per_day: Dict[date, int] = defaultdict(int)
            for row in client.instance_rows(instance['id']):
                try:
                    day = date.fromisoformat(row.get('Date', ''))
                except ValueError:
                    continue
                if row.get('Event') == 'Delete':
                    per_day[day] += _to_int(row.get('Counts'))
                else:
                    per_day.setdefault(day, 0)
            for day, count in per_day.items():
                deletions.setdefault(day, count)

        saved = 0
        for day, count in deletions.items():
            if not since <= day <= until:
                continue
            StoreDailyStat.objects.update_or_create(
                store=StoreDailyStat.Store.APP_STORE,
                date=day,
                defaults={'deletions': count},
            )
            saved += 1
        return {'status': 'ok', 'instances_read': instances_read, 'days_saved': saved}
