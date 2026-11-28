"""Exercise the host-published ports from a bounded host-network probe."""
import json
import os
import urllib.error
import urllib.request

PHASE = "configuration"


def main():
    global PHASE
    api_port = int(os.environ.get("WINEBOT_API_PORT", "8000"))
    viewer_port = int(os.environ.get("WINEBOT_VIEWER_PORT", "6080"))
    assert 1 <= api_port <= 65535 and 1 <= viewer_port <= 65535
    req = urllib.request.Request(
        f"http://127.0.0.1:{api_port}/health/runtime",
        headers={"X-API-Key": os.environ["WINEBOT_API_READONLY_TOKEN"]},
    )
    PHASE = "api_connect"
    with urllib.request.urlopen(req, timeout=10) as response:
        assert response.status == 200
        discovery = json.loads(response.read(65536))
    PHASE = "api_contract"
    assert discovery["contract"] == "winebot.runtime/1"
    assert discovery["mode"] == os.environ["WINEBOT_RUNTIME_MODE"]
    assert discovery["source_revision"] == os.environ["CANDIDATE_SOURCE_SHA"]
    print("WINE11_CANDIDATE_HOST phase=api result=pass", flush=True)
    PHASE = "viewer_connect"
    with urllib.request.urlopen(f"http://127.0.0.1:{viewer_port}/vnc.html", timeout=10) as response:
        PHASE = "viewer_content"
        assert response.status == 200 and b"noVNC" in response.read(1048576)
    print("WINE11_CANDIDATE_HOST phase=viewer result=pass", flush=True)


try:
    main()
except Exception as exc:
    category = type(exc).__name__
    if category not in {"HTTPError", "URLError", "TimeoutError", "ConnectionRefusedError",
                        "AssertionError", "KeyError", "ValueError", "JSONDecodeError"}:
        category = "Exception"
    status = exc.code if isinstance(exc, urllib.error.HTTPError) else 0
    errno = getattr(getattr(exc, "reason", None), "errno", 0) or 0
    errno = errno if isinstance(errno, int) else 0
    print(f"WINE11_CANDIDATE_HOST phase={PHASE} category={category} status={status} errno={errno} result=fail", flush=True)
    raise SystemExit(1) from None
print("WINE11_CANDIDATE_HOST result=pass")
