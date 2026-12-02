#!/usr/bin/env python3
"""Observe the real candidate dashboard and noVNC desktop after the GUI journey.

Run in the prebuilt Playwright test-runner using candidate-browser-probe.yml.
Only fresh public qualification fixtures and explicit synthetic credentials are
accepted. No requests or browser modules are mocked. Failure output is bounded;
screenshots, traces, network payloads and exception text are never dumped on error.
The existing native journey PNG must already be copied to /output/candidate-images.
"""

import base64
import hashlib
import io
import json
import os
import re
import time
import urllib.request
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from PIL import Image, ImageChops
from playwright.sync_api import expect, sync_playwright

PHASE = "configuration"
CANVAS = "#vnc-container canvas:not(#vnc-crosshair)"
SIZE = (1280, 720)
PNG_LIMIT = 250 * 1024


def main():
    global PHASE
    mode = os.environ["WINEBOT_RUNTIME_MODE"]
    source = os.environ["CANDIDATE_SOURCE_SHA"]
    token = os.environ["WINEBOT_API_READONLY_TOKEN"]
    password = os.environ["WINEBOT_VNC_PASSWORD"]
    assert mode in {"runtime", "instrumented"}
    assert re.fullmatch(r"[0-9a-f]{40}", source)
    assert token == "synthetic-candidate-observer-local-only"
    assert password == "synthetic-candidate-vnc-local-only"
    api_port = int(os.environ.get("WINEBOT_API_PORT", "8000"))
    viewer_port = int(os.environ.get("WINEBOT_VIEWER_PORT", "6080"))
    assert 1 <= api_port <= 65535 and 1 <= viewer_port <= 65535
    origin = f"http://127.0.0.1:{api_port}"
    socket_url = f"ws://127.0.0.1:{viewer_port}/websockify"
    output = Path("/output/candidate-images")

    def read_api(path):
        request = urllib.request.Request(origin + path, headers={"X-API-Key": token})
        with urllib.request.urlopen(request, timeout=20) as response:
            assert response.status == 200
            payload = response.read(1024 * 1024 + 1)
        assert len(payload) <= 1024 * 1024
        return json.loads(payload)

    PHASE = "runtime_identity"
    discovery = read_api("/health/runtime")
    assert discovery["contract"] == "winebot.runtime/1"
    assert discovery["mode"] == mode
    assert discovery["source_revision"] == source
    assert discovery["release_channel"] == "candidate"
    health = read_api("/health")
    assert health["status"] == "ok" and health["invariants_ok"]

    PHASE = "native_fixture"
    windows = read_api("/health/windows")["windows"]
    assert any("winebot-candidate-probe.txt" in item.get("title", "") for item in windows)
    native_png = (output / f"{mode}.png").read_bytes()
    assert 0 < len(native_png) <= PNG_LIMIT
    with Image.open(io.BytesIO(native_png)) as native:
        assert native.format == "PNG" and native.size == SIZE
        reference = native.convert("RGB")
    # Reject a uniform reference before accepting matching browser pixels.
    colors = reference.getcolors(32)
    assert colors is None or len(colors) > 4

    storage = {
        "winebot_api_token": token,
        "winebot_vnc_password": password,
        "winebot_vnc_host": "127.0.0.1",
        "winebot_vnc_port": str(viewer_port),
        "winebot_viewer_presentation": "human",
        "winebot_dev_mode": "0",
        "winebot_panel_configuration": "collapsed",
        "winebot_panel_vnc_settings": "collapsed",
    }
    transport = {"sockets": 0, "received_frames": 0}

    def observe_socket(socket):
        if socket.url == socket_url:
            transport["sockets"] += 1

            def receive_frame(_payload):
                transport["received_frames"] += 1

            socket.on("framereceived", receive_frame)

    PHASE = "browser_start"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": 1440, "height": 1000},
                device_scale_factor=1,
                reduced_motion="reduce",
                service_workers="block",
            )
            context.add_init_script(
                "for (const [key, value] of Object.entries("
                + json.dumps(storage)
                + ")) localStorage.setItem(key, value);"
            )
            page = context.new_page()
            page.set_default_timeout(30000)
            page.on("websocket", observe_socket)
            page_errors = []
            page.on("pageerror", lambda _error: page_errors.append(True))
            PHASE = "dashboard_load"
            response = page.goto(origin + "/ui/", wait_until="domcontentloaded")
            assert response and response.status == 200
            page.locator("#app-ready-marker").wait_for(state="attached")
            expect(page.locator("#badge-release-channel")).to_be_visible()
            expect(page.locator("#runtime-mode-badge")).to_have_text(f"Mode: {mode.title()}")
            expect(page.locator("#badge-version")).to_contain_text(source[:8])

            PHASE = "rfb_connect"
            expect(page.locator("#badge-vnc")).to_have_text("connected")
            canvas = page.locator(CANVAS)
            expect(canvas).to_have_attribute("width", "1280")
            expect(canvas).to_have_attribute("height", "720")
            assert transport["sockets"] >= 1 and transport["received_frames"] > 0
            # Dashboard controls only; no mouse or keyboard events enter Wine.
            page.locator("#toolbar-viewonly").click()
            expect(page.locator("#toolbar-viewonly")).to_have_attribute("aria-pressed", "true")

            PHASE = "live_pixels"
            deadline = time.monotonic() + 20
            match = 0.0
            while time.monotonic() < deadline:
                encoded = canvas.evaluate("element => element.toDataURL('image/png').split(',')[1]")
                with Image.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as frame:
                    assert frame.size == SIZE
                    channels = ImageChops.difference(reference, frame.convert("RGB")).split()
                    difference = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
                    match = sum(difference.histogram()[:17]) / (SIZE[0] * SIZE[1])
                if match >= 0.98:
                    break
                page.wait_for_timeout(200)
            # A few caret/cursor/clock pixels may change between native and RFB capture.
            assert match >= 0.98

            PHASE = "keyboard_dashboard"
            # Exercise the live dashboard with keyboard input only after view-only
            # admission. Do not synthesize focus or dispatch events into Wine.
            def focus_style(target):
                return target.evaluate("""element => {
                    const style = getComputedStyle(element);
                    return {
                        outline: style.outline,
                        outlineStyle: style.outlineStyle,
                        outlineWidth: parseFloat(style.outlineWidth),
                        outlineColor: style.outlineColor,
                        boxShadow: style.boxShadow,
                        border: style.border,
                        background: style.backgroundColor,
                    };
                }""")

            def tab_to(target, key="Tab"):
                # The pseudo-class alone does not establish a rendered focus cue.
                # Compare the computed unfocused and keyboard-focused styling.
                expect(target).to_be_visible()
                assert not target.evaluate("element => element === document.activeElement")
                before = focus_style(target)
                for _ in range(80):
                    page.keyboard.press(key)
                    if target.evaluate("element => element === document.activeElement"):
                        assert target.evaluate("element => element.matches(':focus-visible')")
                        after = focus_style(target)
                        outline = (
                            after["outlineStyle"] not in {"none", "hidden"}
                            and after["outlineWidth"] > 0
                            and after["outlineColor"] not in {"transparent", "rgba(0, 0, 0, 0)"}
                            and after["outline"] != before["outline"]
                        )
                        shadow = after["boxShadow"] != "none" and after["boxShadow"] != before["boxShadow"]
                        changed_surface = (
                            after["border"] != before["border"]
                            or after["background"] != before["background"]
                        )
                        assert outline or shadow or changed_surface, "keyboard_focus_style_unchanged"
                        # Visibility and focus-visible do not exclude an overlay or
                        # clipped scroll container. Probe the actual rendered
                        # control at five interior points without sending clicks.
                        assert target.evaluate("""element => {
                            const r = element.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0 ||
                                r.left < 0 || r.top < 0 ||
                                r.right > document.documentElement.clientWidth ||
                                r.bottom > document.documentElement.clientHeight) {
                                return false;
                            }
                            return [[.5, .5], [.25, .25], [.75, .25],
                                    [.25, .75], [.75, .75]].every(([x, y]) => {
                                const hit = document.elementFromPoint(
                                    r.left + r.width * x, r.top + r.height * y);
                                return hit === element || (hit && element.contains(hit));
                            });
                        }"""), "keyboard_focus_control_occluded"
                        return
                raise AssertionError("keyboard_focus_unreachable")

            keyboard_settings = page.get_by_role("button", name="Toggle VNC Settings", exact=True)
            presentation = page.locator("#viewer-presentation")
            expect(presentation).to_be_hidden()
            tab_to(keyboard_settings)
            page.keyboard.press("Enter")
            expect(presentation).to_be_visible()
            tab_to(presentation)
            # Native select keyboard interaction; derive order from the actual DOM.
            def choose_presentation(value):
                values = presentation.locator("option").evaluate_all(
                    "options => options.map(option => option.value)"
                )
                assert value in values
                page.keyboard.press("Home")
                for _ in range(values.index(value)):
                    page.keyboard.press("ArrowDown")
                expect(presentation).to_have_value(value)

            choose_presentation("cv")
            expect(page.locator("#vnc-scale")).to_be_disabled()
            choose_presentation("human")
            # Verify the native presentation control has a nonempty accessible
            # name, in addition to the already role-named settings button.
            expect(presentation).to_have_accessible_name(re.compile(r"\S"))
            tab_to(keyboard_settings, "Shift+Tab")
            page.keyboard.press("Space")
            expect(presentation).to_be_hidden()
            expect(keyboard_settings).to_be_focused()
            expect(page.locator("#toolbar-viewonly")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#badge-vnc")).to_have_text("connected")
            print(f"WINE11_CANDIDATE_KEYBOARD mode={mode} result=pass", flush=True)

            PHASE = "cv_geometry"
            settings = page.get_by_role("button", name="Toggle VNC Settings", exact=True)
            settings.click()
            page.locator("#viewer-presentation").select_option("cv")
            page.wait_for_function("""selector => {
                const canvas = document.querySelector(selector);
                const bounds = canvas.getBoundingClientRect();
                return Math.abs(bounds.width - canvas.width) < 0.5
                    && Math.abs(bounds.height - canvas.height) < 0.5;
            }""", arg=CANVAS)
            expect(page.locator("#vnc-scale")).to_be_disabled()
            expect(page.locator("#vnc-scale")).not_to_be_checked()
            cv_geometry = canvas.evaluate("""element => {
                const bounds = element.getBoundingClientRect();
                return {source_width: element.width, source_height: element.height,
                    css_width: bounds.width, css_height: bounds.height};
            }""")

            PHASE = "human_capture"
            page.locator("#viewer-presentation").select_option("human")
            settings.click()
            page.locator("#control-panel").evaluate("element => { element.scrollTop = 0; }")
            page.wait_for_function("""selector => {
                const canvas = document.querySelector(selector).getBoundingClientRect();
                const viewport = document.querySelector('#vnc-container').getBoundingClientRect();
                return canvas.width > 0 && canvas.height > 0
                    && canvas.left >= viewport.left - 1 && canvas.right <= viewport.right + 1
                    && canvas.top >= viewport.top - 1 && canvas.bottom <= viewport.bottom + 1;
            }""", arg=CANVAS)
            expect(page.locator("#toast-container .toast")).to_have_count(0, timeout=10000)
            expect(page.locator("#session-ended")).to_be_hidden()
            expect(page.locator("#api-token")).to_be_hidden()
            expect(page.locator("#vnc-password")).to_be_hidden()
            expect(page.locator("#badge-vnc")).to_have_text("connected")
            visible_text = page.locator("body").inner_text()
            assert token not in visible_text and password not in visible_text
            assert not page_errors
            # Capture only this verified public fixture, only after all live assertions.
            screenshot = page.screenshot(type="png", full_page=False)
            assert 0 < len(screenshot) <= PNG_LIMIT
            with Image.open(io.BytesIO(screenshot)) as rendered:
                assert rendered.format == "PNG" and rendered.size == (1440, 1000)
            receipt = {
                "schema": "winebot.candidate-browser/1",
                "result": "pass",
                "source_revision": source,
                "mode": mode,
                "observed_at_utc": datetime.now(UTC).isoformat(),
                "playwright_version": version("playwright"),
                "chromium_version": browser.version,
                "scope": "real-dashboard-rfb-with-public-wine-notepad-fixture",
                "mocked_requests": False,
                "notepad_visible_in_native_window_inventory": True,
                "transport": transport,
                "framebuffer": {"width": SIZE[0], "height": SIZE[1]},
                "cv_geometry": cv_geometry,
                "native_pixel_match_fraction": round(match, 6),
                "native_png_sha256": hashlib.sha256(native_png).hexdigest(),
                "dashboard_png": {
                    "name": f"{mode}-dashboard.png",
                    "bytes": len(screenshot),
                    "sha256": hashlib.sha256(screenshot).hexdigest(),
                },
                "dashboard_keyboard_focus_qualified": True,
                "assistive_technology_qualified": False,
                "wininspect_event_delivery_qualified": False,
            }
        finally:
            browser.close()

    PHASE = "write_receipt"
    (output / f"{mode}-dashboard.png").write_bytes(screenshot)
    (output / f"{mode}-browser.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"WINE11_CANDIDATE_BROWSER mode={mode} result=pass", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        allowed = {"AssertionError", "KeyError", "ValueError", "TimeoutError", "HTTPError",
                   "URLError", "FileNotFoundError", "PermissionError", "JSONDecodeError"}
        category = type(error).__name__ if type(error).__name__ in allowed else "Exception"
        line = 0
        traceback = error.__traceback__
        while traceback:
            if traceback.tb_frame.f_code.co_filename == __file__:
                line = traceback.tb_lineno
            traceback = traceback.tb_next
        print(f"WINE11_CANDIDATE_BROWSER phase={PHASE} category={category} line={line} result=fail", flush=True)
        raise SystemExit(1) from None
