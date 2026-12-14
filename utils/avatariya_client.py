import logging
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Iterable, List, Optional

import requests
from requests import HTTPError
from django.conf import settings

logger = logging.getLogger(__name__)


class AvatariyaClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        bearer_token: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        phones_batch_size: Optional[int] = None,
    ) -> None:
        self.base_url = (base_url or settings.AVATARIYA_BASE_URL).rstrip('/')
        self.bearer_token = bearer_token or settings.AVATARIYA_BEARER_TOKEN
        self.timeout_seconds = timeout_seconds or settings.AVATARIYA_TIMEOUT_SECONDS
        self.phones_batch_size = phones_batch_size or settings.AVATARIYA_PHONES_BATCH_SIZE

    def visit_search_by_date_phones(self, start_date: str, end_date: str, phones: List[str]) -> Dict:
        if not self.bearer_token:
            raise ValueError('AVATARIYA_BEARER_TOKEN must be set')

        payload = {
            'start_date': start_date,
            'end_date': end_date,
            'phones': phones,
        }

        response = requests.post(
            f'{self.base_url}/visit-search-by-date-phones/',
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        return response.json()

    def visit_search_all_by_date_phones(self, start_date: str, end_date: str, phones: List[str]) -> List[Dict]:
        unique_phones = list(dict.fromkeys(phones))
        if not unique_phones:
            return []

        results: List[Dict] = []
        for phone_chunk in self._chunked(unique_phones, self.phones_batch_size):
            payload = {
                'start_date': start_date,
                'end_date': end_date,
                'phones': phone_chunk,
            }
            data = self.visit_search_by_date_phones(start_date=start_date, end_date=end_date, phones=phone_chunk)
            results.extend(self._collect_results_with_pagination(data, payload=payload))

        return results

    def get_mobile_tickets_analytics(self, group_by: str, start_date: str, end_date: str, timeout_seconds: int = 90) -> Dict:
        """Билеты из мобильного приложения по неделям/месяцам (Казахстан и Узбекистан)."""
        if not self.bearer_token:
            raise ValueError('AVATARIYA_BEARER_TOKEN must be set')

        response = requests.get(
            f'{self.base_url}/analytics/mobile-tickets/',
            params={'group_by': group_by, 'start_date': start_date, 'end_date': end_date},
            headers=self._headers(),
            timeout=max(self.timeout_seconds, timeout_seconds),
        )
        self._raise_for_status(response)
        return response.json()

    def get_coupon_analytics(self, group_by: str, start_date: str, end_date: str, timeout_seconds: int = 90) -> Dict:
        """Купоны выбранных маркетинговых акций по дням/неделям/месяцам (Казахстан и Узбекистан)."""
        if not self.bearer_token:
            raise ValueError('AVATARIYA_BEARER_TOKEN must be set')

        response = requests.get(
            f'{self.base_url}/analytics/coupons/',
            params={'group_by': group_by, 'start_date': start_date, 'end_date': end_date},
            headers=self._headers(),
            timeout=max(self.timeout_seconds, timeout_seconds),
        )
        self._raise_for_status(response)
        return response.json()

    def get_visit_cohorts(self, segment: str = 'new', timeout_seconds: int = 300) -> Dict:
        """Когорты гостей по месяцу первого визита и возвраты (Казахстан, Узбекистан, все).

        segment='new' — новые гости и их второй визит; segment='bonus' — гости, которые тратят бонусы,
        и их повторная трата; segment='coupon' — гости, которым выдали купон, и их приход в парк в следующие дни;
        segment='coupon_used' — те же гости, но возврат — первое применение купона (день выдачи входит);
        segment='app' — гости, которые приходят через мобильное приложение (галочка приложения и начисление бонусов в тот день);
        segment='all_guests' — все гости, новые и бывавшие раньше: месяц первого визита с января 2026 и следующий визит;
        segments 'bonus_all', 'coupon_all', 'coupon_used_all', 'app_all' — те же когорты бонусов, купонов, применения купонов и приложения для всех гостей,
        в том числе тех, кто делал это и до 2026 года.
        """
        if not self.bearer_token:
            raise ValueError('AVATARIYA_BEARER_TOKEN must be set')

        response = requests.get(
            f'{self.base_url}/analytics/visit-cohorts/',
            params={'segment': segment},
            headers=self._headers(),
            timeout=max(self.timeout_seconds, timeout_seconds),
        )
        self._raise_for_status(response)
        return response.json()

    def get_kids_by_dob_day(self, dob_day: str) -> List[Dict]:
        """Return all kids with the given birthday day (format: 'DD-MM', e.g. '16-02')."""
        params = {'dob_day': dob_day}
        response = requests.get(
            f'{self.base_url}/kid/',
            params=params,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        first_page = response.json()
        return self._collect_get_results_with_pagination(first_page, params=params)

    def get_guest(self, guest_id: int) -> Dict:
        """Return a single guest by ID."""
        response = requests.get(
            f'{self.base_url}/guest/{guest_id}/',
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        return response.json()

    def check_employee_discount(self, phone_number: str, discount_scope: str) -> Dict:
        """Check employee discount eligibility for a given scope ('restaurant' or 'park')."""
        response = requests.get(
            f'{self.base_url}/employee-discount/check/',
            params={'phone_number': phone_number, 'discount_scope': discount_scope},
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        return response.json()

    def list_orders_read(
        self,
        *,
        guest_id: int,
        c_created_from: Optional[str] = None,
        c_created_to: Optional[str] = None,
        ordering: str = '-c_created',
        page: int = 1,
        page_size: Optional[int] = None,
    ) -> Dict:
        params: Dict[str, str] = {
            'guest': str(guest_id),
            'ordering': str(ordering),
            'page': str(max(1, int(page))),
        }
        if c_created_from:
            params['c_created_from'] = str(c_created_from)
        if c_created_to:
            params['c_created_to'] = str(c_created_to)
        if page_size is not None:
            params['page_size'] = str(max(1, int(page_size)))

        return self._get_paginated('/order/read/', params=params)

    def get_cashback_summary_current(self, guest_id: int) -> Dict:
        response = requests.get(
            f'{self.base_url}/cashback/summary/current/',
            params={'guest': str(guest_id)},
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()
        if isinstance(payload, dict):
            # Some environments return paginated format: {count, results: [{sum, burn_date, ...}]}
            if isinstance(payload.get('sum'), (int, float, str)):
                return payload

            results = payload.get('results')
            if isinstance(results, list) and results and isinstance(results[0], dict):
                return results[0]

        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            return payload[0]

        return {}

    def list_cashback_transactions(
        self,
        *,
        guest_id: int,
        transaction_date_gte: Optional[str] = None,
        transaction_date_lte: Optional[str] = None,
        page: int = 1,
        page_size: Optional[int] = None,
        ordering: str = '-transaction_date',
    ) -> Dict:
        params: Dict[str, str] = {
            'guest': str(guest_id),
            'ordering': str(ordering),
            'page': str(max(1, int(page))),
        }
        if transaction_date_gte:
            params['transaction_date_gte'] = str(transaction_date_gte)
        if transaction_date_lte:
            params['transaction_date_lte'] = str(transaction_date_lte)
        if page_size is not None:
            params['page_size'] = str(max(1, int(page_size)))

        return self._get_paginated('/cashback/', params=params)

    def get_crystal_summary(self, guest_id: int) -> Dict:
        response = requests.get(
            f'{self.base_url}/crystal/summary/',
            params={'guest': str(guest_id)},
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()
        if isinstance(payload, dict):
            if isinstance(payload.get('total_crystals'), (int, float, str)):
                return payload

            results = payload.get('results')
            if isinstance(results, list) and results and isinstance(results[0], dict):
                return results[0]

        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            return payload[0]

        return {}

    def list_crystal_transactions(
        self,
        *,
        guest_id: int,
        page: int = 1,
        page_size: Optional[int] = None,
        ordering: str = '-date',
    ) -> Dict:
        params: Dict[str, str] = {
            'guest': str(guest_id),
            'ordering': str(ordering),
            'page': str(max(1, int(page))),
        }
        if page_size is not None:
            params['page_size'] = str(max(1, int(page_size)))

        return self._get_paginated('/crystal/', params=params)

    def get_employee_by_iin(self, iin: str) -> Dict:
        """Return employee payload by IIN."""
        normalized = str(iin or '').strip()
        if not normalized:
            raise ValueError('IIN is required')

        response = requests.get(
            f'{self.base_url}/employees/{normalized}/',
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        return response.json()

    def get_position_by_guid(self, guid: str) -> Dict:
        """Return position payload by position GUID."""
        normalized = str(guid or '').strip()
        if not normalized:
            raise ValueError('Position GUID is required')

        response = requests.get(
            f'{self.base_url}/position/{normalized}/',
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        return response.json()

    def list_marketing_sales(self, search: str = '') -> List[Dict]:
        params: Dict[str, str] = {'status': 'true'}
        if search.strip():
            params['search'] = search.strip()

        response = requests.get(
            f'{self.base_url}/marketing_sale/',
            params=params,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        first_page = response.json()
        return self._collect_get_results_with_pagination(first_page, params=params)

    def list_cities(self) -> List[Dict]:
        response = requests.get(
            f'{self.base_url}/city/',
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        first_page = response.json()
        return self._collect_get_results_with_pagination(first_page, params={})

    def list_coupon_assign_marketing_sales(self) -> List[Dict]:
        response = requests.get(
            f'{self.base_url}/admin/coupon-assign/marketing-sales/',
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()

        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            results = payload.get('results')
            if isinstance(results, list):
                return results
        return []

    def assign_coupon_via_admin(
        self,
        *,
        marketing_sale_id: int,
        phone_number: str,
        amount: str,
        valid_until: str,
    ) -> Dict:
        payload = {
            'marketing_sale_id': int(marketing_sale_id),
            'phone_number': str(phone_number or '').strip(),
            'amount': str(amount or '').strip(),
            'valid_until': str(valid_until or '').strip(),
        }
        response = requests.post(
            f'{self.base_url}/admin/coupon-assign/assign/',
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        data = response.json()
        return data if isinstance(data, dict) else {}

    def list_coupons(
        self,
        *,
        marketing_sale_id: Optional[int] = None,
        status: int = 0,
        guest_is_null: bool = True,
        ordering: str = 'id',
    ) -> List[Dict]:
        params: Dict[str, str] = {
            'status': str(status),
            'ordering': ordering,
        }
        if marketing_sale_id is not None:
            params['marketing_sale'] = str(marketing_sale_id)
        if guest_is_null:
            params['guest__isnull'] = 'true'

        response = requests.get(
            f'{self.base_url}/coupon/',
            params=params,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        first_page = response.json()
        return self._collect_get_results_with_pagination(first_page, params=params)

    def list_coupons_parallel(
        self,
        *,
        marketing_sale_id: int,
        status: int = 0,
        guest_is_null: bool = True,
        ordering: str = 'id',
        max_workers: int = 12,
    ) -> List[Dict]:
        params: Dict[str, str] = {
            'marketing_sale': str(marketing_sale_id),
            'status': str(status),
            'ordering': ordering,
            'page': '1',
        }
        if guest_is_null:
            params['guest__isnull'] = 'true'

        response = requests.get(
            f'{self.base_url}/coupon/',
            params=params,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        first_page = response.json()

        if isinstance(first_page, list):
            return first_page
        if not isinstance(first_page, dict):
            return []

        first_results = list(first_page.get('results', []))
        if not first_results:
            return []

        count_value = first_page.get('count')
        try:
            total_count = int(count_value)
        except (TypeError, ValueError):
            total_count = len(first_results)

        page_size = len(first_results)
        if page_size <= 0:
            return first_results

        total_pages = max(1, math.ceil(total_count / page_size))
        if total_pages <= 1:
            return first_results

        workers = min(max_workers, total_pages - 1)
        page_results: Dict[int, List[Dict]] = {1: first_results}

        def fetch_page(page_number: int) -> List[Dict]:
            page_params = dict(params)
            page_params['page'] = str(page_number)
            page_response = requests.get(
                f'{self.base_url}/coupon/',
                params=page_params,
                headers=self._headers(),
                timeout=self.timeout_seconds,
            )
            self._raise_for_status(page_response)
            payload = page_response.json()
            if isinstance(payload, dict):
                data = payload.get('results')
                return data if isinstance(data, list) else []
            if isinstance(payload, list):
                return payload
            return []

        with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
            future_map = {
                executor.submit(fetch_page, page_number): page_number
                for page_number in range(2, total_pages + 1)
            }
            for future in as_completed(future_map):
                page_number = future_map[future]
                page_results[page_number] = future.result()

        combined: List[Dict] = []
        for page_number in range(1, total_pages + 1):
            combined.extend(page_results.get(page_number, []))

        return combined

    def iter_coupon_pages(
        self,
        *,
        marketing_sale_id: int,
        status: int = 0,
        guest_is_null: bool = True,
        ordering: str = 'id',
    ) -> Iterable[List[Dict]]:
        params: Dict[str, str] = {
            'marketing_sale': str(marketing_sale_id),
            'status': str(status),
            'ordering': ordering,
        }
        if guest_is_null:
            params['guest__isnull'] = 'true'

        response = requests.get(
            f'{self.base_url}/coupon/',
            params=params,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()

        if isinstance(payload, list):
            yield payload
            return

        if not isinstance(payload, dict):
            return

        results = payload.get('results')
        if isinstance(results, list):
            yield results

        next_url = payload.get('next')
        while next_url:
            page_response = requests.get(
                next_url,
                headers=self._headers(),
                timeout=self.timeout_seconds,
            )
            self._raise_for_status(page_response)
            page_payload = page_response.json()

            if isinstance(page_payload, dict):
                page_results = page_payload.get('results')
                if isinstance(page_results, list):
                    yield page_results
                next_url = page_payload.get('next')
                continue

            if isinstance(page_payload, list):
                yield page_payload
            break

    def count_coupons(
        self,
        *,
        marketing_sale_id: Optional[int] = None,
        status: int = 0,
        guest_is_null: bool = True,
        extra_params: Optional[Dict[str, str]] = None,
        timeout_seconds: Optional[int] = None,
    ) -> int:
        params: Dict[str, str] = {
            'status': str(status),
            'page': '1',
            'page_size': '1',
        }
        if marketing_sale_id is not None:
            params['marketing_sale'] = str(marketing_sale_id)
        if guest_is_null:
            params['guest__isnull'] = 'true'
        if extra_params:
            for key, value in extra_params.items():
                params[str(key)] = str(value)

        response = requests.get(
            f'{self.base_url}/coupon/',
            params=params,
            headers=self._headers(),
            timeout=timeout_seconds or self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()

        if isinstance(payload, dict):
            count_value = payload.get('count')
            try:
                if count_value is not None:
                    return int(count_value)
            except (TypeError, ValueError):
                pass

            results = payload.get('results')
            if isinstance(results, list):
                return len(results)
            return 0

        if isinstance(payload, list):
            return len(payload)

        return 0

    def find_guest_by_phone(self, phone_number: str) -> Optional[Dict]:
        normalized = ''.join(ch for ch in str(phone_number or '') if ch.isdigit())
        if not normalized:
            return None

        search_variants = [normalized]
        if len(normalized) == 11 and normalized.startswith('7'):
            search_variants.append(f'8{normalized[1:]}')

        for variant in search_variants:
            for params in ({'phone': variant, 'deleted': 'false'}, {'search': variant, 'deleted': 'false'}):
                response = requests.get(
                    f'{self.base_url}/guest/',
                    params=params,
                    headers=self._headers(),
                    timeout=self.timeout_seconds,
                )
                self._raise_for_status(response)
                payload = response.json()

                if isinstance(payload, dict):
                    data = payload.get('results')
                    if isinstance(data, list) and data:
                        return data[0]

        return None

    def create_cashback(self, payload: Dict) -> Dict:
        response = requests.post(
            f'{self.base_url}/cashback/',
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)

        if not response.text.strip():
            return {}

        try:
            data = response.json()
            return data if isinstance(data, dict) else {'data': data}
        except ValueError:
            return {'raw': response.text}

    def assign_coupon_to_guest(self, coupon_id: int, guest_id: int) -> Dict:
        payload = {'guest': guest_id}
        response = requests.patch(
            f'{self.base_url}/coupon/{coupon_id}/',
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)

        if not response.text.strip():
            return {}

        try:
            return response.json()
        except ValueError:
            return {}

    def _collect_get_results_with_pagination(self, first_page: Dict, params: Dict) -> List[Dict]:
        if isinstance(first_page, list):
            return first_page

        if not isinstance(first_page, dict):
            return []

        results = list(first_page.get('results', []))
        next_url = first_page.get('next')

        while next_url:
            response = requests.get(
                next_url,
                headers=self._headers(),
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            page = response.json()
            results.extend(page.get('results', []))
            next_url = page.get('next')

        return results

    def _collect_results_with_pagination(self, first_page: Dict, payload: Dict) -> List[Dict]:
        results = list(first_page.get('results', []))
        next_url = first_page.get('next')

        while next_url:
            response = requests.post(
                next_url,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            page = response.json()
            results.extend(page.get('results', []))
            next_url = page.get('next')

        return results

    def _get_paginated(self, path: str, params: Optional[Dict[str, str]] = None) -> Dict:
        response = requests.get(
            f'{self.base_url}{path}',
            params=params or {},
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        self._raise_for_status(response)
        payload = response.json()

        if isinstance(payload, dict):
            results = payload.get('results')
            raw_count = payload.get('count')
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                count = len(results) if isinstance(results, list) else 0
            return {
                'count': count,
                'next': payload.get('next'),
                'previous': payload.get('previous'),
                'results': results if isinstance(results, list) else [],
            }

        if isinstance(payload, list):
            return {
                'count': len(payload),
                'next': None,
                'previous': None,
                'results': payload,
            }

        return {'count': 0, 'next': None, 'previous': None, 'results': []}

    def _chunked(self, items: List[str], size: int) -> Iterable[List[str]]:
        if size <= 0:
            size = 100

        for index in range(0, len(items), size):
            yield items[index:index + size]

    def _raise_for_status(self, response: requests.Response) -> None:
        try:
            response.raise_for_status()
        except HTTPError as exc:
            detail = response.text.strip()
            logger.warning(
                'avatariya_api_error',
                extra={'status_code': response.status_code, 'url': response.url, 'detail': detail[:500]},
            )
            if detail:
                raise ValueError(f'Avatariya API error: {detail}') from exc
            raise ValueError('Avatariya API request failed') from exc

    def _headers(self) -> Dict[str, str]:
        return {
            'Authorization': f'Bearer {self.bearer_token}',
            'Content-Type': 'application/json',
        }
