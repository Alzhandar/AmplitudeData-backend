import base64
import gzip
import json
import logging
import time
from datetime import date
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

API_BASE = 'https://api.appstoreconnect.apple.com'
TOKEN_LIFETIME_SECONDS = 15 * 60
TOKEN_REFRESH_MARGIN_SECONDS = 60
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3

# Product type identifiers of the Sales and Trends report. Its «redownload» types (3, 3F, 3T) also hold the restores
# of the app on a new or reset device, which the analytics report and the App Store Connect console count apart from
# redownloads, so only the first-time types are read from it.
FIRST_TIME_DOWNLOAD_TYPES = frozenset({'1', '1F', '1T', 'F1'})

# Access types of an analytics report request that deliver data: the running one, and a one-off copy of the history.
ANALYTICS_REQUEST_TYPES = ('ONGOING', 'ONE_TIME_SNAPSHOT')


class AppStoreConnectError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class AppStoreConnectNotConfigured(AppStoreConnectError):
    pass


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _parse_tsv(raw: bytes) -> List[Dict[str, str]]:
    lines = raw.decode('utf-8', errors='replace').strip().split('\n')
    if not lines or not lines[0]:
        return []
    header = lines[0].split('\t')
    return [dict(zip(header, line.split('\t'))) for line in lines[1:] if line.strip()]


class AppStoreConnectClient:
    """Read-only client of the App Store Connect API: sales reports and analytics report instances."""

    def __init__(
        self,
        issuer_id: Optional[str] = None,
        key_id: Optional[str] = None,
        private_key_path: Optional[str] = None,
        vendor_number: Optional[str] = None,
        app_id: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.issuer_id = issuer_id if issuer_id is not None else settings.APP_STORE_CONNECT_ISSUER_ID
        self.key_id = key_id if key_id is not None else settings.APP_STORE_CONNECT_KEY_ID
        self.private_key_path = private_key_path if private_key_path is not None else settings.APP_STORE_CONNECT_PRIVATE_KEY_PATH
        self.vendor_number = vendor_number if vendor_number is not None else settings.APP_STORE_CONNECT_VENDOR_NUMBER
        self.app_id = app_id if app_id is not None else settings.APP_STORE_CONNECT_APP_ID
        self.timeout_seconds = timeout_seconds or settings.APP_STORE_CONNECT_TIMEOUT_SECONDS
        self.session = session or requests.Session()
        self._private_key = None
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    @property
    def configured(self) -> bool:
        return all([self.issuer_id, self.key_id, self.private_key_path, self.vendor_number, self.app_id])

    # ---- authorisation -------------------------------------------------

    def _load_private_key(self):
        if self._private_key is None:
            from cryptography.hazmat.primitives import serialization

            try:
                with open(self.private_key_path, 'rb') as key_file:
                    self._private_key = serialization.load_pem_private_key(key_file.read(), password=None)
            except (OSError, ValueError) as exc:
                raise AppStoreConnectError(f'private_key_unreadable: {exc}') from exc
        return self._private_key

    def _sign(self, signing_input: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        der = self._load_private_key().sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return r.to_bytes(32, 'big') + s.to_bytes(32, 'big')

    def _bearer_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        if not self.configured:
            raise AppStoreConnectNotConfigured('app_store_connect_not_configured')
        header = {'alg': 'ES256', 'kid': self.key_id, 'typ': 'JWT'}
        payload = {
            'iss': self.issuer_id,
            'iat': int(now),
            'exp': int(now) + TOKEN_LIFETIME_SECONDS,
            'aud': 'appstoreconnect-v1',
        }
        signing_input = (
            _b64url(json.dumps(header, separators=(',', ':')).encode())
            + '.'
            + _b64url(json.dumps(payload, separators=(',', ':')).encode())
        )
        self._token = signing_input + '.' + _b64url(self._sign(signing_input.encode()))
        self._token_expires_at = now + TOKEN_LIFETIME_SECONDS
        return self._token

    # ---- transport -----------------------------------------------------

    def _get(
        self,
        path_or_url: str,
        params: Optional[Dict[str, Any]] = None,
        accept: str = 'application/json',
        authorised: bool = True,
    ) -> requests.Response:
        url = path_or_url if path_or_url.startswith('http') else API_BASE + path_or_url
        headers = {'Accept': accept}
        if authorised:
            headers['Authorization'] = f'Bearer {self._bearer_token()}'

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self.session.get(url, params=params, headers=headers, timeout=self.timeout_seconds)
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise AppStoreConnectError(f'request_failed: {exc}') from exc
                time.sleep(2 * attempt)
                continue
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                time.sleep(2 * attempt)
                continue
            return response
        raise AppStoreConnectError('request_failed')  # pragma: no cover

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        if response.status_code < 400:
            return
        detail = response.text[:300]
        try:
            errors = response.json().get('errors') or []
            detail = '; '.join(f"{item.get('code')}: {item.get('detail') or item.get('title')}" for item in errors) or detail
        except ValueError:
            pass
        raise AppStoreConnectError(f'http_{response.status_code}: {detail}', status=response.status_code)

    def _json(self, path_or_url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        response = self._get(path_or_url, params)
        self._raise_for_status(response)
        return response.json()

    # ---- sales and trends ----------------------------------------------

    def sales_report(self, day: date) -> Optional[List[Dict[str, str]]]:
        """Rows of the daily summary sales report, or None when there is no report for that day.

        Apple answers 404 for a day that is not published yet and 410 for a day older than the 365 days it keeps.
        """
        response = self._get(
            '/v1/salesReports',
            {
                'filter[frequency]': 'DAILY',
                'filter[reportType]': 'SALES',
                'filter[reportSubType]': 'SUMMARY',
                'filter[vendorNumber]': self.vendor_number,
                'filter[reportDate]': day.isoformat(),
                'filter[version]': '1_1',
            },
            accept='application/a-gzip',
        )
        if response.status_code in (404, 410):
            return None
        self._raise_for_status(response)
        return _parse_tsv(gzip.decompress(response.content))

    # ---- analytics reports ---------------------------------------------

    def analytics_request_ids(self) -> List[str]:
        """Analytics report requests of the app that still deliver data: the ongoing one and any history snapshot."""
        data = self._json(f'/v1/apps/{self.app_id}/analyticsReportRequests')
        ids: List[str] = []
        for item in data.get('data') or []:
            attributes = item.get('attributes') or {}
            if attributes.get('accessType') in ANALYTICS_REQUEST_TYPES and not attributes.get('stoppedDueToInactivity'):
                ids.append(item['id'])
        return ids

    def analytics_report_id(self, request_id: str, name: str) -> Optional[str]:
        data = self._json(f'/v1/analyticsReportRequests/{request_id}/reports', {'filter[name]': name})
        reports = data.get('data') or []
        return reports[0]['id'] if reports else None

    def daily_instances(self, report_id: str) -> List[Dict[str, Any]]:
        """Daily instances of a report, newest first, as {'id', 'processing_date'}."""
        instances: List[Dict[str, Any]] = []
        url: Optional[str] = f'/v1/analyticsReports/{report_id}/instances'
        params: Optional[Dict[str, Any]] = {'filter[granularity]': 'DAILY', 'limit': 200}
        while url:
            data = self._json(url, params)
            for item in data.get('data') or []:
                processing_date = (item.get('attributes') or {}).get('processingDate')
                if processing_date:
                    instances.append({'id': item['id'], 'processing_date': date.fromisoformat(processing_date)})
            url = (data.get('links') or {}).get('next')
            params = None
        instances.sort(key=lambda item: item['processing_date'], reverse=True)
        return instances

    def instance_rows(self, instance_id: str) -> List[Dict[str, str]]:
        data = self._json(f'/v1/analyticsReportInstances/{instance_id}/segments')
        rows: List[Dict[str, str]] = []
        for segment in data.get('data') or []:
            segment_url = (segment.get('attributes') or {}).get('url')
            if not segment_url:
                continue
            # The segment link is pre-signed: sending the bearer token to it would be refused.
            response = self._get(segment_url, accept='application/gzip', authorised=False)
            self._raise_for_status(response)
            rows.extend(_parse_tsv(gzip.decompress(response.content)))
        return rows
