from collections import defaultdict
from datetime import date
from typing import Dict, Iterable, List, Optional, Set

from django.db.models import Exists, Max, OuterRef

from amplitude.models import DailyDeviceActivity, DeviceVisitTime
from amplitude.services.bigdata_visit_service import BigDataVisitSyncService
from utils.avatariya_client import AvatariyaClient


class LocationPresenceAnalyticsService:
    def __init__(self, avatariya_client: Optional[AvatariyaClient] = None, bigdata_visit_service: Optional[BigDataVisitSyncService] = None) -> None:
        self.avatariya_client = avatariya_client or AvatariyaClient()
        self.bigdata_visit_service = bigdata_visit_service or BigDataVisitSyncService(avatariya_client=self.avatariya_client)

    def calculate(self, start_date: date, end_date: date, window_hours: int = 24, auto_sync: bool = False) -> Dict:
        if window_hours <= 0:
            raise ValueError('window_hours must be greater than 0')
        if start_date > end_date:
            raise ValueError('start_date must be <= end_date')

        daily_rows = DailyDeviceActivity.objects.filter(
            date__range=(start_date, end_date),
        ).only('id', 'user_id', 'device_id', 'phone_number')

        source_through = DailyDeviceActivity.objects.filter(date__lte=end_date).aggregate(value=Max('date'))['value']
        app_events_total = DeviceVisitTime.objects.filter(daily_activity__date__range=(start_date, end_date)).count()

        users_without_phone = self._count_users_without_phone(daily_rows)
        phone_to_raw = self._collect_phones_with_events(start_date, end_date)

        phones = sorted(phone_to_raw.keys())
        if not phones:
            return {
                'start_date': start_date.isoformat(),
                'end_date': end_date.isoformat(),
                'window_hours': window_hours,
                'unique_users_total': users_without_phone,
                'activity_identities_total': users_without_phone,
                'users_with_phone': 0,
                'identified_users_total': 0,
                'users_without_phone': users_without_phone,
                'in_location_users': 0,
                'not_in_location_users': 0,
                'users_with_any_matched_event': 0,
                'users_without_any_matched_event': 0,
                'users_with_majority_matched_events': 0,
                'visit_records_total': 0,
                'matched_visit_records': 0,
                'bigdata_visits_total': 0,
                'matched_app_events': 0,
                'app_events_total': app_events_total,
                'matching_rule': 'any_event_within_window',
                'source_through': source_through.isoformat() if source_through else None,
            }

        if auto_sync:
            self.bigdata_visit_service.sync_visits(
                start_date=start_date,
                end_date=end_date,
                phones=phones,
            )
        phone_to_visit_times, visits_total = self.bigdata_visit_service.build_phone_to_visit_times(
            start_date=start_date,
            end_date=end_date,
            phones=phones,
        )

        # A phone without any BigData visit can never match, so it is always
        # "not in location" — its (potentially millions of) app events need not be loaded.
        phone_to_app_times = self._build_app_times(start_date, end_date, phone_to_raw, phone_to_visit_times.keys())

        in_location_users = 0
        not_in_location_users = len(phones) - len(phone_to_app_times)
        users_with_any_matched_event = 0
        matched_app_events_total = 0

        for phone, app_times in phone_to_app_times.items():
            visit_times = phone_to_visit_times.get(phone, [])
            matched_for_phone = self._count_matches_within_window(app_times, visit_times, window_hours)
            unmatched_app_events = len(app_times) - matched_for_phone

            if matched_for_phone > 0:
                users_with_any_matched_event += 1

            # Majority rule per user: classify as in-location only when matched events prevail.
            if matched_for_phone > unmatched_app_events:
                in_location_users += 1
            else:
                not_in_location_users += 1

            matched_app_events_total += matched_for_phone

        users_with_phone = len(phones)
        users_without_any_matched_event = users_with_phone - users_with_any_matched_event

        return {
            'start_date': start_date.isoformat(),
            'end_date': end_date.isoformat(),
            'window_hours': window_hours,
            'unique_users_total': users_with_phone + users_without_phone,
            'activity_identities_total': users_with_phone + users_without_phone,
            'users_with_phone': users_with_phone,
            'identified_users_total': users_with_phone,
            'users_without_phone': users_without_phone,
            # Kept for backward compatibility. These two fields use the old
            # "matched events are the majority" classification.
            'in_location_users': in_location_users,
            'not_in_location_users': not_in_location_users,
            'users_with_any_matched_event': users_with_any_matched_event,
            'users_without_any_matched_event': users_without_any_matched_event,
            'users_with_majority_matched_events': in_location_users,
            # Kept for backward compatibility; despite the old name this is a
            # count of matched app events, not a count of BigData visits.
            'visit_records_total': visits_total,
            'matched_visit_records': matched_app_events_total,
            'bigdata_visits_total': visits_total,
            'matched_app_events': matched_app_events_total,
            'app_events_total': app_events_total,
            'matching_rule': 'any_event_within_window',
            'source_through': source_through.isoformat() if source_through else None,
        }

    def _count_users_without_phone(self, daily_rows: Iterable[DailyDeviceActivity]) -> int:
        unique_keys = set()
        for row in daily_rows:
            if self._normalize_phone(row.phone_number):
                continue
            unique_keys.add(self._build_user_key(row.user_id, row.device_id, row.id))
        return len(unique_keys)

    def _collect_phones_with_events(self, start_date: date, end_date: date) -> Dict[str, Set[str]]:
        """Normalized phone -> raw phone strings that have at least one app event in the range."""
        has_events = DeviceVisitTime.objects.filter(daily_activity=OuterRef('pk'))
        raw_phones = (
            DailyDeviceActivity.objects.filter(date__range=(start_date, end_date))
            .exclude(phone_number='')
            .filter(Exists(has_events))
            .order_by()
            .values_list('phone_number', flat=True)
            .distinct()
        )

        mapping: Dict[str, Set[str]] = defaultdict(set)
        for raw in raw_phones:
            normalized = self._normalize_phone(raw)
            if normalized:
                mapping[normalized].add(raw)
        return mapping

    def _build_app_times(
        self,
        start_date: date,
        end_date: date,
        phone_to_raw: Dict[str, Set[str]],
        phones: Iterable[str],
        chunk_size: int = 5000,
    ) -> Dict[str, List]:
        raw_to_phone = {raw: phone for phone in phones for raw in phone_to_raw.get(phone, ())}
        raws = list(raw_to_phone)

        mapping: Dict[str, List] = defaultdict(list)
        for offset in range(0, len(raws), chunk_size):
            rows = (
                DeviceVisitTime.objects.filter(
                    daily_activity__date__range=(start_date, end_date),
                    daily_activity__phone_number__in=raws[offset:offset + chunk_size],
                )
                .order_by()
                .values_list('daily_activity__phone_number', 'event_time')
            )
            for raw, event_time in rows.iterator(chunk_size=20000):
                mapping[raw_to_phone[raw]].append(event_time)

        for phone in mapping:
            mapping[phone].sort()

        return mapping

    def _count_matches_within_window(self, app_times: List, visit_times: List, window_hours: int) -> int:
        if not app_times or not visit_times:
            return 0

        window_seconds = window_hours * 3600
        pointer = 0
        matches = 0

        for app_time in app_times:
            while pointer < len(visit_times) and visit_times[pointer] < app_time:
                pointer += 1

            is_matched = False

            if pointer < len(visit_times):
                if abs((app_time - visit_times[pointer]).total_seconds()) <= window_seconds:
                    is_matched = True

            if not is_matched and pointer - 1 >= 0:
                if abs((app_time - visit_times[pointer - 1]).total_seconds()) <= window_seconds:
                    is_matched = True

            if is_matched:
                matches += 1

        return matches

    def _normalize_phone(self, phone: Optional[str]) -> str:
        digits = ''.join(ch for ch in str(phone or '') if ch.isdigit())
        if not digits:
            return ''
        if len(digits) == 11 and digits.startswith('8'):
            return '7' + digits[1:]
        return digits

    def _build_user_key(self, user_id: str, device_id: str, row_id: int) -> str:
        if user_id:
            return f'user:{user_id}'
        if device_id:
            return f'device:{device_id}'
        return f'row:{row_id}'
