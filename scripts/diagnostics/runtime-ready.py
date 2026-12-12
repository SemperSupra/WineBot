#!/usr/bin/env python3
"""Readiness for the disposable image: HTTP reachability alone is insufficient."""

import json
import sys
import urllib.request
from pathlib import Path


def main() -> int:
    try:
        token = Path("/tmp/winebot_api_token").read_text().strip()
        if not token:
            return 1
        request = urllib.request.Request(
            "http://127.0.0.1:8000/health", headers={"X-API-Key": token}
        )
        with urllib.request.urlopen(request, timeout=7) as response:
            data = json.loads(response.read(262145))
        return 0 if data.get("status") == "ok" and data.get("invariants_ok") is True else 1
    except (OSError, ValueError, AttributeError):
        # Never put a token, hostname, URL, or raw service response in health logs.
        return 1


if __name__ == "__main__":
    sys.exit(main())
