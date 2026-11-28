"""Execute the host launcher against a closed fake provider, never real Docker."""

import importlib.util
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/sempersupra/winebot@sha256:" + "0" * 64


@pytest.fixture
def launcher(tmp_path):
    executable_dir = tmp_path / "bin"
    executable_dir.mkdir()
    calls = tmp_path / "docker-calls.jsonl"
    docker = executable_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ['WB_TEST_DOCKER_LOG'], 'a', encoding='utf-8') as stream:
    stream.write(json.dumps(args) + '\\n')
if args[:2] == ['compose', 'version'] or args[:1] == ['pull']:
    sys.exit(0)
if args[:2] == ['image', 'inspect']:
    print('WINEBOT_RUNTIME_MODE=runtime')
    sys.exit(0)
if args[:2] == ['volume', 'inspect']:
    if '--format' in args:
        template = args[args.index('--format') + 1]
        if 'Driver' in template:
            print('local')
        elif 'Options' in template:
            print('null')
        elif 'Mountpoint' in template:
            print('/synthetic-volumes/' + args[-1])
        else:
            sys.exit(97)
    sys.exit(0)
if args[:1] == ['ps']:
    sys.exit(42 if os.environ.get('WB_TEST_INVENTORY_FAIL') == '1' else 0)
if args[:1] == ['compose'] and 'up' in args:
    sys.exit(0)
# Refuse unmodeled calls, so this fake cannot hide a new provider operation.
sys.exit(97)
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if not key.startswith("WINEBOT_")}
    env.update({
        "PATH": str(executable_dir) + os.pathsep + os.environ["PATH"],
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "WB_TEST_DOCKER_LOG": str(calls),
    })

    def run(*options, inventory_failure=False):
        current_env = dict(env)
        if inventory_failure:
            current_env["WB_TEST_INVENTORY_FAIL"] = "1"
        return subprocess.run(
            ["bash", str(ROOT / "scripts/bin/winebot-runtime"), "start", "--name", "fixture", *options],
            env=current_env, capture_output=True, text=True, timeout=20, check=False,
        )

    def read_calls():
        if not calls.exists():
            return []
        return [json.loads(line) for line in calls.read_text().splitlines()]

    return SimpleNamespace(run=run, calls=read_calls)


def test_failed_volume_inventory_prevents_compose_start(launcher):
    result = launcher.run("--image", IMAGE, inventory_failure=True)
    calls = launcher.calls()
    assert any(call[:1] == ["ps"] for call in calls), "must reach the failing ownership inventory"
    assert result.returncode != 0
    assert "stage=volume_user_inventory_unavailable" in result.stderr
    assert not any(call[:1] == ["compose"] and "up" in call for call in calls)
    assert "WineBot ready:" not in result.stdout


def test_unpinned_image_is_rejected_before_any_docker_call(launcher):
    result = launcher.run("--image", "ghcr.io/sempersupra/winebot:stable")
    assert result.returncode != 0
    assert "stage=image_digest_required" in result.stderr
    assert launcher.calls() == []
    assert "WineBot ready:" not in result.stdout


@pytest.mark.parametrize(("options", "reason"), [
    (("--mode", "instrumented"), "mode_change_requires_new_instance"),
    (("--visual", "cv"), "visual_change_requires_new_instance"),
    (("--api-port", "8001"), "port_change_requires_new_instance"),
    (("--viewer-port", "6081"), "port_change_requires_new_instance"),
])
def test_explicit_persisted_option_conflict_is_rejected_before_provider(launcher, options, reason):
    first = launcher.run("--image", IMAGE)
    assert first.returncode == 0, first.stderr
    assert "WineBot ready:" in first.stdout
    previous_calls = launcher.calls()
    assert any(call[:1] == ["compose"] and "up" in call for call in previous_calls)
    second = launcher.run(*options)
    assert second.returncode != 0
    assert "stage=" + reason in second.stderr
    assert launcher.calls() == previous_calls
    assert "WineBot ready:" not in second.stdout


@pytest.fixture
def readiness(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "winebot_runtime_ready_test", ROOT / "scripts/diagnostics/runtime-ready.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "Path", lambda _path: SimpleNamespace(read_text=lambda: "synthetic-token\n"))
    return module


@pytest.mark.parametrize(("body", "expected"), [
    ({"status": "ok", "invariants_ok": True}, 0),
    ({"status": "degraded", "invariants_ok": True}, 1),
    ({"status": "ok", "invariants_ok": False}, 1),
    ({"status": "ok", "invariants_ok": "true"}, 1),
    ({"status": "ok"}, 1),
    (["not-a-health-object"], 1),
])
def test_readiness_checks_http_200_payload_not_only_reachability(readiness, monkeypatch, capsys, body, expected):
    response = io.BytesIO(json.dumps(body).encode())
    response.status = 200

    def open_health(request, timeout):
        assert request.full_url == "http://127.0.0.1:8000/health"
        assert request.get_header("X-api-key") == "synthetic-token"
        assert timeout == 7
        return response

    monkeypatch.setattr(readiness.urllib.request, "urlopen", open_health)
    assert readiness.main() == expected
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_readiness_service_failure_is_closed_and_never_echoed(readiness, monkeypatch, capsys):
    def unavailable(*_args, **_kwargs):
        raise OSError("SYNTHETIC_PRIVATE_SERVICE_DETAIL")

    monkeypatch.setattr(readiness.urllib.request, "urlopen", unavailable)
    assert readiness.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
