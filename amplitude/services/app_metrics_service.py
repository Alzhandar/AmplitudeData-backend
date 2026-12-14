import calendar
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import partial
from typing import Any, Dict, List, Optional, Set, Tuple

from django.core.cache import cache
from django.db.models import Max, Min, Q
from django.utils import timezone

from amplitude.models import MobileRegistration, PhoneActivity, PhoneActivityCursor, StoreDailyStat
from amplitude.services.mobile_registration_sync_service import REPORT_START_DATE
from utils.avatariya_client import AvatariyaClient

GROUP_BY_CHOICES = ('day', 'week', 'month')
COUNTRIES = ('kz', 'uz')
STORES = (StoreDailyStat.Store.APP_STORE.value, StoreDailyStat.Store.GOOGLE_PLAY.value)
# Country of the store the app was downloaded from; «all» is every country, the store consoles' own figures.
STORE_COUNTRIES = tuple(StoreDailyStat.Country.values)
CACHE_SECONDS = 10 * 60
STAFF_DEVICE_LIMIT = 5
VISIT_COHORT_CACHE_SECONDS = 60 * 60
VISIT_COHORT_SCOPES = ('kz', 'uz', 'all')
# The money of a cohort cell is in tenge for Kazakhstan and for both countries together and in sums for Uzbekistan.
VISIT_COHORT_CURRENCY = {'kz': 'KZT', 'uz': 'UZS', 'all': 'KZT'}
VISIT_COHORT_SEGMENTS = (
    'new', 'bonus', 'coupon', 'app', 'all_guests', 'bonus_all', 'coupon_all', 'app_all', 'coupon_used', 'coupon_used_all',
)
COUPON_ROW_METRICS = ('issued', 'used')
COUPON_SALE_METRICS = ('issued', 'used', 'used_from_issued', 'active', 'expired', 'used_undated')
UUID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def period_start(day: date, group_by: str) -> date:
    if group_by == 'day':
        return day
    return day - timedelta(days=day.weekday()) if group_by == 'week' else day.replace(day=1)


def period_end(start: date, group_by: str) -> date:
    if group_by == 'day':
        return start
    if group_by == 'week':
        return start + timedelta(days=6)
    return start.replace(day=calendar.monthrange(start.year, start.month)[1])


def iter_periods(group_by: str, first_day: date, last_day: date) -> List[Tuple[date, date]]:
    """Consecutive (start, end) periods from the one containing first_day to the one containing last_day."""
    periods = []
    current = period_start(first_day, group_by)
    last = period_start(last_day, group_by)
    while current <= last:
        end = period_end(current, group_by)
        periods.append((current, end))
        current = end + timedelta(days=1)
    return periods


class _RegistrationCell:
    __slots__ = ('total', 'excluded', 'returned', 'staff_devices')

    def __init__(self) -> None:
        self.total = self.excluded = self.returned = 0
        self.staff_devices: Set[str] = set()

    def as_dict(self) -> Dict[str, int]:
        return {
            'registrations': self.total,
            'excluded': self.excluded,
            'excluded_devices': len(self.staff_devices),
            'valid': self.total - self.excluded,
            'returned': self.returned,
        }


def _total_downloads(stat: StoreDailyStat) -> Optional[int]:
    """First-time plus repeat downloads of one day, the way the store's own console adds them up.

    App Store: only for days the analytics report covers (its redownloads are known). Google Play has no repeat
    figure, so its total is the installs.
    """
    if stat.downloads is None:
        return None
    if stat.store == StoreDailyStat.Store.GOOGLE_PLAY:
        return stat.downloads
    return None if stat.redownloads is None else stat.downloads + stat.redownloads


class _StoreCell:
    """Sums of the store figures of one period; a figure stays None while no day of the period has it."""

    __slots__ = ('downloads', 'redownloads', 'total', 'deletions')

    def __init__(self) -> None:
        self.downloads = self.redownloads = self.total = self.deletions = None

    def add(self, stat: StoreDailyStat) -> None:
        figures = {
            'downloads': stat.downloads,
            'redownloads': stat.redownloads,
            'total': _total_downloads(stat),
            'deletions': stat.deletions,
        }
        for name, value in figures.items():
            if value is not None:
                setattr(self, name, (getattr(self, name) or 0) + value)

    def as_dict(self) -> Dict[str, Optional[int]]:
        return {name: getattr(self, name) for name in self.__slots__}


class AppMetricsService:
    """Mobile app metrics for the analytics page: registrations and ticket sales per day, week or month."""

    def __init__(self, avatariya_client: Optional[AvatariyaClient] = None) -> None:
        self.avatariya_client = avatariya_client or AvatariyaClient()

    def registrations(
        self, group_by: str, refresh: bool = False, start_date: Optional[date] = None, end_date: Optional[date] = None
    ) -> Dict[str, Any]:
        return self._cached('registrations', group_by, refresh, start_date, end_date, self._build_registrations)

    def tickets(
        self, group_by: str, refresh: bool = False, start_date: Optional[date] = None, end_date: Optional[date] = None
    ) -> Dict[str, Any]:
        return self._cached('tickets', group_by, refresh, start_date, end_date, self._build_tickets)

    def coupons(
        self, group_by: str, refresh: bool = False, start_date: Optional[date] = None, end_date: Optional[date] = None
    ) -> Dict[str, Any]:
        return self._cached('coupons', group_by, refresh, start_date, end_date, self._build_coupons)

    def store_stats(
        self,
        group_by: str,
        refresh: bool = False,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        country: str = StoreDailyStat.Country.ALL.value,
    ) -> Dict[str, Any]:
        if country not in STORE_COUNTRIES:
            raise ValueError(f'country must be one of {STORE_COUNTRIES}')
        return self._cached(
            f'store_stats:{country}', group_by, refresh, start_date, end_date, partial(self._build_store_stats, country=country),
        )

    def visit_cohorts(self, refresh: bool = False, segment: str = 'new') -> Dict[str, Any]:
        """Guests by the month of their first visit and how fast they came back (cumulative and by interval).

        segment 'new' is new guests and their second visit; segment 'bonus' is guests who spend bonuses
        (the first visit with a bonus write-off starts the cohort, the next one is the return); segment 'coupon'
        is guests who were issued a coupon (the first issue starts the cohort, the next day in the park is the return);
        segment 'coupon_used' is the same guests, but the return is the first use of a coupon (the day of the issue counts);
        segment 'app' is guests who come through the mobile app (the app flag and bonuses credited that day);
        segment 'all_guests' is every guest with a visit, new or not (the month of his first visit since January 2026,
        the next visit day is the return); segments 'bonus_all', 'coupon_all', 'coupon_used_all' and 'app_all' are
        the bonus, coupon, coupon-use and app cohorts for all guests, new or not (whoever did it before 2026 is counted
        by his first such day of 2026).
        The cohorts start in January 2026 and do not depend on the page period. Counting visits of the whole
        history takes a while, so each result is kept for an hour.
        Every cell also carries `spend`: the money and the bonuses the guests of the cell spent after their first day
        (None when BigData is older and does not send it); `currency` names the money of each scope.
        """
        if segment not in VISIT_COHORT_SEGMENTS:
            raise ValueError(f'segment must be one of {VISIT_COHORT_SEGMENTS}')
        key = 'app_metrics:visit_cohorts' if segment == 'new' else f'app_metrics:visit_cohorts:{segment}'
        if not refresh:
            cached = cache.get(key)
            if cached is not None:
                result = dict(cached)
                result['cached'] = True
                return result
        payload = self._build_visit_cohorts(segment)
        cache.set(key, payload, VISIT_COHORT_CACHE_SECONDS)
        return payload

    @staticmethod
    def _count(value: Any) -> Optional[int]:
        return None if value is None else int(value)

    @staticmethod
    def _spent(value: Any) -> Optional[Dict[str, int]]:
        if not isinstance(value, dict):
            return None
        return {'money': int(value.get('money') or 0), 'bonus': int(value.get('bonus') or 0)}

    @classmethod
    def _visit_cohort_spend(cls, spend: Any, days: List[int], bucket_keys: List[str]) -> Optional[Dict[str, Any]]:
        """What the guests of each cell spent. None when BigData is older and does not send it (the page then hides it).

        A cumulative cell that is empty stays empty; an interval cell without a figure is zero.
        """
        if not isinstance(spend, dict):
            return None
        cumulative = spend.get('cumulative') or {}
        intervals = spend.get('intervals') or {}
        return {
            'cumulative': {str(day): cls._spent(cumulative.get(str(day))) for day in days},
            'intervals': {
                key: cls._spent(intervals.get(key)) or {'money': 0, 'bonus': 0} for key in bucket_keys if key != 'not_returned'
            },
        }

    @classmethod
    def _visit_cohort(cls, item: Dict[str, Any], days: List[int], bucket_keys: List[str]) -> Dict[str, Any]:
        cumulative = item.get('cumulative') or {}
        intervals = item.get('intervals') or {}
        return {
            'month': item['month'],
            'in_progress': bool(item.get('in_progress')),
            'users': int(item.get('users') or 0),
            'returned': int(item.get('returned') or 0),
            'cumulative': {str(day): cls._count(cumulative.get(str(day))) for day in days},
            'intervals': {key: int(intervals.get(key) or 0) for key in bucket_keys},
            'spend': cls._visit_cohort_spend(item.get('spend'), days, bucket_keys),
        }

    def _build_visit_cohorts(self, segment: str) -> Dict[str, Any]:
        upstream = self.avatariya_client.get_visit_cohorts(segment)
        # An older BigData ignores the segment and answers with the new-guest table: never show it as another one.
        if (upstream.get('segment') or 'new') != segment:
            raise ValueError(f'BigData does not serve the "{segment}" visit cohorts yet')
        days = [int(day) for day in upstream.get('cumulative_days') or []]
        buckets = [{'key': item['key'], 'label': item.get('label') or item['key']} for item in upstream.get('buckets') or []]
        bucket_keys = [item['key'] for item in buckets] + ['not_returned']
        computed_at = timezone.localtime(timezone.now()).isoformat()
        payload = {
            'segment': segment,
            'start_date': upstream.get('start_date'),
            'cumulative_days': days,
            'buckets': buckets,
            'currency': {scope: (upstream.get('currency') or {}).get(scope) or VISIT_COHORT_CURRENCY[scope] for scope in VISIT_COHORT_SCOPES},
            **{
                scope: [self._visit_cohort(item, days, bucket_keys) for item in upstream.get(scope) or []]
                for scope in VISIT_COHORT_SCOPES
            },
            'generated_at': upstream.get('generated_at') or computed_at,
            'computed_at': computed_at,
            'cached_at': computed_at,
            'cached': False,
            'scope_country': 'kz_uz',
        }
        return payload

    @staticmethod
    def _range(start_date: Optional[date], end_date: Optional[date]) -> Tuple[date, date]:
        today = timezone.localdate()
        return max(start_date or REPORT_START_DATE, REPORT_START_DATE), min(end_date or today, today)

    @classmethod
    def _cached(cls, name: str, group_by: str, refresh: bool, start_date, end_date, build) -> Dict[str, Any]:
        if group_by not in GROUP_BY_CHOICES:
            raise ValueError(f'group_by must be one of {GROUP_BY_CHOICES}')
        start, end = cls._range(start_date, end_date)
        key = f'app_metrics:{name}:{group_by}:{start.isoformat()}:{end.isoformat()}'
        if not refresh:
            cached = cache.get(key)
            if cached is not None:
                result = dict(cached)
                result['cached'] = True
                return result
        payload = dict(build(group_by, start, end))
        computed_at = payload.get('generated_at') or timezone.localtime(timezone.now()).isoformat()
        payload.update(
            {
                'generated_at': computed_at,
                'computed_at': computed_at,
                'cached_at': computed_at,
                'cached': False,
                'scope_country': 'kz_uz',
            }
        )
        cache.set(key, payload, CACHE_SECONDS)
        return payload

    @staticmethod
    def _period_row(start: date, end: date, range_start: date, range_end: date, today: date) -> Dict[str, Any]:
        return {
            'period_start': start.isoformat(),
            'period_end': end.isoformat(),
            'in_progress': end >= today,
            'partial': start < range_start or (end > range_end and range_end < today),
        }

    def _build_registrations(self, group_by: str, start: date, end: date) -> Dict[str, Any]:
        today = timezone.localdate()
        registrations = list(
            MobileRegistration.objects.filter(registered_date__gte=REPORT_START_DATE).values_list(
                'phone_normalized', 'registered_date', 'country', 'registration_device_id',
            )
        )
        staff_weeks = self._staff_device_weeks(registrations)
        last_active = dict(PhoneActivity.objects.values_list('phone_normalized', 'last_active_date'))

        cells: Dict[Tuple[date, str], _RegistrationCell] = defaultdict(_RegistrationCell)
        totals: Dict[str, _RegistrationCell] = {country: _RegistrationCell() for country in COUNTRIES}
        for phone, registered_date, country, device in registrations:
            if country not in ('KZ', 'UZ') or not start <= registered_date <= end:
                continue
            code = country.lower()
            targets = (cells[(period_start(registered_date, group_by), code)], totals[code])
            is_staff = (period_start(registered_date, 'week'), device) in staff_weeks
            returned = not is_staff and last_active.get(phone, date.min) > registered_date
            for cell in targets:
                cell.total += 1
                if is_staff:
                    cell.excluded += 1
                    cell.staff_devices.add(device)
                elif returned:
                    cell.returned += 1

        rows = []
        if start <= end:
            for period, period_finish in iter_periods(group_by, start, end):
                row = self._period_row(period, period_finish, start, end, today)
                for country in COUNTRIES:
                    row[country] = cells.get((period, country), _RegistrationCell()).as_dict()
                rows.append(row)

        return {
            'group_by': group_by,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'available_from': REPORT_START_DATE.isoformat(),
            'rows': rows,
            'totals': {country: totals[country].as_dict() for country in COUNTRIES},
            'registrations_synced_at': self._latest_sync_time(),
            'activity_through': self._activity_through(),
        }

    @staticmethod
    def _staff_device_weeks(registrations: List[tuple]) -> Set[Tuple[date, str]]:
        """(week start, device) pairs of iOS devices that registered STAFF_DEVICE_LIMIT or more accounts in one week."""
        per_week = Counter(
            (period_start(registered_date, 'week'), device)
            for _, registered_date, _, device in registrations
            if UUID_PATTERN.match(device)
        )
        return {key for key, count in per_week.items() if count >= STAFF_DEVICE_LIMIT}

    @staticmethod
    def _latest_sync_time() -> Optional[str]:
        latest = MobileRegistration.objects.aggregate(m=Max('synced_at'))['m']
        return timezone.localtime(latest).isoformat() if latest else None

    @staticmethod
    def _activity_through() -> Optional[str]:
        cursor = PhoneActivityCursor.objects.first()
        if cursor is None:
            return None
        return timezone.localtime(cursor.synced_through - timedelta(hours=1)).date().isoformat()

    def _build_store_stats(
        self, group_by: str, start: date, end: date, country: str = StoreDailyStat.Country.ALL.value,
    ) -> Dict[str, Any]:
        today = timezone.localdate()
        stats = StoreDailyStat.objects.filter(country=country)
        cells: Dict[Tuple[date, str], _StoreCell] = defaultdict(_StoreCell)
        totals: Dict[str, _StoreCell] = {store: _StoreCell() for store in STORES}
        if start <= end:
            for stat in stats.filter(store__in=STORES, date__gte=start, date__lte=end):
                cells[(period_start(stat.date, group_by), stat.store)].add(stat)
                totals[stat.store].add(stat)

        rows = []
        if start <= end:
            for period, period_finish in iter_periods(group_by, start, end):
                row = self._period_row(period, period_finish, start, end, today)
                for store in STORES:
                    row[store] = cells.get((period, store), _StoreCell()).as_dict()
                rows.append(row)

        coverage = {}
        for store in STORES:
            # A day has a total when the store reports the parts of it (see _total_downloads).
            has_total = Q(downloads__isnull=False)
            if store == StoreDailyStat.Store.APP_STORE:
                has_total &= Q(redownloads__isnull=False)
            found = stats.filter(store=store).aggregate(
                downloads_from=Min('date', filter=Q(downloads__isnull=False)),
                downloads_through=Max('date', filter=Q(downloads__isnull=False)),
                total_from=Min('date', filter=has_total),
                total_through=Max('date', filter=has_total),
                deletions_from=Min('date', filter=Q(deletions__isnull=False)),
                deletions_through=Max('date', filter=Q(deletions__isnull=False)),
            )
            coverage[store] = {key: value.isoformat() if value else None for key, value in found.items()}
        synced = stats.filter(store__in=STORES).aggregate(m=Max('updated_at'))['m']

        return {
            'group_by': group_by,
            'country': country,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'rows': rows,
            'totals': {store: totals[store].as_dict() for store in STORES},
            'coverage': coverage,
            'stores_synced_at': timezone.localtime(synced).isoformat() if synced else None,
        }

    def _build_tickets(self, group_by: str, start: date, end: date) -> Dict[str, Any]:
        today = timezone.localdate()
        empty = {'buyers': 0, 'tickets': 0, 'money': 0.0}
        if start > end:
            return self._tickets_payload(group_by, start, end, [], {c: dict(empty) for c in COUNTRIES}, {})

        upstream = self.avatariya_client.get_mobile_tickets_analytics(
            group_by=group_by, start_date=start.isoformat(), end_date=end.isoformat(),
        )

        by_period: Dict[str, Dict[str, Dict[str, Any]]] = {}
        currencies = {}
        totals = {}
        for country in COUNTRIES:
            block = upstream.get(country) or {}
            currencies[country] = block.get('currency') or ''
            country_rows = [
                {
                    'buyers': int(item.get('buyers') or 0),
                    'tickets': int(item.get('tickets') or 0),
                    'money': float(item.get('money') or 0),
                    'period_start': item['period_start'],
                }
                for item in block.get('rows') or []
            ]
            for item in country_rows:
                by_period.setdefault(item['period_start'], {})[country] = {k: item[k] for k in empty}
            totals[country] = self._tickets_total(block.get('totals'), country_rows)

        rows = []
        for period, period_finish in iter_periods(group_by, start, end):
            found = by_period.get(period.isoformat(), {})
            row = self._period_row(period, period_finish, start, end, today)
            for country in COUNTRIES:
                row[country] = found.get(country, dict(empty))
            rows.append(row)

        return self._tickets_payload(group_by, start, end, rows, totals, currencies)

    @staticmethod
    def _tickets_total(upstream_total: Optional[Dict[str, Any]], country_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        if upstream_total:
            return {
                'buyers': int(upstream_total.get('buyers') or 0),
                'tickets': int(upstream_total.get('tickets') or 0),
                'money': float(upstream_total.get('money') or 0),
            }
        return {
            'buyers': sum(item['buyers'] for item in country_rows),
            'tickets': sum(item['tickets'] for item in country_rows),
            'money': sum(item['money'] for item in country_rows),
        }

    @staticmethod
    def _tickets_payload(group_by, start, end, rows, totals, currencies) -> Dict[str, Any]:
        return {
            'group_by': group_by,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'available_from': REPORT_START_DATE.isoformat(),
            'rows': rows,
            'totals': totals,
            'currencies': {country: currencies.get(country, '') for country in COUNTRIES},
            'generated_at': timezone.localtime(timezone.now()).isoformat(),
        }

    def _build_coupons(self, group_by: str, start: date, end: date) -> Dict[str, Any]:
        today = timezone.localdate()
        upstream: Dict[str, Any] = {}
        if start <= end:
            upstream = self.avatariya_client.get_coupon_analytics(
                group_by=group_by, start_date=start.isoformat(), end_date=end.isoformat(),
            )

        groups = [
            {'key': item['key'], 'label': item.get('label') or item['key'], 'default_on': bool(item.get('default_on', True))}
            for item in upstream.get('groups') or []
        ]
        sales = [
            {'id': int(item['id']), 'group': item['group'], 'name': item.get('name') or str(item['id'])}
            for item in upstream.get('sales') or []
        ]

        by_period = {
            country: {item['period_start']: item.get('groups') or {} for item in (upstream.get(country) or {}).get('rows') or []}
            for country in COUNTRIES
        }
        rows = []
        if start <= end:
            for period, period_finish in iter_periods(group_by, start, end):
                row = self._period_row(period, period_finish, start, end, today)
                for country in COUNTRIES:
                    found = by_period[country].get(period.isoformat(), {})
                    row[country] = {
                        group['key']: {
                            metric: int((found.get(group['key']) or {}).get(metric) or 0) for metric in COUPON_ROW_METRICS
                        }
                        for group in groups
                    }
                rows.append(row)

        sale_stats = {
            country: {
                str(sale['id']): {
                    metric: int(((upstream.get(country) or {}).get('sales') or {}).get(str(sale['id']), {}).get(metric) or 0)
                    for metric in COUPON_SALE_METRICS
                }
                for sale in sales
            }
            for country in COUNTRIES
        }
        return {
            'group_by': group_by,
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'available_from': REPORT_START_DATE.isoformat(),
            'groups': groups,
            'sales': sales,
            'rows': rows,
            'sale_stats': sale_stats,
            'generated_at': timezone.localtime(timezone.now()).isoformat(),
        }
