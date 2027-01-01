#!/usr/bin/env python3
"""Exercise the actual dashboard DOM against synthetic local browser fixtures.

No Wine runtime, remote desktop service, credentials or user files are accessed.
Every request is fulfilled in memory. Screenshots visibly identify the fixture;
they establish browser presentation only, never Wine or assistive-tech acceptance.
"""

import argparse
import base64
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DISPLAY = r"""
export default class FixtureDisplay extends EventTarget {
  constructor(container) {
    super();
    this.container = container;
    (window.fixtureDisplays ||= []).push(this);
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1280;
    this.canvas.height = 720;
    this.canvas.tabIndex = 0;
    this.canvas.setAttribute("aria-label", "Synthetic UI fixture; no Wine runtime");
    container.appendChild(this.canvas);
    const ctx = this.canvas.getContext("2d");
    ctx.fillStyle = "#f3f5f7"; ctx.fillRect(0, 0, 1280, 720);
    ctx.fillStyle = "#263746"; ctx.fillRect(0, 0, 1280, 44);
    ctx.font = "18px sans-serif"; ctx.fillStyle = "#ffffff";
    ctx.fillText("UI layout fixture — no Wine runtime", 24, 29);
    ctx.fillStyle = "#24313c"; ctx.font = "24px sans-serif";
    ctx.fillText("Desktop canvas: 1280 × 720", 40, 110);
    ctx.font = "18px sans-serif";
    ctx.fillText("Viewer controls must stay outside this pixel area.", 40, 155);
    for (let x = 40; x < 1240; x += 100) {
      ctx.strokeStyle = "#bbc8d3"; ctx.strokeRect(x, 210, 80, 80);
    }
    this.resizeObserver = new ResizeObserver(() => this.fit());
    this.resizeObserver.observe(container);
    setTimeout(() => this.dispatchEvent(new Event("connect")), 10);
  }
  set scaleViewport(value) { this.scaled = value; this.fit(); }
  set clipViewport(value) {
    this.clipped = value;
    this.container.style.overflow = value ? "hidden" : "auto";
    this.fit();
  }
  fit() {
    const scale = this.scaled ? Math.min(this.container.clientWidth / 1280, this.container.clientHeight / 720) : 1;
    this.canvas.style.width = `${1280 * scale}px`;
    this.canvas.style.height = `${720 * scale}px`;
    // Reproduce the observable failure when a client crops instead of scrolling.
    this.canvas.style.maxWidth = this.clipped ? "100%" : "none";
    this.canvas.style.maxHeight = this.clipped ? "100%" : "none";
  }
  focus() {}
  disconnect() { this.resizeObserver.disconnect(); }
  sendCredentials() {}
}
"""


# Exact synthetic request contract, separate from the production API contract.
READ_REQUESTS = {
    "/ui/": "", "/ui/index.html": "", "/ui/core/rfb.js": "",
    "/version": "", "/health": "", "/health/runtime": "", "/health/x11": "",
    "/health/windows": "", "/health/recording": "", "/health/storage": "",
    "/lifecycle/status": "", "/lifecycle/events": "limit=6",
    "/sessions": "limit=3", "/sessions/ui-fixture/control": "",
    "/sessions/ui-fixture/artifacts": "", "/input/trace/client/status": "",
    "/input/events": "limit=1&origin=agent",
    "/screenshot": "", "/sessions/ui-fixture/artifacts/synthetic.png": "",
}

# Original constant 1×1 PNG fixture; no real desktop data.
SCREENSHOT = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)


def fixture_status(method, url):
    if url.scheme != "http" or url.netloc != "winebot.test":
        return 403
    if method == "POST" and url.path == "/input/mouse/click":
        return 400 if url.query else 200
    if method != "GET":
        return 405
    if url.path not in READ_REQUESTS:
        return 404
    return 200 if url.query == READ_REQUESTS[url.path] else 400


def check_fixture_contract():
    cases = [
        ("GET", "/health", 200),
        ("GET", "/sessions?limit=3", 200),
        ("GET", "/input/events?limit=1&origin=agent", 200),
        ("GET", "/sessions/ui-fixture/artifacts", 200),
        ("POST", "/input/mouse/click", 200),
        ("GET", "/unrecognized", 404),
        ("GET", "/sessions/other/artifacts", 404),
        ("GET", "/sessions/other/control", 404),
        ("GET", "/sessions", 400),
        ("GET", "/sessions?limit=3&limit=3", 400),
        ("GET", "/input/events?limit=1&origin=human", 400),
        ("POST", "/input/mouse/click?extra=1", 400),
        ("DELETE", "/health", 405),
        ("HEAD", "/health", 405),
    ]
    for method, path, expected in cases:
        assert fixture_status(method, urlsplit("http://winebot.test" + path)) == expected
    assert fixture_status("GET", urlsplit("https://example.invalid/health")) == 403
    print("UI_EVIDENCE_SCOPE=synthetic_route_contract_controls_pass")


def fixture_response(path, mode="runtime"):
    """Use only constant fixture data, with no credential or host discovery."""
    if path == "/version":
        return {"version": "UI fixture"}
    if path == "/health/runtime":
        return {
            "contract": "winebot.runtime/1", "mode": mode,
            "source_revision": "a" * 40,
            "release_channel": "candidate" if mode else "unknown",
            "wininspect": {"state": "disabled" if mode == "runtime" else "not-installed"},
        }
    if path == "/health/x11":
        return {"connected": True}
    if path == "/health/windows":
        return {"count": 1, "windows": [{"id": 1, "title": "UI fixture"}]}
    if path == "/health/recording":
        return {"enabled": mode == "instrumented", "recorder_running": False, "state": "idle"}
    if path == "/health/storage":
        return {"ok": True}
    if path == "/lifecycle/status":
        return {
            "session_id": "ui-fixture",
            "processes": {
                name: {"ok": True}
                for name in ["xvfb", "openbox", "x11vnc", "novnc", "wine_explorer"]
            },
        }
    if path == "/sessions/ui-fixture/control":
        return {"control_mode": "HUMAN"}
    if path == "/lifecycle/events":
        return {"events": []}
    if path == "/sessions":
        return {"sessions": []}
    if path == "/sessions/ui-fixture/artifacts":
        return {"artifacts": []}
    if path == "/input/trace/client/status":
        return {"enabled": False}
    if path == "/health":
        return {"status": "ok"}
    if path == "/input/events":
        return {"events": []}
    raise AssertionError("unhandled admitted fixture read")


def capture(page, name, images):
    page.locator(".toast").evaluate_all("(items) => items.forEach(item => item.remove())")
    data = page.screenshot(type="png", animations="disabled")
    assert len(data) <= 250 * 1024, "Synthetic screenshot exceeds publication budget"
    images.append((name, data))


def qualify(emit_images=False):
    check_fixture_contract()
    ui = (ROOT / "api/ui/index.html").read_text(encoding="utf-8")
    images = []
    errors = []
    input_calls = []
    unexpected = []
    fixture_state = {"mode": "runtime", "click_status": 200, "events": [], "captured": False}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 1440, "height": 900}, device_scale_factor=1
        )
        page.on("pageerror", lambda error: errors.append(str(error)))

        def fulfill(route):
            url = urlsplit(route.request.url)
            # Strict synthetic-origin boundary: unexpected requests fail visibly.
            if url.scheme != "http" or url.netloc != "winebot.test":
                unexpected.append("external origin")
                route.abort("blockedbyclient")
                return
            method = route.request.method
            admission = fixture_status(method, url)
            if admission != 200:
                unexpected.append(f"fixture request refused ({admission})")
                route.fulfill(status=admission, body="")
                return
            if url.path == "/input/mouse/click" and method == "POST":
                input_calls.append(route.request.post_data_json)
                status = fixture_state["click_status"]
                if status is None:
                    route.abort("failed")
                else:
                    route.fulfill(status=status, content_type="application/json",
                                  body=json.dumps({"status": "ok" if status == 200 else "refused"}))
                return
            if method not in ("GET", "HEAD"):
                unexpected.append("unexpected mutation")
                route.fulfill(status=405, body="")
                return
            if url.path in ["/ui/", "/ui/index.html"]:
                route.fulfill(status=200, content_type="text/html", body=ui)
            elif url.path == "/ui/core/rfb.js":
                route.fulfill(status=200, content_type="text/javascript", body=DISPLAY)
            elif url.path == "/health" and "health_code" in fixture_state:
                route.fulfill(status=fixture_state["health_code"], json={"status": "ok"})
            elif url.path in ("/sessions", "/sessions/ui-fixture/artifacts") and url.path in fixture_state.get("artifact_failures", {}):
                code = fixture_state["artifact_failures"][url.path]
                if code is None:
                    route.abort("failed")
                else:
                    route.fulfill(status=code, json={"fixture": "refused"})
            elif url.path == "/lifecycle/events":
                route.fulfill(status=200, json={"events": fixture_state["events"]})
            elif url.path == "/screenshot":
                fixture_state["captured"] = True
                route.fulfill(
                    status=200, content_type="image/png", body=SCREENSHOT,
                    headers={"X-Screenshot-Path": "synthetic.png"},
                )
            elif url.path == "/sessions/ui-fixture/artifacts/synthetic.png":
                route.fulfill(status=200, content_type="image/png", body=SCREENSHOT)
            elif url.path == "/sessions/ui-fixture/artifacts" and fixture_state["captured"]:
                route.fulfill(status=200, json={"artifacts": [
                    {"path": "synthetic.png", "mtime": 1, "size": len(SCREENSHOT)},
                ]})
            else:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(fixture_response(url.path, fixture_state["mode"])),
                )

        page.route("**/*", fulfill)
        page.goto("http://winebot.test/ui/")
        page.wait_for_selector("#app-ready-marker", state="attached")
        expect(page.locator("#badge-vnc")).to_have_text("connected")
        assert not errors, errors
        expect(page.locator("#badge-version")).to_have_text("Build UI fixture · aaaaaaaa")
        expect(page.locator("#badge-release-channel")).to_be_visible()
        expect(page.locator("#badge-release-channel")).to_have_text("Candidate")
        expect(page.locator("#runtime-mode-badge")).to_have_text("Mode: Runtime")
        expect(page.locator("#runtime-provider-badge")).to_have_text("WinInspect: off")
        expect(page.locator("#btn-record-start")).to_be_disabled()
        expect(page.locator("#btn-record-resume")).to_be_disabled()
        expect(page.locator("#vnc-trace-input")).to_be_disabled()

        # Keyboard access must work without opening advanced tools.
        page.get_by_role("button", name="Toggle Configuration", exact=True).click()
        expect(page.locator("#api-token")).to_be_visible()
        page.get_by_role("button", name="Toggle Configuration", exact=True).click()
        page.locator("#dev-mode-checkbox").focus()
        page.keyboard.press("Space")
        expect(page.locator("#dev-mode-checkbox")).to_be_checked()
        page.keyboard.press("Space")
        expect(page.locator("#dev-mode-checkbox")).not_to_be_checked()
        names = page.locator(".section-toggle").evaluate_all(
            "(items) => items.map(item => item.getAttribute('aria-label'))"
        )
        assert all(names), "A collapse button lacks an accessible name"
        assert page.evaluate("document.documentElement.scrollHeight <= innerHeight + 1")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

        # Header and controls must not cover application pixels.
        bounds = page.evaluate("""() => {
          const box = id => document.querySelector(id).getBoundingClientRect();
          const display = box('#vnc-container');
          const heading = box('.session-heading');
          const toolbar = box('.vnc-toolbar');
          return {above: heading.bottom <= display.top + 1,
                  below: toolbar.top >= display.bottom - 1};
        }""")
        assert bounds == {"above": True, "below": True}, bounds
        capture(page, "human-desktop", images)

        # Instrumentation is visible but never represented as a verified provider.
        fixture_state["mode"] = "instrumented"
        page.reload()
        page.wait_for_selector("#app-ready-marker", state="attached")
        expect(page.locator("#badge-vnc")).to_have_text("connected")
        expect(page.locator("#runtime-mode-badge")).to_have_text("Mode: Instrumented")
        expect(page.locator("#runtime-provider-badge")).to_have_text("WinInspect: not installed")
        expect(page.locator("#btn-record-start")).to_be_enabled()

        # CV settings are opt-in, persistent and local to the browser viewer.
        page.get_by_role("button", name="Toggle VNC Settings", exact=True).click()
        page.locator("#viewer-presentation").select_option("cv")
        expect(page.locator("#vnc-scale")).not_to_be_checked()
        expect(page.locator("#vnc-scale")).to_be_disabled()
        expect(page.locator("#toolbar-scale")).to_have_attribute("aria-pressed", "false")
        page.wait_for_function("""() => {
          const canvas = document.querySelector('#vnc-container canvas:not(#vnc-crosshair)');
          const rect = canvas.getBoundingClientRect();
          return Math.abs(rect.width - 1280) < 0.01 && Math.abs(rect.height - 720) < 0.01;
        }""")
        expect(page.locator("#log-entries")).to_contain_text(
            "CV inspection: source 1280x720, browser 1280x720, source pixels per CSS pixel 1.00x1.00"
        )
        expect(page.locator("#log-entries")).not_to_contain_text("Mouse clicks can be offset")
        expect(page.locator("#log-entries")).not_to_contain_text("CV viewer geometry is not 1:1")
        assert page.locator("#vnc-crosshair").evaluate(
            "element => getComputedStyle(element).display"
        ) == "none"
        scroll_extent = page.locator("#vnc-container").evaluate("""element => {
          const before = {width: element.scrollWidth, height: element.scrollHeight};
          element.scrollLeft = element.scrollWidth;
          element.scrollTop = element.scrollHeight;
          const canvas = element.querySelector('canvas:not(#vnc-crosshair)').getBoundingClientRect();
          const viewport = element.getBoundingClientRect();
          const reached = element.scrollLeft > 0 && element.scrollTop > 0
            && canvas.right <= viewport.right + 1 && canvas.bottom <= viewport.bottom + 1;
          return {width: before.width, height: before.height, reached};
        }""")
        assert scroll_extent == {"width": 1280, "height": 720, "reached": True}, scroll_extent
        # A real pointer at a known source pixel must retain its coordinates after scrolling.
        canvas_box = page.locator("#vnc-container canvas:not(#vnc-crosshair)").bounding_box()
        assert canvas_box is not None
        page.mouse.click(canvas_box["x"] + 1200, canvas_box["y"] + 650)
        page.locator("#toolbar-inject").click()
        expect(page.locator("#log-entries")).to_contain_text("API click injected successfully")
        assert input_calls == [{"x": 1200, "y": 650}], input_calls
        for status in (403, 409, 503, None):
            fixture_state["click_status"] = status
            before = len(input_calls)
            success = page.get_by_text("API click injected successfully.", exact=True).count()
            page.locator("#toolbar-inject").click()
            if status is None:
                expect(page.locator("#log-entries")).to_contain_text("API click injection error:")
            else:
                expect(page.locator("#log-entries")).to_contain_text(f"API click injection failed: {status}")
            assert len(input_calls) == before + 1 and input_calls[-1] == {"x": 1200, "y": 650}
            assert page.get_by_text("API click injected successfully.", exact=True).count() == success
            feedback = page.locator("#replay-feedback")
            expected = {403: "Replay denied", 409: "Replay conflict"}.get(status, "Replay outcome unknown")
            expect(feedback).to_contain_text(expected)
            expect(feedback).to_have_attribute("role", "status")
            if status == 403:
                capture(page, "denied", images)
        fixture_state["click_status"] = 200
        print("UI_EVIDENCE_SCOPE=synthetic_click_refusal_controls_pass")
        page.locator("#vnc-container").evaluate("element => { element.scrollLeft = 0; element.scrollTop = 0; }")
        capture(page, "cv-desktop", images)
        # Explicit viewer refusal and old-connection event controls.
        before = len(input_calls)
        page.locator("#toolbar-viewonly").click()
        expect(page.locator("#toolbar-inject")).to_be_disabled()
        page.locator("#btn-inject-click").evaluate("element => element.dispatchEvent(new Event('click'))")
        assert len(input_calls) == before
        page.locator("#toolbar-viewonly").click()
        expect(page.locator("#toolbar-inject")).to_be_disabled()
        page.locator("#toolbar-reconnect").click()
        expect(page.locator("#badge-vnc")).to_have_text("connected")
        page.evaluate("""() => {
          const old = window.fixtureDisplays[0];
          old.dispatchEvent(new Event("disconnect"));
          old.dispatchEvent(new Event("credentialsrequired"));
          old.dispatchEvent(new Event("connect"));
        }""")
        expect(page.locator("#badge-vnc")).to_have_text("connected")
        expect(page.locator("#toolbar-inject")).to_be_disabled()
        assert len(input_calls) == before
        page.locator("#vnc-container").evaluate("element => { element.scrollLeft = element.scrollWidth; element.scrollTop = element.scrollHeight; }")
        fresh_box = page.locator("#vnc-container canvas:not(#vnc-crosshair)").bounding_box()
        assert fresh_box is not None
        page.mouse.click(fresh_box["x"] + 1200, fresh_box["y"] + 650)
        page.locator("#toolbar-inject").click()
        assert len(input_calls) == before + 1 and input_calls[-1] == {"x": 1200, "y": 650}
        # A stale framebuffer and an out-of-range event must not emit a POST.
        before = len(input_calls)
        page.locator("#vnc-container canvas:not(#vnc-crosshair)").evaluate(
            "canvas => { canvas.width = 1279; }"
        )
        page.locator("#toolbar-inject").click()
        expect(page.locator("#toolbar-inject")).to_be_disabled()
        page.locator("#vnc-container canvas:not(#vnc-crosshair)").evaluate("""canvas => {
          canvas.width = 1280;
          const rect = canvas.getBoundingClientRect();
          canvas.dispatchEvent(new MouseEvent("mousedown", {
            clientX: rect.right + 1, clientY: rect.bottom + 1
          }));
        }""")
        expect(page.locator("#toolbar-inject")).to_be_disabled()
        assert len(input_calls) == before
        print("UI_EVIDENCE_SCOPE=synthetic_reconnect_and_replay_refusal_controls_pass")
        page.reload()
        page.wait_for_selector("#app-ready-marker", state="attached")
        expect(page.locator("#viewer-presentation")).to_have_value("cv")
        expect(page.locator("#vnc-scale")).not_to_be_checked()
        page.locator("#viewer-presentation").select_option("human")
        expect(page.locator("#vnc-scale")).to_be_checked()
        expect(page.locator("#vnc-scale")).to_be_enabled()

        # Hidden mobile drawer is absent from the keyboard and AT interaction tree.
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("#control-panel")).to_have_attribute("inert", "")
        expect(page.locator("#mobile-menu-toggle")).to_have_attribute("aria-expanded", "false")
        page.locator("#mobile-menu-toggle").click()
        expect(page.locator("#mobile-menu-toggle")).to_have_attribute("aria-expanded", "true")
        expect(page.locator("#control-panel")).to_be_focused()
        assert page.locator("#vnc-viewport").evaluate("element => element.inert")
        assert page.evaluate("""() => {
          const close = document.getElementById('mobile-menu-toggle').getBoundingClientRect();
          const panel = document.getElementById('control-panel').getBoundingClientRect();
          return close.bottom <= panel.top;
        }"""), "Close button overlaps the drawer scroll area"
        page.locator("#control-panel").evaluate("element => { element.scrollTop = 0; }")
        capture(page, "human-mobile-drawer", images)
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("document.getElementById('control-panel').contains(document.activeElement)")
        page.keyboard.press("Tab")
        expect(page.locator("#mobile-menu-toggle")).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.locator("#mobile-menu-toggle")).to_have_attribute("aria-expanded", "false")
        expect(page.locator("#mobile-menu-toggle")).to_be_focused()
        expect(page.locator("#control-panel")).to_have_attribute("inert", "")
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator("#control-panel")).not_to_have_attribute("inert", "")
        expect(page.locator("#control-panel")).to_be_focused()
        page.set_viewport_size({"width": 980, "height": 720})
        expect(page.locator("#mobile-menu-toggle")).to_be_focused()
        page.set_viewport_size({"width": 981, "height": 720})
        expect(page.locator("#control-panel")).to_be_focused()
        page.set_viewport_size({"width": 1440, "height": 900})
        page.emulate_media(reduced_motion="reduce")
        assert page.locator(".vnc-toolbar").evaluate(
            "element => getComputedStyle(element).transitionDuration"
        ) == "0s"
        # Missing capability discovery must not leave previously enabled capture controls.
        fixture_state["mode"] = None
        page.reload()
        page.wait_for_selector("#app-ready-marker", state="attached")
        expect(page.locator("#runtime-mode-badge")).to_have_text("Mode: unavailable")
        expect(page.locator("#badge-release-channel")).to_be_hidden()
        expect(page.locator("#btn-record-start")).to_be_disabled()
        expect(page.locator("#btn-record-resume")).to_be_disabled()
        # Exercise the actual lifecycle polling path, including malformed records
        # and delimiter collisions; the fixture intentionally injects invalid data.
        fixture_state["mode"] = "instrumented"
        fixture_state["events"] = [
            {"timestamp_utc": "fixture", "kind": "ready|other", "message": "done"},
            None, {"kind": {"toString": None, "valueOf": None}},
            {"timestamp_utc": "fixture", "kind": "ready", "message": "other|done"},
            {"timestamp_utc": "fixture", "kind": "warn", "message": "ไทย Deutsch"},
        ]
        page.reload()
        page.wait_for_selector("#app-ready-marker", state="attached")
        log = page.locator("#log-entries")
        expect(log).to_contain_text("ready|other done")
        expect(log).to_contain_text("ready other|done")
        expect(log).to_contain_text("ไทย Deutsch")
        expect(page.locator("#badge-health")).to_have_class(
            re.compile(r"\bok\b")
        )
        expect(log.get_by_text("ready|other done", exact=True)).to_have_count(1)
        expect(log.get_by_text("ready other|done", exact=True)).to_have_count(1)
        # Wait for a repeated real poll before checking deduplication.
        with page.expect_response(lambda response: "/lifecycle/events?" in response.url):
            pass
        expect(log.get_by_text("ready|other done", exact=True)).to_have_count(1)
        fixture_state["events"] = []
        page.locator("#btn-screenshot").click()
        link = log.get_by_role("link", name="Download", exact=True)
        expect(link).to_have_count(1)
        blob_url = link.get_attribute("href")
        assert blob_url and blob_url.startswith("blob:")
        with page.expect_download() as downloaded:
            link.click()
        assert downloaded.value.path().read_bytes() == SCREENSHOT
        # Deliberately oversized response stresses the display boundary; this
        # is NOT evidence that the actual server violates its six-record limit.
        link.focus()
        fixture_state["events"] = [
            {"timestamp_utc": f"bulk-{i}", "kind": "event", "message": f"bulk {i}"}
            for i in range(501)
        ]
        # Normal polling alone can take five seconds, before response processing.
        # Allow a bounded poll and render window without weakening eviction checks.
        expect(log.locator(".log-entry")).to_have_count(500, timeout=15_000)
        expect(log).to_contain_text("bulk 500")
        expect(page.locator("#log-retention")).to_contain_text("source journal unchanged")
        expect(page.locator("#log-clear")).to_be_focused()
        assert page.evaluate(
            "async url => { try { await fetch(url); return false; } catch { return true; } }",
            blob_url,
        ), "Evicted screenshot URL remained accessible"
        fixture_state["events"] = []
        # Existing artifact route remains separate from the retired local URL.
        expect(page.locator("#artifacts-thumbs a")).to_have_count(1)
        artifact_url = page.locator("#artifacts-thumbs a").get_attribute("href")
        assert artifact_url == "/sessions/ui-fixture/artifacts/synthetic.png"
        assert bytes(page.evaluate(
            "async url => Array.from(new Uint8Array(await (await fetch(url)).arrayBuffer()))",
            artifact_url,
        )) == SCREENSHOT
        page.locator("#btn-screenshot").click()
        expect(link).to_have_count(1)
        clear_url = link.get_attribute("href")
        page.locator("#log-clear").click()
        expect(page.locator("#log-retention")).to_be_hidden()
        expect(log).to_contain_text("Log cleared.")
        assert page.evaluate(
            "async url => { try { await fetch(url); return false; } catch { return true; } }",
            clear_url,
        ), "Cleared screenshot URL remained accessible"
        with page.expect_download() as direct:
            page.locator("#btn-screenshot-download").click()
        assert direct.value.path().read_bytes() == SCREENSHOT
        print("UI_EVIDENCE_SCOPE=synthetic_observation_retention_and_screenshot_controls_pass")
        # No stale visible links or false emptiness after denied, unavailable or
        # disconnected artifact queries. Restore on a subsequent fresh receipt.
        artifact_status = page.locator("#artifacts-status")
        thumbs = page.locator("#artifacts-thumbs a")
        files = page.locator("#artifacts-list a")
        expect(artifact_status).to_have_attribute("data-state", "ready", timeout=15_000)
        for endpoint, code, state in (
            ("/sessions", 401, "denied"),
            ("/sessions/ui-fixture/artifacts", 503, "unavailable"),
            ("/sessions/ui-fixture/artifacts", None, "unavailable"),
        ):
            thumbs.first.focus()
            fixture_state["artifact_failures"] = {endpoint: code}
            expect(artifact_status).to_have_attribute("data-state", state, timeout=15_000)
            expect(artifact_status).to_be_focused()
            expect(thumbs).to_have_count(0)
            expect(files).to_have_count(0)
            expect(artifact_status).to_have_attribute("role", "status")
            fixture_state["artifact_failures"] = {}
            expect(artifact_status).to_have_attribute("data-state", "ready", timeout=15_000)
            expect(thumbs).to_have_count(1)
            expect(files).to_have_count(1)
        print("UI_EVIDENCE_SCOPE=synthetic_artifact_refusal_unavailable_disconnect_recovery_pass")
        page.evaluate("window.fixtureDisplays.at(-1).dispatchEvent(new Event('disconnect'))")
        expect(page.locator("#badge-vnc")).to_have_text("disconnected")
        expect(page.locator("#ended-title")).to_be_visible()
        expect(page.locator("#ended-title")).to_have_text("Desktop viewer disconnected")
        expect(page.locator("#ended-reason")).to_contain_text("out of date")
        expect(page.locator("#replay-feedback")).to_be_empty()
        capture(page, "disconnected", images)
        # Failed HTTP responses must not promote a misleading success body.
        for code, title in ((403, "Health access denied"), (503, "Health unavailable"), (200, "System Operational")):
            fixture_state["health_code"] = code
            page.reload()
            expect(page.locator("#health-summary-title")).to_have_text(title)
        # Run in fresh contexts with native browser locales and the same isolated routes.
        cases = {
            "en-US": ("Health access denied", "Health unavailable", "System Operational"),
            "de-DE": ("Zugriff auf den Systemstatus verweigert", "Systemstatus nicht verfügbar", "System betriebsbereit"),
            "th-TH": ("ไม่มีสิทธิ์ดูสถานะระบบ", "ไม่สามารถดูสถานะระบบได้", "ระบบพร้อมใช้งาน"),
        }
        for locale, headings in cases.items():
            for width in (390, 1440):
                probe = browser.new_page(locale=locale, viewport={"width": width, "height": 844})
                probe.route("**/*", fulfill)
                probe.on("pageerror", lambda error: errors.append(str(error)))
                for repetition in range(2):
                    for code, state, heading in zip((403, 503, 200), ("denied", "unavailable", "ready"), headings):
                        fixture_state["health_code"] = code
                        probe.goto("http://winebot.test/ui/")
                        if width == 390:
                            probe.locator("#mobile-menu-toggle").press("Enter")
                        card = probe.locator("#health-summary-card")
                        expect(card).to_be_visible()
                        expect(card).to_have_attribute("lang", locale[:2])
                        expect(card).to_have_attribute("role", "status")
                        expect(card).to_have_attribute("data-state", state)
                        expect(probe.locator("#health-summary-title")).to_have_text(heading)
                        assert card.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
                        if width == 390 and repetition == 1:
                            probe.emulate_media(forced_colors="active", reduced_motion="reduce")
                            probe.set_viewport_size({"width": 320, "height": 720})
                            probe.add_style_tag(content="html { font-size: 200% !important; }")
                            expect(probe.locator("#control-panel")).to_be_focused()
                            expect(card).to_have_attribute("aria-atomic", "true")
                            assert heading in card.aria_snapshot()
                            assert card.evaluate("""node => {
                              const panel = node.closest("#control-panel");
                              const focus = getComputedStyle(panel);
                              const box = panel.getBoundingClientRect();
                              const items = [node, ...node.querySelectorAll(".summary-title,.summary-detail"),
                                panel.querySelector(".panel-header"), panel.querySelector(".mode-toggle")];
                              return matchMedia("(forced-colors: active)").matches &&
                                parseFloat(getComputedStyle(document.documentElement).fontSize) >= 32 &&
                                focus.outlineStyle !== "none" && parseFloat(focus.outlineWidth) >= 2 &&
                                items.every(el => {
                                  const rect = el.getBoundingClientRect();
                                  return el.scrollWidth <= el.clientWidth + 1 &&
                                    rect.left >= box.left - 1 && rect.right <= box.right + 1;
                                });
                            }"""), (locale, state)
                            probe.keyboard.press("Escape")
                            expect(probe.locator("#mobile-menu-toggle")).to_be_focused()
                            expect(probe.locator("#control-panel")).to_have_attribute("inert", "")
                            probe.set_viewport_size({"width": width, "height": 844})
                            probe.emulate_media(forced_colors="none", reduced_motion="no-preference")
                probe.close()
        print("UI_EVIDENCE_SCOPE=health_forced_colors_320_double_text_pass")
        print("UI_EVIDENCE_SCOPE=health_three_locales_two_widths_two_repeats_pass")
        assert not errors, errors
        assert not unexpected, unexpected
        browser.close()

    print("PASS: dashboard keyboard, drawer focus, CV 1:1 geometry and scrolled click mapping, mode-aware capture and reduced motion")
    print("UI_EVIDENCE_SCOPE=synthetic_browser_fixture_only")
    print("WINE_RUNTIME_QUALIFICATION=false")
    print("ASSISTIVE_TECH_QUALIFICATION=false")
    if emit_images:
        for name, data in images:
            print(f"WINEBOT_UI_PNG_BEGIN {name} {len(data)} {hashlib.sha256(data).hexdigest()}")
            encoded = base64.b64encode(data).decode("ascii")
            for offset in range(0, len(encoded), 4000):
                print(f"WINEBOT_UI_PNG_DATA {name} {encoded[offset:offset + 4000]}")
            print(f"WINEBOT_UI_PNG_END {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--emit-images", action="store_true")
    qualify(parser.parse_args().emit_images)
