import gzip
import json
import zipfile
from datetime import date, datetime
from io import BytesIO
from typing import Dict, Iterator, List, Optional
from urllib.parse import urlsplit

import requests
from django.conf import settings


class AmplitudeExportClient:
    def __init__(self) -> None:
        self.url = settings.AMPLITUDE_EXPORT_URL
        self.api_key = settings.AMPLITUDE_API_KEY
        self.secret_key = settings.AMPLITUDE_SECRET_KEY
        self.timeout = settings.AMPLITUDE_TIMEOUT_SECONDS

    def fetch_events(self, start: datetime, end: datetime, timeout: Optional[int] = None) -> Iterator[dict]:
        if not self.api_key or not self.secret_key:
            raise ValueError('AMPLITUDE_API_KEY and AMPLITUDE_SECRET_KEY must be set')

        params = {
            'start': start.strftime('%Y%m%dT%H'),
            'end': end.strftime('%Y%m%dT%H'),
        }
        response = requests.get(
            self.url,
            params=params,
            auth=(self.api_key, self.secret_key),
            timeout=timeout or self.timeout,
        )
        response.raise_for_status()

        content = response.content

        if zipfile.is_zipfile(BytesIO(content)):
            with zipfile.ZipFile(BytesIO(content)) as archive:
                for filename in archive.namelist():
                    with archive.open(filename) as file_handle:
                        payload = file_handle.read()
                        for line in self._iter_json_lines(payload):
                            yield json.loads(line)
            return

        for line in self._iter_json_lines(content):
            yield json.loads(line)

    def _iter_json_lines(self, payload: bytes) -> Iterator[str]:
        if payload[:2] == b'\x1f\x8b':
            payload = gzip.decompress(payload)

        for raw_line in payload.splitlines():
            line = raw_line.decode('utf-8').strip()
            if line:
                yield line


class AmplitudeDashboardClient:
    """Read-only Amplitude Dashboard REST API: event types and event counts over a date range."""

    def __init__(self) -> None:
        parts = urlsplit(settings.AMPLITUDE_EXPORT_URL)
        self.base_url = f'{parts.scheme}://{parts.netloc}/api/2'
        self.api_key = settings.AMPLITUDE_API_KEY
        self.secret_key = settings.AMPLITUDE_SECRET_KEY
        self.timeout = settings.AMPLITUDE_TIMEOUT_SECONDS

    def _get(self, path: str, params: Optional[dict] = None, timeout: Optional[int] = None) -> dict:
        if not self.api_key or not self.secret_key:
            raise ValueError('AMPLITUDE_API_KEY and AMPLITUDE_SECRET_KEY must be set')
        response = requests.get(
            f'{self.base_url}/{path}',
            params=params,
            auth=(self.api_key, self.secret_key),
            timeout=timeout or max(self.timeout, 60),
        )
        response.raise_for_status()
        return response.json()

    def list_events(self) -> List[Dict]:
        """Every event type with this week's total: [{'name': ..., 'totals': int, 'deleted': bool, 'hidden': bool}]."""
        return [
            {
                'name': item.get('value') or item.get('name') or '',
                'totals': int(item.get('totals') or 0),
                'deleted': bool(item.get('deleted')),
                'hidden': bool(item.get('hidden')),
            }
            for item in self._get('events/list').get('data') or []
        ]

    def event_total(self, event_type: str, start: date, end: date) -> int:
        """How many times the event happened from start to end, both days included."""
        data = self._get(
            'events/segmentation',
            params={
                'e': json.dumps({'event_type': event_type}),
                'start': start.strftime('%Y%m%d'),
                'end': end.strftime('%Y%m%d'),
                'm': 'totals',
                'i': 1,
            },
        ).get('data') or {}
        series = data.get('series') or [[]]
        return int(sum(value or 0 for value in series[0]))
