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
from utils.google_play_client import GooglePlayError, GooglePlayReportsClient

logger = logging.getLogger(__name__)

RECENT_DAYS = 14
APP_STORE_DELETION_REPORT = 'App Store Installation and Deletion Standard'
# Columns of the Google Play «installs / overview» report that the site shows.
GOOGLE_PLAY_DOWNLOADS_COLUMN = 'Daily Device Installs'
GOOGLE_PLAY_DELETIONS_COLUMN = 'Daily User Uninstalls'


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


def _months(since: date, until: date) -> Iterable[date]:
    """First days of the calendar months that touch [since, until]."""
    current = since.replace(day=1)
    while current <= until:
        yield current
        current = (current + timedelta(days=32)).replace(day=1)


class StoreStatsSyncService:
    """Copies downloads and deletions from the app stores' reports into StoreDailyStat.

    App Store: first-time downloads and redownloads come from the daily sales report, deletions from the
    analytics report «Installation and Deletion». Deletions are counted only for users who share usage data with
    Apple, so they are a subset of all deletions.

    Google Play: both figures come from the monthly «installs» statistics file — devices that installed the app on
    the day, and users who uninstalled it. Google has no separate figure for redownloads.
    """

    def __init__(
        self,
        app_store_client: Optional[AppStoreConnectClient] = None,
        google_play_client: Optional[GooglePlayReportsClient] = None,
    ) -> None:
        self.app_store_client = app_store_client or AppStoreConnectClient()
        self.google_play_client = google_play_client or GooglePlayReportsClient()

    def sync_recent(self) -> Dict[str, Any]:
        today = timezone.localdate()
        since = today - timedelta(days=RECENT_DAYS - 1)
        return {
            'app_store': self.sync_app_store(since, today),
            'google_play': self.sync_google_play(since, today),
        }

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

    def sync_google_play(self, since: date, until: date) -> Dict[str, Any]:
        client = self.google_play_client
        if not client.configured:
            return {'status': 'skipped', 'reason': 'not_configured'}

        try:
            result: Dict[str, Any] = {'status': 'ok', **self._sync_google_play_installs(since, until)}
        except Exception as exc:
            logger.exception('google_play_sync_failed')
            return {'status': 'error', 'errors': [f'installs: {exc}']}
        logger.info('google_play_sync_done result=%s', result)
        return result

    def _sync_google_play_installs(self, since: date, until: date) -> Dict[str, int]:
        client = self.google_play_client
        saved = months_missing = 0
        for month in _months(since, until):
            rows = client.installs_rows(month)
            if rows is None:
                months_missing += 1
                continue
            if rows and not {GOOGLE_PLAY_DOWNLOADS_COLUMN, GOOGLE_PLAY_DELETIONS_COLUMN} <= set(rows[0]):
                # Google changed the file layout: saving zeros here would silently wipe good numbers.
                raise GooglePlayError(f'installs_report_columns_changed: {sorted(rows[0])}')
            for row in rows:
                if row.get('Package name') != client.package_name:
                    continue
                try:
                    day = date.fromisoformat(row.get('Date', ''))
                except ValueError:
                    continue
                if not since <= day <= until:
                    continue
                StoreDailyStat.objects.update_or_create(
                    store=StoreDailyStat.Store.GOOGLE_PLAY,
                    date=day,
                    defaults={
                        'downloads': _to_int(row.get(GOOGLE_PLAY_DOWNLOADS_COLUMN)),
                        'deletions': _to_int(row.get(GOOGLE_PLAY_DELETIONS_COLUMN)),
                    },
                )
                saved += 1
        return {'days_saved': saved, 'months_without_file': months_missing}
