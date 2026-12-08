import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Dict, List, Optional

from django.core.cache import cache
from django.utils import timezone

from amplitude.common import AmplitudeEventTranslations
from amplitude.services.mobile_registration_sync_service import REPORT_START_DATE
from utils.amplitude_client import AmplitudeDashboardClient

EVENT_LIST_CACHE_SECONDS = 60 * 60
EVENT_COUNT_CACHE_SECONDS = 15 * 60
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
WORKERS = 5


class AppEventsService:
    """How many times each app event happened in a period, taken from Amplitude. No users, only counts.

    Event types are ranked by this week's volume; only the busiest `limit` of the ones matching the search are
    counted for the period, because Amplitude answers one event per request.
    """

    def __init__(self, dashboard_client: Optional[AmplitudeDashboardClient] = None) -> None:
        self.dashboard_client = dashboard_client or AmplitudeDashboardClient()

    def events(
        self,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        query: str = '',
        limit: int = DEFAULT_LIMIT,
        refresh: bool = False,
    ) -> Dict[str, Any]:
        today = timezone.localdate()
        start = max(start_date or REPORT_START_DATE, REPORT_START_DATE)
        end = min(end_date or today, today)
        limit = max(1, min(limit, MAX_LIMIT))
        needle = (query or '').strip().lower()

        candidates = [event for event in self._event_types(refresh) if self._matches(event, needle)]
        shown = candidates[:limit]

        items: List[Dict[str, Any]] = []
        failed = 0
        if start <= end and shown:
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                results = list(pool.map(lambda event: self._count(event['name'], start, end, refresh), shown))
            for event, count in zip(shown, results):
                if count is None:
                    failed += 1
                else:
                    items.append({'name': event['name'], 'label': event['label'], 'count': count})
        items.sort(key=lambda item: (-item['count'], item['name']))

        return {
            'start_date': start.isoformat(),
            'end_date': end.isoformat(),
            'available_from': REPORT_START_DATE.isoformat(),
            'query': query.strip(),
            'items': items,
            'matched': len(candidates),
            'counted': len(shown),
            'limited': len(candidates) > len(shown),
            'ranking_basis': 'current_week_volume',
            'failed': failed,
            'generated_at': timezone.localtime(timezone.now()).isoformat(),
        }

    @staticmethod
    def _matches(event: Dict[str, Any], needle: str) -> bool:
        return not needle or needle in event['name'].lower() or needle in event['label'].lower()

    def _event_types(self, refresh: bool) -> List[Dict[str, Any]]:
        key = 'app_events:types'
        cached = None if refresh else cache.get(key)
        if cached is not None:
            return cached
        events = [
            {'name': item['name'], 'label': AmplitudeEventTranslations.translate(item['name']), 'week': item['totals']}
            for item in self.dashboard_client.list_events()
            if item['name'] and not item['deleted']
        ]
        events.sort(key=lambda event: (-event['week'], event['name']))
        cache.set(key, events, EVENT_LIST_CACHE_SECONDS)
        return events

    def _count(self, name: str, start: date, end: date, refresh: bool) -> Optional[int]:
        key = self._count_key(name, start, end)
        cached = None if refresh else cache.get(key)
        if cached is not None:
            return cached
        try:
            count = self.dashboard_client.event_total(name, start, end)
        except Exception:
            return None
        cache.set(key, count, EVENT_COUNT_CACHE_SECONDS)
        return count

    @staticmethod
    def _count_key(name: str, start: date, end: date) -> str:
        digest = hashlib.md5(name.encode('utf-8')).hexdigest()
        return f'app_events:count:{start.isoformat()}:{end.isoformat()}:{digest}'
