import base64
import csv
import io
import json
import logging
import time
from datetime import date
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

STORAGE_API = 'https://storage.googleapis.com/storage/v1'
READ_ONLY_SCOPE = 'https://www.googleapis.com/auth/devstorage.read_only'
TOKEN_LIFETIME_SECONDS = 60 * 60
TOKEN_REFRESH_MARGIN_SECONDS = 120
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3


class GooglePlayError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class GooglePlayNotConfigured(GooglePlayError):
    pass


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _decode_report(raw: bytes) -> str:
    """Google writes the monthly statistics CSV in UTF-16 (with a byte order mark); be lenient about it."""
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return raw.decode('utf-16')
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('utf-16', errors='replace')


class GooglePlayReportsClient:
    """Read-only client of the Google Play statistics reports kept in the developer account's Cloud Storage bucket.

    It signs in as a service account that has only the «View app information and download bulk reports» right in
    Play Console, and asks Cloud Storage for the monthly «installs» file of the app.
    """

    def __init__(
        self,
        service_account_path: Optional[str] = None,
        bucket: Optional[str] = None,
        package_name: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.service_account_path = (
            service_account_path if service_account_path is not None else settings.GOOGLE_PLAY_SERVICE_ACCOUNT_PATH
        )
        self.bucket = bucket if bucket is not None else settings.GOOGLE_PLAY_REPORTS_BUCKET
        self.package_name = package_name if package_name is not None else settings.GOOGLE_PLAY_PACKAGE_NAME
        self.timeout_seconds = timeout_seconds or settings.GOOGLE_PLAY_TIMEOUT_SECONDS
        self.session = session or requests.Session()
        self._account: Optional[Dict[str, Any]] = None
        self._private_key = None
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    @property
    def configured(self) -> bool:
        return all([self.service_account_path, self.bucket, self.package_name])

    # ---- authorisation -------------------------------------------------

    def _load_account(self) -> Dict[str, Any]:
        if self._account is None:
            try:
                with open(self.service_account_path, 'r', encoding='utf-8') as key_file:
                    account = json.load(key_file)
            except (OSError, ValueError) as exc:
                raise GooglePlayError(f'service_account_unreadable: {exc.__class__.__name__}') from exc
            fields = account if isinstance(account, dict) else {}
            missing = [field for field in ('client_email', 'private_key', 'token_uri') if not fields.get(field)]
            if missing:
                raise GooglePlayError(f'service_account_incomplete: {", ".join(missing)}')
            self._account = account
        return self._account

    def _sign(self, signing_input: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        if self._private_key is None:
            try:
                self._private_key = serialization.load_pem_private_key(
                    self._load_account()['private_key'].encode(), password=None
                )
            except ValueError as exc:
                raise GooglePlayError('service_account_key_invalid') from exc
        return self._private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())

    def _access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        if not self.configured:
            raise GooglePlayNotConfigured('google_play_not_configured')

        account = self._load_account()
        claims = {
            'iss': account['client_email'],
            'scope': READ_ONLY_SCOPE,
            'aud': account['token_uri'],
            'iat': int(now),
            'exp': int(now) + TOKEN_LIFETIME_SECONDS,
        }
        signing_input = (
            _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
            + '.'
            + _b64url(json.dumps(claims, separators=(',', ':')).encode())
        )
        assertion = signing_input + '.' + _b64url(self._sign(signing_input.encode()))
        try:
            response = self.session.post(
                account['token_uri'],
                data={'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': assertion},
                timeout=self.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise GooglePlayError(f'token_request_failed: {exc}') from exc
        if response.status_code >= 400:
            raise GooglePlayError(f'token_http_{response.status_code}: {response.text[:200]}', status=response.status_code)
        self._token = response.json()['access_token']
        self._token_expires_at = now + TOKEN_LIFETIME_SECONDS
        return self._token

    # ---- transport -----------------------------------------------------

    def _get(self, url: str, params: Optional[Dict[str, Any]] = None) -> requests.Response:
        headers = {'Authorization': f'Bearer {self._access_token()}'}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self.session.get(url, params=params, headers=headers, timeout=self.timeout_seconds)
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise GooglePlayError(f'request_failed: {exc}') from exc
                time.sleep(2 * attempt)
                continue
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                time.sleep(2 * attempt)
                continue
            return response
        raise GooglePlayError('request_failed')  # pragma: no cover

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        if response.status_code < 400:
            return
        detail = response.text[:300]
        try:
            detail = (response.json().get('error') or {}).get('message') or detail
        except ValueError:
            pass
        raise GooglePlayError(f'http_{response.status_code}: {detail}', status=response.status_code)

    # ---- reports -------------------------------------------------------

    def installs_report_name(self, month: date, dimension: str = 'overview') -> str:
        return f'stats/installs/installs_{self.package_name}_{month:%Y%m}_{dimension}.csv'

    def installs_rows(self, month: date, dimension: str = 'overview') -> Optional[List[Dict[str, str]]]:
        """Daily rows of the month's «installs» report (`overview`, or `country` for a row per day and country).

        None when Google has no file for that month.

        A file for a month appears in the first days of it and is extended every day, so the current month is
        normally there but a month before the app launched is not.
        """
        url = f'{STORAGE_API}/b/{self.bucket}/o/{quote(self.installs_report_name(month, dimension), safe="")}'
        response = self._get(url, {'alt': 'media'})
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        return list(csv.DictReader(io.StringIO(_decode_report(response.content))))
