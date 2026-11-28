"""Exercise the host-published ports from a bounded host-network probe."""
import json
import os
import urllib.request


def main():
    api_port = int(os.environ.get("WINEBOT_API_PORT", "8000"))
    viewer_port = int(os.environ.get("WINEBOT_VIEWER_PORT", "6080"))
    assert 1 <= api_port <= 65535 and 1 <= viewer_port <= 65535
    req = urllib.request.Request(
        f"http://127.0.0.1:{api_port}/health/runtime",
        headers={"X-API-Key": os.environ["WINEBOT_API_READONLY_TOKEN"]},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        assert response.status == 200
        discovery = json.loads(response.read(65536))
    assert discovery["contract"] == "winebot.runtime/1"
    assert discovery["mode"] == os.environ["WINEBOT_RUNTIME_MODE"]
    assert discovery["source_revision"] == os.environ["CANDIDATE_SOURCE_SHA"]
    with urllib.request.urlopen(f"http://127.0.0.1:{viewer_port}/vnc.html", timeout=10) as response:
        assert response.status == 200 and b"noVNC" in response.read(1048576)


try:
    main()
except Exception:
    print("WINE11_CANDIDATE_HOST result=fail", flush=True)
    raise SystemExit(1) from None
print("WINE11_CANDIDATE_HOST result=pass")
