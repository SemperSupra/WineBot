"""Synthetic WineBot visual-profile selection and fail-closed CLI tests."""

import os
import subprocess
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "wb"


def run(*args):
    return subprocess.run(
        ["bash", str(SCRIPT), "profile", "up", *args, "--dry-run"],
        capture_output=True, text=True, check=False, timeout=10,
    )


def test_human_readable_is_144_dpi_and_grayscale():
    p = run("human-interactive", "--visual", "human-readable")
    assert p.returncode == 0, p.stderr
    assert "WINE_DPI=144" in p.stdout
    assert "WINE_FONT_SMOOTHING=grayscale" in p.stdout
    assert "WINEBOT_INSTANCE_CONTROL_MODE=human-only" in p.stdout


def test_assistive_readable_does_not_grant_new_control():
    p = run("supervised-agent", "--visual", "assistive-readable")
    assert p.returncode == 0, p.stderr
    assert "WINE_DPI=144" in p.stdout
    assert "WINEBOT_INSTANCE_CONTROL_MODE=hybrid" in p.stdout


def test_deterministic_cv_does_not_change_agent_permissions():
    p = run("agent-batch", "--visual", "deterministic-cv")
    assert p.returncode == 0, p.stderr
    assert "WINE_DPI=96" in p.stdout
    assert "WINE_FONT_SMOOTHING=grayscale" in p.stdout
    assert "WINEBOT_INSTANCE_CONTROL_MODE=agent-only" in p.stdout


def test_visual_and_performance_axes_compose_independently():
    p = run("human-exploratory", "--performance", "low-latency",
            "--visual", "human-readable")
    assert p.returncode == 0, p.stderr
    assert "WINEBOT_PERFORMANCE_PROFILE=low-latency" in p.stdout
    assert "WINE_DPI=144" in p.stdout


def test_default_behavior_retains_existing_config_values():
    p = run("ci-gate")
    assert p.returncode == 0, p.stderr
    assert "WINE_DPI=" not in p.stdout
    assert "WINE_FONT_SMOOTHING=" not in p.stdout


def test_unknown_visual_profile_fails_closed():
    p = run("human-interactive", "--visual", "do-not-exist")
    assert p.returncode != 0
    assert "WINE_DPI=" not in p.stdout


def test_missing_visual_argument_fails_closed():
    p = run("human-interactive", "--visual")
    assert p.returncode != 0


def test_unknown_base_profile_stays_blocked():
    p = run("bad-control-profile", "--visual", "human-readable")
    assert p.returncode != 0


def test_list_exposes_each_visual_profile():
    p = subprocess.run(["bash", str(SCRIPT), "profile", "list"],
                       capture_output=True, text=True, check=False, timeout=10)
    assert p.returncode == 0
    for name in ("human-readable", "assistive-readable", "deterministic-cv"):
        assert name in p.stdout


def test_visual_axis_complete_matrix_preserves_authority_and_other_settings():
    """Visual selection must not modify control, performance, or unrelated settings."""
    allowed = {
        "human-interactive": ("low-latency", "balanced", "max-quality", "diagnostic"),
        "human-exploratory": ("low-latency", "balanced", "max-quality", "diagnostic"),
        "human-debug-input": ("balanced", "diagnostic"),
        "agent-batch": ("low-latency", "balanced", "diagnostic"),
        "agent-timing-critical": ("low-latency", "balanced"),
        "agent-forensic": ("balanced", "diagnostic"),
        "supervised-agent": ("low-latency", "balanced", "max-quality", "diagnostic"),
        "incident-supervision": ("balanced", "diagnostic"),
        "demo-training": ("balanced", "max-quality"),
        "ci-gate": ("balanced",),
    }
    visuals = {
        "deterministic-cv": "96",
        "human-readable": "144",
        "assistive-readable": "144",
    }
    performance_names = ("low-latency", "balanced", "max-quality", "diagnostic")

    with tempfile.TemporaryDirectory(prefix="winebot-visual-matrix-") as directory:
        temporary = Path(directory)
        marker = temporary / "docker-called"
        docker_stub = temporary / "docker"
        docker_stub.write_text('#!/bin/sh\n: > "$WB_DOCKER_MARKER"\nexit 99\n')
        docker_stub.chmod(0o700)
        env = dict(os.environ)
        env["PATH"] = f"{temporary}:{env.get('PATH', '')}"
        env["WB_DOCKER_MARKER"] = str(marker)

        def probe(use_case, performance, visual=None):
            command = [
                "bash", str(SCRIPT), "profile", "up", use_case,
                "--performance", performance,
            ]
            if visual is not None:
                command.extend(("--visual", visual))
            command.append("--dry-run")
            return subprocess.run(
                command, capture_output=True, text=True, check=False,
                timeout=10, env=env,
            )

        def resolved_values(process):
            assert process.returncode == 0, process.stderr
            lines = process.stdout.splitlines()
            assert lines and lines[0].startswith(">> [wb] Dry-run resolved ")
            result = {}
            for line in lines[1:]:
                assert "=" in line, line
                name, value = line.split("=", 1)
                assert name not in result, name
                result[name] = value
            return result

        accepted = rejected = 0
        for use_case, permitted in allowed.items():
            for performance in performance_names:
                base = probe(use_case, performance)
                for visual, dpi in visuals.items():
                    selected = probe(use_case, performance, visual)
                    assert not marker.exists(), "Dry-run attempted to invoke Docker"
                    if performance not in permitted:
                        rejected += 1
                        for process in (base, selected):
                            assert process.returncode == 1
                            assert not process.stdout
                            assert "invalid profile selection" in process.stderr
                        continue

                    accepted += 1
                    original = resolved_values(base)
                    chosen = resolved_values(selected)
                    expected_control = (
                        "human-only" if use_case.startswith("human-") else
                        "agent-only" if use_case.startswith("agent-") or
                        use_case == "ci-gate" else "hybrid"
                    )
                    assert original["WINEBOT_INSTANCE_CONTROL_MODE"] == expected_control
                    assert original["WINEBOT_SESSION_CONTROL_MODE"] == expected_control
                    assert original["WINEBOT_PERFORMANCE_PROFILE"] == performance
                    assert "WINE_DPI" not in original
                    assert "WINE_FONT_SMOOTHING" not in original
                    assert chosen == {
                        **original,
                        "WINE_DPI": dpi,
                        "WINE_FONT_SMOOTHING": "grayscale",
                    }

        assert accepted == 78
        assert rejected == 42
        assert not marker.exists()
