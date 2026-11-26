import calendar
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

from amplitude.models import MobileRegistration, PhoneActivity, PhoneActivityCursor
from amplitude.services.mobile_registration_sync_service import REPORT_START_DATE
from utils.avatariya_client import AvatariyaClient

GROUP_BY_CHOICES = ('week', 'month')
COUNTRIES = ('kz', 'uz')
CACHE_SECONDS = 10 * 60
STAFF_DEVICE_LIMIT = 5
UUID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def period_start(day: date, group_by: str) -> date:
    return day - timedelta(days=day.weekday()) if group_by == 'week' else day.replace(day=1)


def period_end(start: date, group_by: str) -> date:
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


class AppMetricsService:
    """Mobile app metrics for the analytics page: registrations and ticket sales per week or month."""

    def __init__(self, avatariya_client: Optional[AvatariyaClient] = None) -> None:
        self.avatariya_client = avatariya_client or AvatariyaClient()

    def registrations(self, group_by: str, refresh: bool = False) -> Dict[str, Any]:
        return self._cached('registrations', group_by, refresh, self._build_registrations)

    def tickets(self, group_by: str, refresh: bool = False) -> Dict[str, Any]:
        return self._cached('tickets', group_by, refresh, self._build_tickets)

    @staticmethod
    def _cached(name: str, group_by: str, refresh: bool, build) -> Dict[str, Any]:
        if group_by not in GROUP_BY_CHOICES:
            raise ValueError(f'group_by must be one of {GROUP_BY_CHOICES}')
        key = f'app_metrics:{name}:{group_by}'
        if not refresh:
            cached = cache.get(key)
            if cached is not None:
                return cached
        payload = build(group_by)
        cache.set(key, payload, CACHE_SECONDS)
        return payload

    def _build_registrations(self, group_by: str) -> Dict[str, Any]:
        today = timezone.localdate()
        registrations = list(
            MobileRegistration.objects.filter(registered_date__gte=REPORT_START_DATE).values_list(
                'phone_normalized', 'registered_date', 'country', 'registration_device_id',
            )
        )
        staff_weeks = self._staff_device_weeks(registrations)
        last_active = dict(PhoneActivity.objects.values_list('phone_normalized', 'last_active_date'))

        cells: Dict[Tuple[date, str], _RegistrationCell] = defaultdict(_RegistrationCell)
        for phone, registered_date, country, device in registrations:
            if country not in ('KZ', 'UZ'):
                continue
            cell = cells[(period_start(registered_date, group_by), country.lower())]
            cell.total += 1
            if (period_start(registered_date, 'week'), device) in staff_weeks:
                cell.excluded += 1
                cell.staff_devices.add(device)
            elif last_active.get(phone, date.min) > registered_date:
                cell.returned += 1

        rows = []
        for start, end in iter_periods(group_by, REPORT_START_DATE, today):
            row = {'period_start': start.isoformat(), 'period_end': end.isoformat(), 'in_progress': end >= today}
            for country in COUNTRIES:
                row[country] = cells.get((start, country), _RegistrationCell()).as_dict()
            rows.append(row)

        return {
            'group_by': group_by,
            'rows': rows,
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

    def _build_tickets(self, group_by: str) -> Dict[str, Any]:
        today = timezone.localdate()
        upstream = self.avatariya_client.get_mobile_tickets_analytics(
            group_by=group_by,
            start_date=REPORT_START_DATE.isoformat(),
            end_date=today.isoformat(),
        )

        by_period: Dict[str, Dict[str, Dict[str, Any]]] = {}
        currencies = {}
        for country in COUNTRIES:
            block = upstream.get(country) or {}
            currencies[country] = block.get('currency') or ''
            for item in block.get('rows') or []:
                by_period.setdefault(item['period_start'], {})[country] = {
                    'buyers': int(item.get('buyers') or 0),
                    'tickets': int(item.get('tickets') or 0),
                    'money': float(item.get('money') or 0),
                }

        empty = {'buyers': 0, 'tickets': 0, 'money': 0.0}
        rows = []
        for start, end in iter_periods(group_by, REPORT_START_DATE, today):
            found = by_period.get(start.isoformat(), {})
            row = {'period_start': start.isoformat(), 'period_end': end.isoformat(), 'in_progress': end >= today}
            for country in COUNTRIES:
                row[country] = found.get(country, dict(empty))
            rows.append(row)

        return {
            'group_by': group_by,
            'rows': rows,
            'currencies': currencies,
            'generated_at': timezone.localtime(timezone.now()).isoformat(),
        }
