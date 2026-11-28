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
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DISPLAY = r"""
export default class FixtureDisplay extends EventTarget {
  constructor(container) {
    super();
    this.container = container;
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
  fit() {
    const scale = this.scaled ? Math.min(this.container.clientWidth / 1280, this.container.clientHeight / 720) : 1;
    this.canvas.style.width = `${1280 * scale}px`;
    this.canvas.style.height = `${720 * scale}px`;
  }
  focus() {}
  disconnect() {}
  sendCredentials() {}
}
"""


def fixture_response(path):
    """Use only constant fixture data, with no credential or host discovery."""
    if path == "/version":
        return {"version": "UI fixture"}
    if path == "/health/x11":
        return {"connected": True}
    if path == "/health/windows":
        return {"count": 1, "windows": [{"id": 1, "title": "UI fixture"}]}
    if path == "/health/recording":
        return {"enabled": True, "recorder_running": False, "state": "idle"}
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
    if path.endswith("/artifacts"):
        return {"artifacts": []}
    if path == "/input/trace/client/status":
        return {"enabled": False}
    return {"status": "ok"}


def capture(page, name, images):
    page.locator(".toast").evaluate_all("(items) => items.forEach(item => item.remove())")
    data = page.screenshot(type="png", animations="disabled")
    assert len(data) <= 250 * 1024, "Synthetic screenshot exceeds publication budget"
    images.append((name, data))


def qualify(emit_images=False):
    ui = (ROOT / "api/ui/index.html").read_text(encoding="utf-8")
    images = []
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 1440, "height": 900}, device_scale_factor=1
        )
        page.on("pageerror", lambda error: errors.append(str(error)))

        def fulfill(route):
            url = urlsplit(route.request.url)
            # Strict synthetic-origin boundary: unexpected requests fail visibly.
            assert url.netloc == "winebot.test", "Unexpected external browser request"
            if url.path in ["/ui/", "/ui/index.html"]:
                route.fulfill(status=200, content_type="text/html", body=ui)
            elif url.path == "/ui/core/rfb.js":
                route.fulfill(status=200, content_type="text/javascript", body=DISPLAY)
            else:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(fixture_response(url.path)),
                )

        page.route("**/*", fulfill)
        page.goto("http://winebot.test/ui/")
        page.wait_for_selector("#app-ready-marker", state="attached")
        expect(page.locator("#badge-vnc")).to_have_text("connected")
        assert not errors, errors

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

        # CV settings are opt-in, persistent and local to the browser viewer.
        page.get_by_role("button", name="Toggle VNC Settings", exact=True).click()
        page.locator("#viewer-presentation").select_option("cv")
        expect(page.locator("#vnc-scale")).not_to_be_checked()
        expect(page.locator("#vnc-scale")).to_be_disabled()
        expect(page.locator("#toolbar-scale")).to_have_attribute("aria-pressed", "false")
        assert page.locator("#vnc-crosshair").evaluate(
            "element => getComputedStyle(element).display"
        ) == "none"
        capture(page, "cv-desktop", images)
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
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("document.getElementById('control-panel').contains(document.activeElement)")
        page.keyboard.press("Tab")
        expect(page.locator("#mobile-menu-toggle")).to_be_focused()
        capture(page, "human-mobile-drawer", images)
        page.keyboard.press("Escape")
        expect(page.locator("#mobile-menu-toggle")).to_have_attribute("aria-expanded", "false")
        expect(page.locator("#mobile-menu-toggle")).to_be_focused()
        expect(page.locator("#control-panel")).to_have_attribute("inert", "")
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator("#control-panel")).not_to_have_attribute("inert", "")
        page.emulate_media(reduced_motion="reduce")
        assert page.locator(".vnc-toolbar").evaluate(
            "element => getComputedStyle(element).transitionDuration"
        ) == "0s"
        assert not errors, errors
        browser.close()

    print("PASS: dashboard keyboard, drawer focus, viewport, CV persistence and reduced motion")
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
