"""Start the analytics MCP server: python -m analytics_mcp."""
import os

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
django.setup()

import uvicorn  # noqa: E402

from analytics_mcp.access import parse_keys  # noqa: E402
from analytics_mcp.server import build_app  # noqa: E402


def main() -> None:
    keys = parse_keys(os.getenv('MCP_ACCESS_KEYS', ''))
    # No access log: the secret key is part of every address.
    uvicorn.run(
        build_app(keys),
        host=os.getenv('MCP_HOST', '0.0.0.0'),
        port=int(os.getenv('MCP_PORT', '8002')),
        access_log=False,
    )


if __name__ == '__main__':
    main()
