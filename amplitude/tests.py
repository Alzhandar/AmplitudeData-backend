from datetime import date, datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from amplitude.models import (
    BigDataVisit,
    DailyDeviceActivity,
    DeviceVisitTime,
    LocationPresenceStatsCache,
    MobileRegistration,
    PhoneActivity,
    PhoneActivityCursor,
)
from amplitude.serializers import MobileRegistrationsStatsQuerySerializer
from amplitude.services.bigdata_visit_service import BigDataVisitSyncService
from amplitude.services.location_presence_service import LocationPresenceAnalyticsService
from amplitude.services.employee_access_service import EmployeeAccessService
from amplitude.services.mobile_registrations_stats_service import (
    MobileRegistrationsStatsService,
    MobileRegistrationsUpstreamError,
)
from amplitude.services.position_directory_service import PositionDirectoryService
from amplitude.services.app_metrics_service import AppMetricsService, iter_periods, period_start
from amplitude.services.mobile_registration_sync_service import MobileRegistrationSyncService
from amplitude.services.phone_activity_sync_service import PhoneActivitySyncService
from amplitude.views import AppMetricsViewSet, LocationPresenceStatsViewSet, MobileRegistrationsStatsViewSet


class _FakeMobileClient:
    def __init__(self, payload=None, should_raise=False):
        self.payload = payload or {}
        self.should_raise = should_raise

    def get_new_user_registration_stats(self, year, start_date, end_date):
        if self.should_raise:
            raise ValueError('upstream failure')
        return self.payload


class _FakeEmployeeBinding:
    def __init__(self, iin: str):
        self.iin = iin


class _FakeUser:
    is_authenticated = True

    def __init__(self, user_id: int = 1, iin: str = '123456789012'):
        self.id = user_id
        self.employee_binding = _FakeEmployeeBinding(iin)


class MobileRegistrationsStatsQuerySerializerTests(SimpleTestCase):
    def test_valid_query(self):
        serializer = MobileRegistrationsStatsQuerySerializer(
            data={'year': 2026, 'start_date': '2026-02-01', 'end_date': '2026-02-03'}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rejects_year_mismatch(self):
        serializer = MobileRegistrationsStatsQuerySerializer(
            data={'year': 2025, 'start_date': '2026-02-01', 'end_date': '2026-02-03'}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('year', serializer.errors)

    def test_rejects_date_order(self):
        serializer = MobileRegistrationsStatsQuerySerializer(
            data={'year': 2026, 'start_date': '2026-02-04', 'end_date': '2026-02-03'}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('detail', serializer.errors)


class MobileRegistrationsStatsServiceTests(SimpleTestCase):
    def test_returns_normalized_payload(self):
        service = MobileRegistrationsStatsService(
            mobile_client=_FakeMobileClient(
                payload={
                    'registrations': '1608',
                    'total_users': 229796,
                    'date_from': '2026-02-01',
                    'date_to': '2026-02-03',
                }
            )
        )

        payload = service.get_stats(
            year=2026,
            start_date=date(2026, 2, 1),
            end_date=date(2026, 2, 3),
        )

        self.assertEqual(payload['registrations'], 1608)
        self.assertEqual(payload['total_users'], 229796)
        self.assertEqual(payload['date_from'], '2026-02-01')
        self.assertEqual(payload['date_to'], '2026-02-03')
        self.assertEqual(payload['source'], 'mobile_api')
        self.assertFalse(payload['cached'])

    def test_rejects_invalid_year_or_dates(self):
        service = MobileRegistrationsStatsService(mobile_client=_FakeMobileClient(payload={}))

        with self.assertRaises(ValueError):
            service.get_stats(year=2026, start_date=date(2026, 2, 4), end_date=date(2026, 2, 3))

        with self.assertRaises(ValueError):
            service.get_stats(year=2025, start_date=date(2026, 2, 1), end_date=date(2026, 2, 3))

    def test_maps_upstream_failure(self):
        service = MobileRegistrationsStatsService(mobile_client=_FakeMobileClient(should_raise=True))

        with self.assertRaises(MobileRegistrationsUpstreamError):
            service.get_stats(year=2026, start_date=date(2026, 2, 1), end_date=date(2026, 2, 3))

    def test_invalid_upstream_payload_raises_upstream_error(self):
        service = MobileRegistrationsStatsService(
            mobile_client=_FakeMobileClient(
                payload={
                    'registrations': 'abc',
                    'total_users': 229796,
                    'date_from': '2026-02-01',
                    'date_to': '2026-02-03',
                }
            )
        )

        with self.assertRaises(MobileRegistrationsUpstreamError):
            service.get_stats(year=2026, start_date=date(2026, 2, 1), end_date=date(2026, 2, 3))


class MobileRegistrationsStatsViewSetTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.view = MobileRegistrationsStatsViewSet.as_view({'get': 'list'})

    def test_returns_200_for_valid_query(self):
        request = self.factory.get(
            '/api/amplitude/mobile-registrations-stats/',
            {'year': '2026', 'start_date': '2026-02-01', 'end_date': '2026-02-03'},
        )
        force_authenticate(request, user=_FakeUser())

        with patch('amplitude.views.EmployeeAccessService.allowed_pages_for_iin', return_value=['analytics']):
            with patch('amplitude.views.MobileRegistrationsStatsService') as service_cls:
                service_cls.return_value.get_stats.return_value = {
                    'registrations': 1608,
                    'total_users': 229796,
                    'date_from': '2026-02-01',
                    'date_to': '2026-02-03',
                    'source': 'mobile_api',
                    'cached': False,
                }
                response = self.view(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['registrations'], 1608)

    def test_returns_403_without_analytics_access(self):
        request = self.factory.get(
            '/api/amplitude/mobile-registrations-stats/',
            {'year': '2026', 'start_date': '2026-02-01', 'end_date': '2026-02-03'},
        )
        force_authenticate(request, user=_FakeUser())

        with patch('amplitude.views.EmployeeAccessService.allowed_pages_for_iin', return_value=['guest-profile']):
            response = self.view(request)

        self.assertEqual(response.status_code, 403)

    def test_returns_502_when_upstream_fails(self):
        request = self.factory.get(
            '/api/amplitude/mobile-registrations-stats/',
            {'year': '2026', 'start_date': '2026-02-01', 'end_date': '2026-02-03'},
        )
        force_authenticate(request, user=_FakeUser())

        with patch('amplitude.views.EmployeeAccessService.allowed_pages_for_iin', return_value=['analytics']):
            with patch('amplitude.views.MobileRegistrationsStatsService') as service_cls:
                service_cls.return_value.get_stats.side_effect = MobileRegistrationsUpstreamError('upstream failure')
                response = self.view(request)

        self.assertEqual(response.status_code, 502)


class _FakeAvatrackerClient:
    def __init__(self, employees=None):
        self.employees = dict(employees or {})

    def find_employee_by_iin(self, iin):
        return self.employees.get(iin)


class EmployeeAccessServiceTests(SimpleTestCase):
    def test_builds_profile_directly_from_avatracker_employee_payload(self):
        # avatracker's employee-by-ИИН response already carries position/
        # position_name inline — no separate position lookup needed.
        client = _FakeAvatrackerClient({
            '900101300123': {
                'iin': '900101300123',
                'full_name': 'Иван Иванов',
                'email': 'Ivan@Example.com',
                'active': True,
                'position': '938780d0-3e44-11ee-83ed-bcf4d42cd2ca',
                'position_name': 'Технический персонал',
            },
        })
        service = EmployeeAccessService(avatracker_client=client)

        profile = service.get_employee_profile('900101300123')

        self.assertIsNotNone(profile)
        self.assertEqual(profile.full_name, 'Иван Иванов')
        self.assertEqual(profile.email, 'ivan@example.com')
        self.assertEqual(profile.position_guid, '938780d0-3e44-11ee-83ed-bcf4d42cd2ca')
        self.assertEqual(profile.position_name, 'Технический персонал')

    def test_returns_none_for_unknown_iin(self):
        service = EmployeeAccessService(avatracker_client=_FakeAvatrackerClient())
        self.assertIsNone(service.get_employee_profile('000000000000'))

    def test_returns_none_for_inactive_employee(self):
        client = _FakeAvatrackerClient({
            '900101300123': {'iin': '900101300123', 'active': False, 'position': 'x', 'position_name': 'y'},
        })
        service = EmployeeAccessService(avatracker_client=client)
        self.assertIsNone(service.get_employee_profile('900101300123'))

    def test_returns_none_for_blank_iin(self):
        service = EmployeeAccessService(avatracker_client=_FakeAvatrackerClient())
        self.assertIsNone(service.get_employee_profile(''))

    def test_upstream_error_returns_none_instead_of_raising(self):
        class _RaisingClient:
            def find_employee_by_iin(self, iin):
                raise ValueError('avatracker unreachable')

        service = EmployeeAccessService(avatracker_client=_RaisingClient())
        self.assertIsNone(service.get_employee_profile('900101300123'))


class _FakePositionDirectoryClient:
    def __init__(self, positions, employees=None):
        self.positions = positions
        self.employees = employees or []

    def list_positions(self):
        return self.positions

    def list_all_employees(self):
        return self.employees


class PositionDirectoryServiceTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_unique_name_uses_the_name_as_is(self):
        client = _FakePositionDirectoryClient(
            positions=[{'name': 'HR manager', 'guid_1c': 'guid-hr'}],
        )
        service = PositionDirectoryService(avatracker_client=client)

        choices = service.list_choices()

        self.assertEqual(choices, [('guid-hr', 'HR manager')])

    def test_duplicate_name_disambiguated_by_most_common_division(self):
        # avatracker's guid_1c values share a long common tail across many
        # unrelated records — only the leading segment is actually unique per
        # record — so fixtures here mimic real UUID shape, not bare strings.
        guid_1 = '93878107-3e44-11ee-83ed-bcf4d42cd2ca'
        guid_2 = '9387811e-3e44-11ee-83ed-bcf4d42cd2ca'
        client = _FakePositionDirectoryClient(
            positions=[
                {'name': 'IT специалист', 'guid_1c': guid_1},
                {'name': 'IT специалист', 'guid_1c': guid_2},
            ],
            employees=[
                {'position': guid_1, 'division_name': 'Головной офис'},
                {'position': guid_1, 'division_name': 'Головной офис'},
                {'position': guid_2, 'division_name': 'Парк Астана'},
            ],
        )
        service = PositionDirectoryService(avatracker_client=client)

        choices = dict(service.list_choices())

        self.assertEqual(choices[guid_1], 'IT специалист — Головной офис (2 чел., 93878107)')
        self.assertEqual(choices[guid_2], 'IT специалист — Парк Астана (1 чел., 9387811e)')

    def test_duplicate_name_with_no_employees_says_so(self):
        guid_1 = '93878107-3e44-11ee-83ed-bcf4d42cd2ca'
        guid_2 = '9387811e-3e44-11ee-83ed-bcf4d42cd2ca'
        client = _FakePositionDirectoryClient(
            positions=[
                {'name': 'Официант', 'guid_1c': guid_1},
                {'name': 'Официант', 'guid_1c': guid_2},
            ],
            employees=[
                {'position': guid_1, 'division_name': 'Ресторан Алматы'},
            ],
        )
        service = PositionDirectoryService(avatracker_client=client)

        choices = dict(service.list_choices())

        self.assertIn('нет сотрудников', choices[guid_2])

    def test_result_is_cached(self):
        calls = {'positions': 0}

        class _CountingClient(_FakePositionDirectoryClient):
            def list_positions(self):
                calls['positions'] += 1
                return super().list_positions()

        client = _CountingClient(positions=[{'name': 'HR manager', 'guid_1c': 'guid-hr'}])
        service = PositionDirectoryService(avatracker_client=client)

        service.list_choices()
        service.list_choices()

        self.assertEqual(calls['positions'], 1)

    def test_force_refresh_bypasses_cache(self):
        calls = {'positions': 0}

        class _CountingClient(_FakePositionDirectoryClient):
            def list_positions(self):
                calls['positions'] += 1
                return super().list_positions()

        client = _CountingClient(positions=[{'name': 'HR manager', 'guid_1c': 'guid-hr'}])
        service = PositionDirectoryService(avatracker_client=client)

        service.list_choices()
        service.list_choices(force_refresh=True)

        self.assertEqual(calls['positions'], 2)

    def test_upstream_failure_returns_empty_list(self):
        class _RaisingClient:
            def list_positions(self):
                raise ValueError('avatracker unreachable')

        service = PositionDirectoryService(avatracker_client=_RaisingClient())
        self.assertEqual(service.list_choices(), [])


def _local(day: date, hour: int, minute: int = 0, second: int = 0):
    return timezone.make_aware(datetime(day.year, day.month, day.day, hour, minute, second))


class LocationPresenceCalculationTests(TestCase):
    """The service loads app events only for phones that have BigData visits;
    results must stay identical to matching every event."""

    day = date(2026, 9, 1)

    def _activity(self, device_id, phone, *event_times):
        row = DailyDeviceActivity.objects.create(date=self.day, device_id=device_id, phone_number=phone, platform='ios')
        for event_time in event_times:
            DeviceVisitTime.objects.create(daily_activity=row, event_time=event_time)

    def _visit(self, visit_id, phone, visit_time):
        BigDataVisit.objects.create(
            bigdata_visit_id=visit_id, guest_phone_raw=phone, guest_phone_normalized=phone, time_create=visit_time,
        )

    def _service(self):
        # no network: sync is never requested, visits are read from the database
        return LocationPresenceAnalyticsService(bigdata_visit_service=BigDataVisitSyncService(avatariya_client=object()))

    def test_counts_users_in_and_out_of_location(self):
        day = self.day
        self._activity('a', '77011111111', _local(day, 12))
        self._activity('b', '+7 (702) 222-22-22', _local(day, 12))  # visits never exist for this phone
        self._activity('c', '87033333333', _local(day, 10), _local(day, 23))  # raw 8-prefix form
        self._activity('d', '77044444444', _local(day, 0, 10))
        self._activity('e', '', _local(day, 9))  # device without a phone

        self._visit('v1', '77011111111', _local(day, 13))
        self._visit('v2', '77033333333', _local(day, 9))
        self._visit('v3', '77044444444', _local(day - timedelta(days=1), 23, 30))  # outside the requested range

        result = self._service().calculate(day, day, window_hours=24)

        self.assertEqual(result['users_with_phone'], 4)
        self.assertEqual(result['users_without_phone'], 1)
        self.assertEqual(result['unique_users_total'], 5)
        self.assertEqual(result['in_location_users'], 2)  # a and c
        self.assertEqual(result['not_in_location_users'], 2)  # b (no visits) and d (visit out of range)
        self.assertEqual(result['visit_records_total'], 2)
        self.assertEqual(result['matched_visit_records'], 3)  # a: 1, c: 2

    def test_narrow_window_unmatches_distant_events(self):
        day = self.day
        self._activity('a', '77011111111', _local(day, 12), _local(day, 23))
        self._visit('v1', '77011111111', _local(day, 12, 30))

        result = self._service().calculate(day, day, window_hours=1)

        self.assertEqual(result['matched_visit_records'], 1)
        self.assertEqual(result['in_location_users'], 0)  # 1 matched is not more than 1 unmatched
        self.assertEqual(result['not_in_location_users'], 1)

    def test_visit_lookup_uses_local_day_boundaries_and_requested_phones(self):
        day = self.day
        self._visit('before', '77011111111', _local(day - timedelta(days=1), 23, 59, 59))
        self._visit('start', '77011111111', _local(day, 0, 0, 0))
        self._visit('end', '77011111111', _local(day, 23, 59, 59))
        self._visit('after', '77011111111', _local(day + timedelta(days=1), 0, 0, 0))
        self._visit('other-phone', '77022222222', _local(day, 12))

        mapping, total = BigDataVisitSyncService(avatariya_client=object()).build_phone_to_visit_times(
            day, day, ['+7 701 111 11 11', '8 701 111 11 11'],
        )

        self.assertEqual(total, 2)
        self.assertEqual(list(mapping), ['77011111111'])
        self.assertEqual(mapping['77011111111'], [_local(day, 0, 0, 0), _local(day, 23, 59, 59)])


class LocationPresenceStatsCacheFreshnessTests(TestCase):
    start = date(2026, 9, 1)
    end = date(2026, 9, 30)

    def setUp(self):
        self.factory = APIRequestFactory()
        self.view = LocationPresenceStatsViewSet.as_view({'get': 'list'})

    def _cache(self, computed_at, payload):
        row = LocationPresenceStatsCache.objects.create(
            start_date=self.start, end_date=self.end, window_hours=24, payload=payload,
        )
        # updated_at is auto_now; queryset.update() bypasses it
        LocationPresenceStatsCache.objects.filter(pk=row.pk).update(updated_at=computed_at)
        return row

    def _get(self, fresh_result):
        request = self.factory.get(
            '/api/amplitude/location-presence-stats/',
            {'start_date': self.start.isoformat(), 'end_date': self.end.isoformat(), 'window_hours': '24'},
        )
        force_authenticate(request, user=_FakeUser())
        with patch('amplitude.views.EmployeeAccessService.allowed_pages_for_iin', return_value=['analytics']):
            with patch('amplitude.views.LocationPresenceAnalyticsService') as service_cls:
                service_cls.return_value.calculate.return_value = fresh_result
                response = self.view(request)
                return response, service_cls.return_value.calculate

    def test_cache_computed_before_period_end_is_recomputed(self):
        self._cache(_local(date(2026, 9, 10), 10), {'users_with_phone': 0})

        response, calculate = self._get({'users_with_phone': 25938})

        calculate.assert_called_once()
        self.assertEqual(response.data['users_with_phone'], 25938)
        self.assertFalse(response.data['cached'])
        row = LocationPresenceStatsCache.objects.get(start_date=self.start, end_date=self.end, window_hours=24)
        self.assertEqual(row.payload['users_with_phone'], 25938)

    def test_cache_computed_after_period_closed_is_served_as_is(self):
        self._cache(_local(date(2026, 10, 5), 10), {'users_with_phone': 25938})

        response, calculate = self._get({'users_with_phone': -1})

        calculate.assert_not_called()
        self.assertEqual(response.data['users_with_phone'], 25938)
        self.assertTrue(response.data['cached'])

    def test_recent_cache_of_an_open_period_is_reused_briefly(self):
        self._cache(timezone.now() - timedelta(minutes=10), {'users_with_phone': 111})

        response, calculate = self._get({'users_with_phone': -1})

        calculate.assert_not_called()
        self.assertTrue(response.data['cached'])


class AppMetricsPeriodTests(SimpleTestCase):
    def test_weeks_start_on_monday_and_month_on_the_first(self):
        self.assertEqual(period_start(date(2026, 11, 22), 'week'), date(2026, 11, 16))  # воскресенье
        self.assertEqual(period_start(date(2026, 11, 23), 'week'), date(2026, 11, 23))  # понедельник
        self.assertEqual(period_start(date(2026, 11, 25), 'month'), date(2026, 11, 1))

    def test_periods_are_continuous_and_cover_both_ends(self):
        weeks = iter_periods('week', date(2025, 9, 22), date(2025, 10, 8))
        self.assertEqual(weeks, [
            (date(2025, 9, 22), date(2025, 9, 28)),
            (date(2025, 9, 29), date(2025, 10, 5)),
            (date(2025, 10, 6), date(2025, 10, 12)),
        ])
        months = iter_periods('month', date(2025, 9, 22), date(2026, 2, 3))
        self.assertEqual([m[0] for m in months], [date(2025, 9, 1), date(2025, 10, 1), date(2025, 11, 1), date(2025, 12, 1), date(2026, 1, 1), date(2026, 2, 1)])
        self.assertEqual(months[-1][1], date(2026, 2, 28))


class _FakeTicketsClient:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def get_mobile_tickets_analytics(self, group_by, start_date, end_date):
        self.calls.append((group_by, start_date, end_date))
        if self.error:
            raise self.error
        return self.payload


TODAY = date(2026, 11, 25)  # среда


IOS_DEVICE = 'E4513621-4610-4F32-BA41-C57BC0463DAE'
OTHER_IOS_DEVICE = '0F0A5C2A-1D51-4C6B-9C10-7B1D5B2D9A11'
ANDROID_BUILD = 'UP1A.231005.007'
EMPTY_CELL = {'registrations': 0, 'excluded': 0, 'excluded_devices': 0, 'valid': 0, 'returned': 0}


class AppMetricsRegistrationsTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = patch('amplitude.services.app_metrics_service.timezone.localdate', return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.next_id = 0

    def reg(self, phone, day, country=None, device=''):
        self.next_id += 1
        digits = ''.join(ch for ch in phone if ch.isdigit())
        MobileRegistration.objects.create(
            mobile_user_id=self.next_id, phone_normalized=digits,
            country=country or ('UZ' if digits.startswith('998') else 'KZ'),
            registered_at=_local(day, 12), registered_date=day, registration_device_id=device,
        )

    def active(self, phone, day):
        PhoneActivity.objects.create(phone_normalized=phone, last_active_date=day)

    def rows_by_start(self, group_by='week'):
        return {row['period_start']: row for row in AppMetricsService().registrations(group_by)['rows']}

    def test_returned_means_activity_on_a_day_after_the_registration_day(self):
        self.reg('77011111111', date(2026, 11, 17))   # activity only on the registration day -> not returned
        self.reg('77022222222', date(2026, 11, 17))   # activity only before the registration -> not returned
        self.reg('77033333333', date(2026, 11, 18))   # no activity at all
        self.reg('77044444444', date(2026, 11, 19))   # active five days later -> returned
        self.reg('77055555555', date(2026, 11, 19))   # active the next day -> returned
        self.active('77011111111', date(2026, 11, 17))
        self.active('77022222222', date(2026, 11, 10))
        self.active('77044444444', date(2026, 11, 24))
        self.active('77055555555', date(2026, 11, 20))

        week = self.rows_by_start()['2026-11-16']

        self.assertEqual(week['kz'], {'registrations': 5, 'excluded': 0, 'excluded_devices': 0, 'valid': 5, 'returned': 2})
        self.assertEqual(week['uz'], EMPTY_CELL)

    def test_an_ios_device_with_five_registrations_in_a_week_is_a_staff_device(self):
        for day in range(16, 21):
            self.reg(f'7701000000{day}', date(2026, 11, day), device=IOS_DEVICE)
            self.active(f'7701000000{day}', date(2026, 11, 24))
        for i in range(4):
            self.reg(f'7702000000{i}', date(2026, 11, 17), device=OTHER_IOS_DEVICE)
        for i in range(6):
            self.reg(f'7703000000{i}', date(2026, 11, 17), device=ANDROID_BUILD)
        self.reg('77040000000', date(2026, 11, 23), device=IOS_DEVICE)
        self.active('77020000000', date(2026, 11, 22))

        rows = self.rows_by_start()

        self.assertEqual(
            rows['2026-11-16']['kz'],
            {'registrations': 15, 'excluded': 5, 'excluded_devices': 1, 'valid': 10, 'returned': 1},
        )
        self.assertEqual(rows['2026-11-23']['kz'], {'registrations': 1, 'excluded': 0, 'excluded_devices': 0, 'valid': 1, 'returned': 0})

    def test_staff_devices_are_found_across_countries(self):
        for i in range(3):
            self.reg(f'7701000000{i}', date(2026, 11, 17), device=IOS_DEVICE)
        for i in range(2):
            self.reg(f'99890111000{i}', date(2026, 11, 18), device=IOS_DEVICE)

        week = self.rows_by_start()['2026-11-16']

        self.assertEqual((week['kz']['excluded'], week['uz']['excluded']), (3, 2))
        self.assertEqual((week['kz']['excluded_devices'], week['uz']['excluded_devices']), (1, 1))

    def test_the_staff_limit_is_per_calendar_week_even_when_grouping_by_month(self):
        for day in (2, 3, 4):
            self.reg(f'7701000000{day}', date(2026, 11, day), device=IOS_DEVICE)
        for day in (9, 10, 11):
            self.reg(f'7701000000{day}', date(2026, 11, day), device=IOS_DEVICE)

        month = self.rows_by_start('month')['2026-11-01']

        self.assertEqual((month['kz']['registrations'], month['kz']['excluded']), (6, 0))

    def test_other_countries_are_not_reported(self):
        self.reg('77055555555', date(2026, 11, 16))
        self.reg('998901112233', date(2026, 11, 16))
        self.reg('996700000000', date(2026, 11, 16), country='OTHER')

        week = self.rows_by_start()['2026-11-16']

        self.assertEqual((week['kz']['registrations'], week['uz']['registrations']), (1, 1))

    def test_weeks_and_months_group_the_same_registrations(self):
        self.reg('77011111111', date(2026, 11, 1))    # Sunday: the week of 26.10, month November
        self.reg('77022222222', date(2026, 11, 2))    # Monday: a new week
        self.active('77011111111', date(2026, 11, 3))
        self.active('77022222222', date(2026, 11, 4))

        weeks = self.rows_by_start('week')
        months = self.rows_by_start('month')

        self.assertEqual(weeks['2026-10-26']['kz']['returned'], 1)
        self.assertEqual(weeks['2026-11-02']['kz']['returned'], 1)
        self.assertEqual((months['2026-11-01']['kz']['registrations'], months['2026-11-01']['kz']['returned']), (2, 2))

    def test_rows_are_continuous_zero_filled_and_the_current_period_is_marked(self):
        rows = AppMetricsService().registrations('week')['rows']

        self.assertEqual(rows[0]['period_start'], '2025-09-22')
        self.assertEqual(rows[-1]['period_start'], '2026-11-23')
        self.assertTrue(rows[-1]['in_progress'])
        self.assertFalse(rows[-2]['in_progress'])
        self.assertEqual(len(rows), 62)
        self.assertEqual(rows[5]['kz'], EMPTY_CELL)

    def test_reports_how_fresh_the_data_is(self):
        self.reg('77011111111', date(2026, 11, 17))
        self.assertIsNone(AppMetricsService().registrations('week', refresh=True)['activity_through'])

        PhoneActivityCursor.objects.create(synced_through=datetime(2026, 11, 25, 5, 0, tzinfo=dt_timezone.utc))
        payload = AppMetricsService().registrations('week', refresh=True)

        self.assertEqual(payload['activity_through'], '2026-11-25')
        self.assertIsNotNone(payload['registrations_synced_at'])

    def test_result_is_cached_until_refresh(self):
        self.reg('77011111111', date(2026, 11, 17))
        self.assertEqual(self.rows_by_start()['2026-11-16']['kz']['registrations'], 1)

        self.reg('77022222222', date(2026, 11, 17))

        self.assertEqual(self.rows_by_start()['2026-11-16']['kz']['registrations'], 1)
        refreshed = {r['period_start']: r for r in AppMetricsService().registrations('week', refresh=True)['rows']}
        self.assertEqual(refreshed['2026-11-16']['kz']['registrations'], 2)


class AppMetricsTicketsTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = patch('amplitude.services.app_metrics_service.timezone.localdate', return_value=TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_upstream_rows_are_merged_into_continuous_periods_per_country(self):
        client = _FakeTicketsClient({
            'kz': {'currency': 'KZT', 'rows': [{'period_start': '2026-11-16', 'period_end': '2026-11-22', 'buyers': 12, 'tickets': 30, 'money': 150000.0}]},
            'uz': {'currency': 'UZS', 'rows': [{'period_start': '2026-11-09', 'period_end': '2026-11-15', 'buyers': 3, 'tickets': 7, 'money': 700000.5}]},
        })

        payload = AppMetricsService(avatariya_client=client).tickets('week')
        rows = {r['period_start']: r for r in payload['rows']}

        self.assertEqual(client.calls, [('week', '2025-09-22', '2026-11-25')])
        self.assertEqual(payload['currencies'], {'kz': 'KZT', 'uz': 'UZS'})
        self.assertEqual(rows['2026-11-16']['kz'], {'buyers': 12, 'tickets': 30, 'money': 150000.0})
        self.assertEqual(rows['2026-11-16']['uz'], {'buyers': 0, 'tickets': 0, 'money': 0.0})
        self.assertEqual(rows['2026-11-09']['uz']['tickets'], 7)
        self.assertEqual(rows['2025-09-22']['kz'], {'buyers': 0, 'tickets': 0, 'money': 0.0})
        self.assertTrue(rows['2026-11-23']['in_progress'])
        self.assertEqual(len(payload['rows']), 62)

    def test_tickets_are_cached(self):
        client = _FakeTicketsClient({'kz': {'currency': 'KZT', 'rows': []}, 'uz': {'currency': 'UZS', 'rows': []}})
        service = AppMetricsService(avatariya_client=client)

        service.tickets('month')
        service.tickets('month')

        self.assertEqual(len(client.calls), 1)


class MobileRegistrationSyncTests(TestCase):
    class FakeMobileClient:
        def __init__(self, pages):
            self.pages = list(pages)
            self.calls = []

        def list_registrations(self, *, start_date, end_date, after_id=0, limit=5000):
            self.calls.append((start_date, end_date, after_id))
            return self.pages.pop(0)

    def row(self, uid, phone, created='2026-11-17T10:30:00+05:00', device=None):
        item = {'id': uid, 'phone_number': phone, 'created_at': created}
        if device is not None:
            item['registration_device_id'] = device
        return item

    def test_pages_are_loaded_normalized_and_walked_by_after_id(self):
        client = self.FakeMobileClient([
            {'results': [self.row(10, '77011111111', device=IOS_DEVICE), self.row(11, '+998 90 111-22-33')], 'next_after_id': 11},
            {'results': [self.row(12, '87022222222', '2026-11-17T23:50:00+05:00')], 'next_after_id': None},
        ])

        result = MobileRegistrationSyncService(client).sync(since=date(2026, 11, 1), until=date(2026, 11, 20))

        self.assertEqual(result['fetched'], 3)
        self.assertEqual(result['created'], 3)
        self.assertEqual([c[2] for c in client.calls], [0, 11])
        by_id = {r.mobile_user_id: r for r in MobileRegistration.objects.all()}
        self.assertEqual((by_id[10].phone_normalized, by_id[10].country), ('77011111111', 'KZ'))
        self.assertEqual(by_id[10].registration_device_id, IOS_DEVICE)
        self.assertEqual((by_id[11].phone_normalized, by_id[11].country), ('998901112233', 'UZ'))
        self.assertEqual(by_id[11].registration_device_id, '')
        self.assertEqual(by_id[12].phone_normalized, '77022222222')
        self.assertEqual(by_id[12].registered_date, date(2026, 11, 17))

    def test_next_run_continues_after_the_last_saved_id_without_duplicates(self):
        MobileRegistrationSyncService(self.FakeMobileClient([
            {'results': [self.row(5, '77011111111')], 'next_after_id': None},
        ])).sync()
        client = self.FakeMobileClient([
            {'results': [self.row(5, '77011111111'), self.row(6, '77022222222')], 'next_after_id': None},
        ])

        result = MobileRegistrationSyncService(client).sync()

        self.assertEqual(client.calls[0][2], 5)
        self.assertEqual(MobileRegistration.objects.count(), 2)
        self.assertEqual(result['created'], 1)

    def test_refresh_rereads_everything_and_updates_saved_rows(self):
        MobileRegistrationSyncService(self.FakeMobileClient([
            {'results': [self.row(5, '77011111111')], 'next_after_id': None},
        ])).sync()
        client = self.FakeMobileClient([
            {'results': [self.row(5, '77011111111', device=IOS_DEVICE), self.row(6, '77022222222')], 'next_after_id': None},
        ])

        result = MobileRegistrationSyncService(client).sync(refresh=True)

        self.assertEqual(client.calls[0][2], 0)
        self.assertEqual(result['created'], 1)
        self.assertEqual(MobileRegistration.objects.get(mobile_user_id=5).registration_device_id, IOS_DEVICE)

    def test_rows_without_id_or_time_are_skipped(self):
        client = self.FakeMobileClient([{'results': [self.row(1, '77011111111'), {'id': 2, 'phone_number': '77022222222'}, {'phone_number': '7'}], 'next_after_id': None}])

        MobileRegistrationSyncService(client).sync()

        self.assertEqual(list(MobileRegistration.objects.values_list('mobile_user_id', flat=True)), [1])

    def test_a_cursor_that_does_not_advance_stops_the_loop_with_an_error(self):
        client = self.FakeMobileClient([{'results': [self.row(1, '77011111111')], 'next_after_id': 0}])

        with self.assertRaises(ValueError):
            MobileRegistrationSyncService(client).sync()


def _utc(*args):
    return datetime(*args, tzinfo=dt_timezone.utc)


def _event(moment, phone='77011111111', where='user_properties', key='phone_number'):
    event = {'time': int(moment.timestamp() * 1000), 'event_type': 'screen_view'}
    if where == 'user_properties':
        event['user_properties'] = {key: phone}
    else:
        event[where] = {key: phone}
    return event


class _FakeExportClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def fetch_events(self, start, end, timeout=None):
        self.calls.append((start, end))
        response = self.responses.pop(0) if self.responses else []
        if isinstance(response, Exception):
            raise response
        return iter(response)


class PhoneActivitySyncTests(TestCase):
    def sync_service(self, *responses):
        client = _FakeExportClient(*responses)
        return PhoneActivitySyncService(client), client

    def at(self, moment):
        patcher = patch('amplitude.services.phone_activity_sync_service.timezone.now', return_value=moment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def saved(self):
        return dict(PhoneActivity.objects.values_list('phone_normalized', 'last_active_date'))

    def test_the_day_of_an_event_is_its_local_day(self):
        self.at(_utc(2026, 11, 25, 10, 30))
        service, _ = self.sync_service([_event(_utc(2026, 11, 20, 20, 30)), _event(_utc(2026, 11, 20, 18, 30), '77022222222')])

        service.sync_range(date(2026, 11, 20), date(2026, 11, 21))

        self.assertEqual(self.saved(), {'77011111111': date(2026, 11, 21), '77022222222': date(2026, 11, 20)})

    def test_only_user_properties_give_a_normalized_phone(self):
        self.at(_utc(2026, 11, 25, 10, 30))
        moment = _utc(2026, 11, 20, 10)
        service, _ = self.sync_service([
            _event(moment, '+7 (701) 111-11-11'),
            _event(moment, '8 702 222 22 22', key='phone'),
            _event(moment, '77033333333', where='event_properties'),
            _event(moment, 'not a phone'),
            {'time': int(moment.timestamp() * 1000), 'event_type': 'open'},
        ])

        service.sync_range(date(2026, 11, 20), date(2026, 11, 20))

        self.assertEqual(self.saved(), {'77011111111': date(2026, 11, 20), '77022222222': date(2026, 11, 20)})

    def test_the_latest_day_wins_and_a_phone_never_moves_back(self):
        self.at(_utc(2026, 11, 30, 10))
        PhoneActivity.objects.create(phone_normalized='77011111111', last_active_date=date(2026, 11, 25))
        PhoneActivity.objects.create(phone_normalized='77022222222', last_active_date=date(2026, 11, 10))
        service, _ = self.sync_service([
            _event(_utc(2026, 11, 20, 10)),
            _event(_utc(2026, 11, 26, 10), '77022222222'),
            _event(_utc(2026, 11, 22, 10), '77022222222'),
        ])

        service.sync_range(date(2026, 11, 20), date(2026, 11, 26))

        self.assertEqual(self.saved(), {'77011111111': date(2026, 11, 25), '77022222222': date(2026, 11, 26)})

    def test_a_range_is_loaded_in_day_long_chunks_without_touching_the_cursor(self):
        self.at(_utc(2026, 12, 1))
        service, client = self.sync_service()

        service.sync_range(date(2026, 11, 1), date(2026, 11, 3))

        self.assertEqual(
            client.calls,
            [
                (_utc(2026, 10, 31, 19), _utc(2026, 11, 1, 18)),
                (_utc(2026, 11, 1, 19), _utc(2026, 11, 2, 18)),
                (_utc(2026, 11, 2, 19), _utc(2026, 11, 3, 18)),
            ],
        )
        self.assertFalse(PhoneActivityCursor.objects.exists())

    def test_the_first_recent_run_loads_the_previous_local_day_and_saves_the_cursor(self):
        self.at(_utc(2026, 11, 25, 10, 30))
        service, client = self.sync_service()

        service.sync_recent()

        self.assertEqual(client.calls, [(_utc(2026, 11, 23, 19), _utc(2026, 11, 24, 18)), (_utc(2026, 11, 24, 19), _utc(2026, 11, 25, 10))])
        self.assertEqual(PhoneActivityCursor.objects.get().synced_through, _utc(2026, 11, 25, 11))

    def test_the_next_recent_run_starts_two_hours_before_the_cursor(self):
        PhoneActivityCursor.objects.create(synced_through=_utc(2026, 11, 25, 11))
        self.at(_utc(2026, 11, 25, 13, 20))
        service, client = self.sync_service([_event(_utc(2026, 11, 25, 12, 5))])

        result = service.sync_recent()

        self.assertEqual(client.calls, [(_utc(2026, 11, 25, 9), _utc(2026, 11, 25, 13))])
        self.assertEqual(result['events'], 1)
        self.assertEqual(PhoneActivityCursor.objects.get().synced_through, _utc(2026, 11, 25, 14))

    def test_hours_without_data_are_not_an_error(self):
        self.at(_utc(2026, 11, 25, 10, 30))
        service, _ = self.sync_service(requests.HTTPError(response=SimpleNamespace(status_code=404)), [])

        result = service.sync_recent()

        self.assertEqual(result['events'], 0)
        self.assertTrue(PhoneActivityCursor.objects.exists())

    @patch('amplitude.services.phone_activity_sync_service.time.sleep')
    def test_a_failed_download_is_retried(self, sleep):
        self.at(_utc(2026, 11, 25, 10, 30))
        service, client = self.sync_service(requests.ConnectionError('reset'), [_event(_utc(2026, 11, 25, 9))])

        service.sync_range(date(2026, 11, 25), date(2026, 11, 25))

        self.assertEqual(len(client.calls), 2)
        self.assertEqual(self.saved(), {'77011111111': date(2026, 11, 25)})
        sleep.assert_called_once()

    @patch('amplitude.services.phone_activity_sync_service.time.sleep')
    def test_the_cursor_stays_put_when_a_chunk_keeps_failing(self, sleep):
        PhoneActivityCursor.objects.create(synced_through=_utc(2026, 11, 25, 11))
        self.at(_utc(2026, 11, 25, 13, 20))
        service, _ = self.sync_service(*[requests.ConnectionError('down')] * 4)

        with self.assertRaises(requests.ConnectionError):
            service.sync_recent()

        self.assertEqual(PhoneActivityCursor.objects.get().synced_through, _utc(2026, 11, 25, 11))


class AppMetricsViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.view = AppMetricsViewSet.as_view({'get': 'registrations'})
        self.tickets_view = AppMetricsViewSet.as_view({'get': 'tickets'})

    def call(self, view, params=None, pages=('analytics',)):
        request = self.factory.get('/api/amplitude/app-metrics/', params or {})
        force_authenticate(request, user=_FakeUser())
        with patch('amplitude.views.EmployeeAccessService.allowed_pages_for_iin', return_value=list(pages)):
            return view(request)

    def test_without_analytics_access_it_is_forbidden(self):
        self.assertEqual(self.call(self.view, pages=('guest-profile',)).status_code, 403)

    def test_unknown_group_by_is_rejected(self):
        self.assertEqual(self.call(self.view, {'group_by': 'day'}).status_code, 400)

    def test_registrations_are_returned(self):
        with patch('amplitude.views.AppMetricsService') as service_cls:
            service_cls.return_value.registrations.return_value = {'group_by': 'month', 'rows': []}
            response = self.call(self.view, {'group_by': 'month'})

        self.assertEqual(response.status_code, 200)
        service_cls.return_value.registrations.assert_called_once_with('month', refresh=False)

    def test_tickets_source_failure_becomes_bad_gateway(self):
        with patch('amplitude.views.AppMetricsService') as service_cls:
            service_cls.return_value.tickets.side_effect = RuntimeError('BigData unavailable')
            response = self.call(self.tickets_view)

        self.assertEqual(response.status_code, 502)
