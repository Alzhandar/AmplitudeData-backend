"""The analytics page figures for an AI assistant: the same services and the same checks, read only."""
import json
import logging
from datetime import date
from typing import Any, Callable, Dict, Optional, Tuple

from django.utils import timezone
from rest_framework.utils.encoders import JSONEncoder

from amplitude.services.app_events_service import DEFAULT_LIMIT, MAX_LIMIT, AppEventsService
from amplitude.services.app_metrics_service import (
    GROUP_BY_CHOICES,
    STORE_COUNTRIES,
    VISIT_COHORT_SEGMENTS,
    AppMetricsService,
)
from amplitude.services.mobile_registration_sync_service import REPORT_START_DATE

logger = logging.getLogger(__name__)

DEFAULT_GROUP_BY = 'week'
MAX_QUERY_LENGTH = 100
# A table by day over the whole history is hundreds of rows: too long for an assistant to read.
MAX_DAILY_DAYS = 120


class ReportInputError(ValueError):
    """The request is wrong; the message says how to fix it and is safe to show to the assistant."""


class ReportUnavailable(Exception):
    """A data source did not answer; the details stay in the log."""


def _parse_date(name: str, raw: Optional[str]) -> Optional[date]:
    text = (raw or '').strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ReportInputError(f'{name}: use the YYYY-MM-DD format, for example 2026-12-01.') from None


def _choice(name: str, raw: Optional[str], allowed: Tuple[str, ...], default: str) -> str:
    value = (raw or default).strip().lower()
    if value not in allowed:
        raise ReportInputError(f'{name}: allowed values are {", ".join(allowed)}.')
    return value


def _plain(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The payload as plain JSON types (dates, decimals) the way the site's API sends it."""
    return json.loads(json.dumps(payload, cls=JSONEncoder))


class AnalyticsReports:
    """One method per tool. Keyword-only arguments, no refresh switch: the cache keeps the sources from being hammered."""

    def __init__(
        self, metrics: Optional[AppMetricsService] = None, events: Optional[AppEventsService] = None
    ) -> None:
        self.metrics = metrics or AppMetricsService()
        self.events = events or AppEventsService()

    @staticmethod
    def _period(
        group_by: Optional[str], start_date: Optional[str], end_date: Optional[str]
    ) -> Tuple[str, Optional[date], Optional[date]]:
        group = _choice('group_by', group_by, GROUP_BY_CHOICES, DEFAULT_GROUP_BY)
        start = _parse_date('start_date', start_date)
        end = _parse_date('end_date', end_date)
        if start and end and start > end:
            raise ReportInputError('end_date must not be before start_date.')
        if group == 'day':
            first = max(start or REPORT_START_DATE, REPORT_START_DATE)
            last = min(end or timezone.localdate(), timezone.localdate())
            if (last - first).days + 1 > MAX_DAILY_DAYS:
                raise ReportInputError(
                    f'group_by=day is limited to {MAX_DAILY_DAYS} days; pass start_date and end_date '
                    f'or use group_by=week or month.'
                )
        return group, start, end

    @staticmethod
    def _run(report: str, build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            return _plain(build())
        except ReportInputError:
            raise
        except Exception:
            logger.exception('Analytics MCP report failed', extra={'report': report})
            raise ReportUnavailable('The data source is not answering right now, try again later.') from None

    def registrations(
        self, *, group_by: Optional[str] = None, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        group, start, end = self._period(group_by, start_date, end_date)
        return self._run(
            'registrations', lambda: self.metrics.registrations(group, start_date=start, end_date=end)
        )

    def tickets(
        self, *, group_by: Optional[str] = None, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        group, start, end = self._period(group_by, start_date, end_date)
        return self._run('tickets', lambda: self.metrics.tickets(group, start_date=start, end_date=end))

    def coupons(
        self, *, group_by: Optional[str] = None, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        group, start, end = self._period(group_by, start_date, end_date)
        return self._run('coupons', lambda: self.metrics.coupons(group, start_date=start, end_date=end))

    def store_stats(
        self,
        *,
        group_by: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        country: Optional[str] = None,
    ) -> Dict[str, Any]:
        group, start, end = self._period(group_by, start_date, end_date)
        store_country = _choice('country', country, STORE_COUNTRIES, 'all')
        return self._run(
            'store_stats',
            lambda: self.metrics.store_stats(group, start_date=start, end_date=end, country=store_country),
        )

    def visit_cohorts(self, *, segment: Optional[str] = None) -> Dict[str, Any]:
        cohort = _choice('segment', segment, VISIT_COHORT_SEGMENTS, 'new')
        return self._run('visit_cohorts', lambda: self.metrics.visit_cohorts(segment=cohort))

    def events_count(
        self,
        *,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        query: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        start = _parse_date('start_date', start_date)
        end = _parse_date('end_date', end_date)
        if start and end and start > end:
            raise ReportInputError('end_date must not be before start_date.')
        count = DEFAULT_LIMIT if limit is None else limit
        if not 1 <= count <= MAX_LIMIT:
            raise ReportInputError(f'limit: must be between 1 and {MAX_LIMIT}.')
        needle = (query or '').strip()[:MAX_QUERY_LENGTH]
        return self._run(
            'events',
            lambda: self.events.events(start_date=start, end_date=end, query=needle, limit=count),
        )
