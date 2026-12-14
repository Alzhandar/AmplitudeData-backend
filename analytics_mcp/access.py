"""Access by a secret link: https://<host>/<key>/mcp. One key per person, so one person can be switched off alone."""
import hmac
import logging
import re
from contextvars import ContextVar
from typing import Dict, Optional

logger = logging.getLogger(__name__)

MIN_KEY_LENGTH = 24
NAME_PATTERN = re.compile(r'^[a-z0-9_-]{1,32}$')
KEY_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')
MCP_PATH = 'mcp'
HEALTH_PATH = '/health'

# The name of the person whose link was used for the current request; only for the log.
caller: ContextVar[str] = ContextVar('analytics_mcp_caller', default='')


class AccessConfigError(ValueError):
    """MCP_ACCESS_KEYS is missing or wrong; the server must not start without working keys."""


def parse_keys(raw: str) -> Dict[str, str]:
    """'anna:KEY1,boris:KEY2' becomes {'anna': 'KEY1', 'boris': 'KEY2'}; the key is the secret part of the link."""
    keys: Dict[str, str] = {}
    for item in (raw or '').split(','):
        item = item.strip()
        if not item:
            continue
        name, separator, key = item.partition(':')
        name, key = name.strip(), key.strip()
        if not separator or not NAME_PATTERN.match(name):
            raise AccessConfigError('MCP_ACCESS_KEYS: each item must look like name:key, the name in a-z, 0-9, _ or -.')
        if len(key) < MIN_KEY_LENGTH or not KEY_PATTERN.match(key):
            raise AccessConfigError(
                f'MCP_ACCESS_KEYS: the key of "{name}" must be at least {MIN_KEY_LENGTH} characters of A-Z, a-z, 0-9, _ or -.'
            )
        if name in keys or key in keys.values():
            raise AccessConfigError(f'MCP_ACCESS_KEYS: the name or the key of "{name}" is used twice.')
        keys[name] = key
    if not keys:
        raise AccessConfigError('MCP_ACCESS_KEYS is empty: set at least one name:key pair.')
    return keys


def _match(keys: Dict[str, str], presented: str) -> Optional[str]:
    """The name whose key was presented. Every key is compared, so the time does not tell which one is close."""
    found = None
    for name, key in keys.items():
        if hmac.compare_digest(key.encode(), presented.encode()):
            found = name
    return found


async def _reply(send, status: int, body: bytes) -> None:
    await send(
        {
            'type': 'http.response.start',
            'status': status,
            'headers': [(b'content-type', b'text/plain; charset=utf-8'), (b'cache-control', b'no-store')],
        }
    )
    await send({'type': 'http.response.body', 'body': body})


class SecretLinkMiddleware:
    """Lets only /<key>/mcp through, as /mcp. Any other address answers 404 and never says why."""

    def __init__(self, app, keys: Dict[str, str]) -> None:
        self.app = app
        self.keys = keys

    async def __call__(self, scope, receive, send) -> None:
        if scope['type'] == 'lifespan':
            await self.app(scope, receive, send)
            return
        if scope['type'] != 'http':
            return
        path = scope['path']
        if path == HEALTH_PATH:
            await _reply(send, 200, b'ok')
            return

        parts = path.split('/')
        name = _match(self.keys, parts[1]) if len(parts) >= 3 and parts[2] == MCP_PATH else None
        if name is None:
            # Not the path, the key or the host: the secret part of the link must never reach the log.
            logger.warning('Analytics MCP request without a valid key')
            await _reply(send, 404, b'Not found')
            return

        inner_path = '/' + '/'.join(parts[2:])
        token = caller.set(name)
        try:
            await self.app(dict(scope, path=inner_path, raw_path=inner_path.encode(), root_path=''), receive, send)
        finally:
            caller.reset(token)
