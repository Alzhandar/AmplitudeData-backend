import logging
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from django.utils import timezone

from amplitude.models import StoreDailyStat
from utils.appstore_client import FIRST_TIME_DOWNLOAD_TYPES, AppStoreConnectClient
from utils.google_play_client import GooglePlayError, GooglePlayReportsClient

logger = logging.getLogger(__name__)

RECENT_DAYS = 14
APP_STORE_DELETION_REPORT = 'App Store Installation and Deletion Standard'
APP_STORE_DOWNLOADS_REPORT = 'App Downloads Standard'
# «Download Type» values of the downloads report that the App Store Connect console shows as first-time downloads and
# redownloads. Restores, updates and auto-updates are other types and are not downloads of the app.
FIRST_TIME_DOWNLOAD = 'First-time download'
REDOWNLOAD = 'Redownload'
# Columns of the Google Play «installs / overview» report that the site shows.
GOOGLE_PLAY_DOWNLOADS_COLUMN = 'Daily Device Installs'
GOOGLE_PLAY_DELETIONS_COLUMN = 'Daily User Uninstalls'


def _to_int(value: Any) -> int:
    try:
        return int(float(str(value).strip() or 0))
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

    App Store: first-time downloads and redownloads come from the analytics report «App Downloads», deletions from
    the analytics report «Installation and Deletion»: the same figures as in the App Store Connect console. The sales
    report is only a stand-in for the first-time downloads of days the analytics reports have not covered, because it
    cannot tell redownloads from restores. Deletions are counted only for users who share usage data with Apple, so
    they are a subset of all deletions.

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
        # Analytics first: the sales report then knows which days it must not overwrite.
        steps = (
            ('downloads', self._sync_app_store_downloads),
            ('sales', self._sync_app_store_sales),
            ('deletions', self._sync_app_store_deletions),
        )
        for name, step in steps:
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
        saved = unpublished = covered = 0
        for day in _days(since, until):
            rows = client.sales_report(day)
            if rows is None:
                unpublished += 1
                continue
            first_time = sum(
                _to_int(row.get('Units'))
                for row in rows
                if row.get('Apple Identifier') == client.app_id and row.get('Product Type Identifier') in FIRST_TIME_DOWNLOAD_TYPES
            )
            stat, _ = StoreDailyStat.objects.get_or_create(store=StoreDailyStat.Store.APP_STORE, date=day)
            if stat.redownloads is not None:
                # The analytics report has this day (it always saves redownloads, zero included): its figure stays.
                covered += 1
                continue
            stat.downloads = first_time
            stat.save(update_fields=['downloads', 'updated_at'])
            saved += 1
        return {'days_saved': saved, 'days_unpublished': unpublished, 'days_left_to_analytics': covered}

    def _analytics_days(
        self,
        report_name: str,
        since: date,
        new_figures: Callable[[], Dict[str, int]],
        add_row: Callable[[Dict[str, int], Dict[str, str]], None],
    ) -> Tuple[Optional[Dict[str, Any]], Dict[date, Dict[str, int]], int]:
        """Figures per day of an analytics report: (problem or None, {day: figures}, instances read).

        Each daily instance also repeats the previous few days with late corrections, and a snapshot of the history
        holds old days again. The newest instance that mentions a day holds its latest figure, so the instances of
        every running request are read newest first and each day is taken once; adding instances together would
        count the same event several times.
        """
        client = self.app_store_client
        request_ids = client.analytics_request_ids()
        if not request_ids:
            return {'status': 'no_analytics_request'}, {}, 0

        instances: List[Dict[str, Any]] = []
        for request_id in request_ids:
            report_id = client.analytics_report_id(request_id, report_name)
            if report_id is not None:
                instances.extend(client.daily_instances(report_id))
        if not instances:
            return {'status': 'no_report_data', 'report': report_name}, {}, 0

        days: Dict[date, Dict[str, int]] = {}
        instances_read = 0
        for instance in sorted(instances, key=lambda item: item['processing_date'], reverse=True):
            if instance['processing_date'] < since:
                continue
            instances_read += 1
            per_day: Dict[date, Dict[str, int]] = {}
            for row in client.instance_rows(instance['id']):
                try:
                    day = date.fromisoformat(row.get('Date', ''))
                except ValueError:
                    continue
                add_row(per_day.setdefault(day, new_figures()), row)
            for day, figures in per_day.items():
                days.setdefault(day, figures)
        return None, days, instances_read

    def _sync_app_store_downloads(self, since: date, until: date) -> Dict[str, Any]:
        """First-time downloads and redownloads as the App Store Connect console shows them (restores are not counted)."""
        app_id = self.app_store_client.app_id

        def add_row(figures: Dict[str, int], row: Dict[str, str]) -> None:
            if row.get('App Apple Identifier') not in (None, '', app_id):
                return
            kind = row.get('Download Type')
            if kind == FIRST_TIME_DOWNLOAD:
                figures['downloads'] += _to_int(row.get('Counts'))
            elif kind == REDOWNLOAD:
                figures['redownloads'] += _to_int(row.get('Counts'))

        problem, days, instances_read = self._analytics_days(
            APP_STORE_DOWNLOADS_REPORT, since, lambda: {'downloads': 0, 'redownloads': 0}, add_row,
        )
        if problem is not None:
            return problem
        saved = 0
        for day, figures in days.items():
            if not since <= day <= until:
                continue
            StoreDailyStat.objects.update_or_create(
                store=StoreDailyStat.Store.APP_STORE,
                date=day,
                defaults={'downloads': figures['downloads'], 'redownloads': figures['redownloads']},
            )
            saved += 1
        return {'status': 'ok', 'instances_read': instances_read, 'days_saved': saved}

    def _sync_app_store_deletions(self, since: date, until: date) -> Dict[str, Any]:
        def add_row(figures: Dict[str, int], row: Dict[str, str]) -> None:
            if row.get('Event') == 'Delete':
                figures['deletions'] += _to_int(row.get('Counts'))

        problem, days, instances_read = self._analytics_days(
            APP_STORE_DELETION_REPORT, since, lambda: {'deletions': 0}, add_row,
        )
        if problem is not None:
            return problem
        saved = 0
        for day, figures in days.items():
            if not since <= day <= until:
                continue
            StoreDailyStat.objects.update_or_create(
                store=StoreDailyStat.Store.APP_STORE,
                date=day,
                defaults={'deletions': figures['deletions']},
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
