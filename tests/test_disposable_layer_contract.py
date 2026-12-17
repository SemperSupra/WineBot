"""Source-contract tests for opt-in disposable runtime/app/state layout.

These tests use only stdlib and deliberately do not provision real users.
An independent public Actions job performs disposable Docker replay.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DisposableAppBundleSourceTests(unittest.TestCase):
    def test_builder_requires_offline_manifest_and_rejects_symlinks(self):
        src = (ROOT / "docker/app-bundle.Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM ${APP_PACK_BUILDER_IMAGE}", src)
        self.assertIn("debian@sha256:", src)
        self.assertIn("find /opt/winebot/app-payload -type l", src)
        self.assertIn("app-manifest.sha256", src)
        self.assertIn("COPY apps/", src)
        for forbidden in ("apt-get", "curl ", "wget ", "ADD https://", "docker push"):
            self.assertNotIn(forbidden, src)

    def test_seed_is_idempotent_and_never_replaces_existing_apps(self):
        src = (ROOT / "scripts/layers/seed-apps.sh").read_text(encoding="utf-8")
        for marker in ("stage=existing_verified", "stage=created_verified",
                       "version_mismatch", "integrity_mismatch",
                       "incomplete_volume", "sha256sum -c", "set -eu"):
            self.assertIn(marker, src)
        self.assertLess(src.index('if [ -f "$stamp" ]; then'),
                        src.index('cp -a "$source_dir"/.'))
        self.assertIn("fail unexpected_files", src)
        self.assertIn("fail unexpected_symlink", src)
        self.assertIn('mkdir "$lock"', src)
        self.assertIn('fail concurrent_init', src)
        self.assertIn('fail permissions_failed', src)
        self.assertIn('[ -e "$lock" ] && fail concurrent_init', src)
        self.assertLess(src.index('verify_inventory() {'),
                        src.index('if [ -f "$stamp" ]; then'))
        for forbidden in ("rm -rf", "curl ", "wget ", "docker push"):
            self.assertNotIn(forbidden, src)


    def test_external_volumes_and_disposable_runtime_are_enforced(self):
        source = (ROOT / "compose/layered.yml").read_text(encoding="utf-8")
        self.assertEqual(source.count("external: true"), 7)
        self.assertIn("condition: service_completed_successfully", source)
        self.assertIn("read_only: true", source)
        self.assertIn("user: \"1000:1000\"", source)
        self.assertIn("source: app-store", source)
        self.assertIn("target: /apps", source)
        self.assertIn("read_only: true", source)
        # Every runtime state/app volume refuses Docker image copy-up, or
        # Compose may initialize/chown it before one-shot seed/state services.
        self.assertEqual(source.count("nocopy: true"), 7)
        self.assertIn("WINEBOT_STATE_MODEL: layered", source)
        self.assertIn("WINEBOT_INPUT_TRACE_WINDOWS: \"1\"", source)
        self.assertIn("127.0.0.1:8000:8000", source)
        self.assertNotIn("    build:", source)
        self.assertNotIn("actions/upload-artifact@", source)

    def test_disposable_initializer_mounts_never_copy_image_state(self):
        source = (ROOT / "compose/disposable.yml").read_text(encoding="utf-8")
        init = source.split("  state-init:\n", 1)[1].split("\n  winebot:\n", 1)[0]
        mounts = init.split("    volumes:\n", 1)[1].splitlines()
        expected = []
        for name in ("prefix", "home", "config", "userdata", "artifacts", "shared"):
            expected.extend([
                "      - type: volume",
                f"        source: {name}",
                f"        target: /state/{name}",
                "        volume: {nocopy: true}",
            ])
        self.assertEqual(mounts, expected)

    def test_live_resource_envelope_is_explicit_and_rechecked(self):
        compose = (ROOT / "compose/layered.yml").read_text(encoding="utf-8")
        script = (ROOT / "scripts/ci/qualify-mvp-windows-workloads.sh").read_text(
            encoding="utf-8"
        )
        for marker in ("mem_limit: 3g", "memswap_limit: 3g", "cpus: 2",
                       "pids_limit: 512", "cap_drop: [ALL]",
                       "no-new-privileges:true"):
            self.assertIn(marker, compose)
        for marker in ("cpu.max", "memory.max", "memory.swap.max", "pids.max",
                       "CapEff:", "CapBnd:", "NoNewPrivs:",
                       "effective_resource_envelope_pass"):
            self.assertIn(marker, script)
        self.assertEqual(script.count("verify_runtime_envelope || fail "), 2)
        self.assertIn("fail resource_envelope_initial", script)
        self.assertIn("fail resource_envelope_recreated", script)

    def test_layered_api_is_enabled_without_unauthenticated_fallback(self):
        compose = (ROOT / "compose/layered.yml").read_text(encoding="utf-8")
        start = (ROOT / "scripts/init/30-start-services.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('if [ "${ENABLE_API:-0}" = "1" ]; then', start)
        self.assertIn('      ENABLE_API: "1"', compose)
        self.assertIn("API_TOKEN: ${WINEBOT_API_TOKEN:", compose)
        self.assertIn('TOKENS="$$(cat /tmp/winebot_api_token', compose)
        self.assertIn('X-API-Key: $$TOKEN', compose)
        self.assertIn(
            'curl -fsS -H "X-API-Key: $$TOKEN" http://127.0.0.1:8000/health',
            compose,
        )
        self.assertNotIn('curl -fsS http://127.0.0.1:8000/health', compose)
        self.assertNotIn('curl -fsS http://localhost:8000/health', compose)

    def test_layered_extended_soak_and_window_manager_fault_are_fail_closed(self):
        script = (ROOT / "scripts/ci/qualify-wine11-layered.sh").read_text(
            encoding="utf-8"
        )
        workflow = (
            ROOT / ".github/workflows/wine11-disposable-layer-hil.yml"
        ).read_text(encoding="utf-8")
        expected = (
            "DURATION_SECONDS=3300",
            "INTERVAL_SECONDS=30",
            "MAX_LOG_MB=1024",
            "MAX_SESSION_MB=8192",
            "MAX_PID1_RSS_MB=2048",
            "classify-wine11-soak.py",
            "fail layered_long_soak",
            "fail layered_post_soak_health",
            "fail layered_openbox_missing",
            "fail layered_openbox_injection",
            "fail layered_openbox_recovery_timeout",
            "fail layered_openbox_health",
            "fail fault_state_replay",
        )
        for marker in expected:
            self.assertIn(marker, script)
        self.assertLess(
            script.index("DURATION_SECONDS=90"),
            script.index("DURATION_SECONDS=3300"),
        )
        self.assertLess(
            script.index("DURATION_SECONDS=3300"),
            script.index("pkill -x openbox"),
        )
        self.assertLess(
            script.index("pkill -x openbox"),
            script.index("kill -s SIGKILL winebot-interactive"),
        )
        self.assertIn('    timeout-minutes: 115', workflow)
        self.assertIn('ref: 8c5ed8019a3518cf534b158662755172bfce7c59', workflow)
        self.assertNotIn("actions/upload-artifact@", workflow)
        self.assertIn('>"$long_soak_log" 2>&1', script)
        self.assertIn('rm -f "$long_soak_log"', script)

    def test_layered_entrypoint_fail_closed_without_legacy_impact(self):
        source = (ROOT / "docker/entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn('WINEBOT_STATE_MODEL:-legacy', source)
        self.assertIn("stage=runtime_install_forbidden", source)
        self.assertIn("stage=persistent_mount_unavailable", source)
        self.assertIn("stage=app_mount_invalid", source)
        self.assertIn('WINEBOT_CONFIG_FILE="/config/winebot.env"', source)
        self.assertIn('WINEBOT_CONFIG_FILE="/wineprefix/winebot.env"', source)

    def test_state_preparer_does_not_recurse_or_remove_user_data(self):
        source = (ROOT / "scripts/layers/prepare-state.sh").read_text(encoding="utf-8")
        self.assertIn("chown 1000:1000", source)
        self.assertNotIn("chown -R", source)
        self.assertNotIn("rm -rf", source)
        self.assertLess(source.index('chmod u+rwx "$dir"'),
                        source.index('chown 1000:1000 "$dir"'))

    def test_deployment_preflight_never_prunes_external_volumes(self):
        src = (ROOT / "scripts/layers/preflight.sh").read_text(encoding="utf-8")
        self.assertIn("docker volume inspect", src)
        self.assertIn("docker volume create", src)
        self.assertIn("stage=unpinned_image", src)
        self.assertNotIn("docker volume rm", src)
        self.assertNotIn("docker system prune", src)

    def test_tool_builder_uses_immutable_image_digest(self):
        src = (ROOT / "docker/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("TOOL_BUILDER_BASE_IMAGE=debian@sha256:", src)
        self.assertIn("FROM ${TOOL_BUILDER_BASE_IMAGE} AS tool-base", src)
        self.assertNotIn("FROM debian:trixie-slim AS tool-base", src)

    def test_actual_unit_manifest_includes_layer_contract(self):
        src = (ROOT / "scripts/ci/test.sh").read_text(encoding="utf-8")
        self.assertIn("tests/test_disposable_layer_contract.py", src)


    def test_wine11_hil_is_public_disposable_and_provenance_bound(self):
        wf = (ROOT / ".github/workflows/wine11-disposable-layer-hil.yml").read_text(
            encoding="utf-8"
        )
        script = (ROOT / "scripts/ci/qualify-wine11-layered.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("runs-on: ubuntu-24.04", wf)
        self.assertIn("8c5ed8019a3518cf534b158662755172bfce7c59", wf)
        self.assertIn("persist-credentials: false", wf)
        self.assertIn("DOCKER_BUILD_RECORD_UPLOAD: 'false'", wf)
        self.assertNotIn("actions/upload-artifact@", wf)
        self.assertNotIn("push: true", wf)
        self.assertIn("fail health_recreate", script)
        self.assertIn("fail state_replay", script)
        self.assertIn("kill -s SIGKILL winebot-interactive", script)
        self.assertIn("fault_exit_not_sigkill", script)
        self.assertIn("fail fault_health", script)
        self.assertIn("fail fault_state_replay", script)
        self.assertIn("DURATION_SECONDS=90", script)
        self.assertIn("--read-only", (ROOT / "compose/layered.yml").read_text(
            encoding="utf-8"
        ).replace("read_only: true", "--read-only"))
        self.assertNotIn("docker volume prune", script)



class Wine11RuntimeAdmissionTests(unittest.TestCase):
    def test_actual_admission_script_rejects_unqualified_version_output(self):
        # Synthetic version-command results only; no older Wine is installed
        # or executed. Exercise the exact shell admission code.
        script = ROOT / "scripts/internal/require-wine11.sh"
        cases = (
            ("wine-11.0", 0, "version_floor_pass", 0),
            ("wine-11.20", 0, "version_floor_pass", 0),
            ("wine-12.0.1", 0, "version_floor_pass", 0),
            ("wine-11.0 (Staging)", 0, "version_floor_pass", 0),
            ("wine-10.0", 0, "below_minimum", 2),
            ("wine-9.0", 0, "below_minimum", 2),
            ("wine-011.0", 0, "invalid_version", 2),
            ("wine-11.0-rc1", 0, "invalid_version", 2),
            ("wine-11.0\nuntrusted_extra", 0, "invalid_version", 2),
            ("SYNTHETIC_UNTRUSTED_VERSION", 0, "invalid_version", 2),
            ("wine-11.0", 124, "version_unavailable", 2),
            ("wine-11.0", 127, "version_unavailable", 2),
        )
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "wine"
            binary.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$FIXTURE_WINE_VERSION"\n'
                'exit "$FIXTURE_WINE_RC"\n',
                encoding="utf-8",
            )
            binary.chmod(0o700)
            for version, code, stage, expected in cases:
                with self.subTest(version=version, command_status=code):
                    env = {
                        **os.environ,
                        "PATH": tmp + os.pathsep + os.environ["PATH"],
                        "FIXTURE_WINE_VERSION": version,
                        "FIXTURE_WINE_RC": str(code),
                    }
                    result = subprocess.run(
                        ["bash", str(script)], env=env, capture_output=True,
                        text=True, timeout=8, check=False,
                    )
                    self.assertEqual(result.returncode, expected)
                    marker = f"WINEBOT_RUNTIME_ADMISSION stage={stage}\n"
                    self.assertEqual(result.stdout + result.stderr, marker)

    def test_candidate_initializer_is_not_replaced_and_admission_precedes_start(self):
        entrypoint = (ROOT / "docker/entrypoint.sh").read_text(encoding="utf-8")
        gate = "bash /scripts/internal/require-wine11.sh"
        self.assertLess(entrypoint.index(gate), entrypoint.index("write_instance_state "))
        for path in (
            "scripts/ci/qualify-mvp-windows-workloads.sh",
            "scripts/ci/qualify-wine11-layered.sh",
        ):
            source = (ROOT / path).read_text(encoding="utf-8")
            self.assertNotIn(
                "cp ../wine11-candidate/scripts/init/20-setup-wine.sh", source
            )
            self.assertIn("git diff --exit-code -- scripts/init/20-setup-wine.sh", source)
            self.assertLess(
                source.index("/scripts/internal/require-wine11.sh"),
                source.index("up -d") if "up -d" in source else source.index("up --no-build"),
            )



class StateInitializerPreflightTests(unittest.TestCase):
    def test_invalid_last_volume_refuses_before_mutation(self):
        source = (ROOT / "scripts/layers/prepare-state.sh").read_text(
            encoding="utf-8"
        )
        names = ("prefix", "home", "config", "userdata", "artifacts", "shared")
        cases = (
            ("foreign", 1, "unexpected_ownership", 0),
            ("badmode", 1, "permissions_failed", 0),
            ("missing", 1, "mount_unavailable", 0),
            ("symlink", 1, "mount_unavailable", 0),
            ("fresh", 0, "ready", 12),
            ("existing", 0, "ready", 0),
        )
        for scenario, status, stage, mutations in cases:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = root / "state"
                state.mkdir()
                for name in names:
                    if name != "shared" or scenario not in ("missing", "symlink"):
                        (state / name).mkdir()
                if scenario == "symlink":
                    (state / "shared").symlink_to(state / "prefix")
                binary = root / "bin"
                binary.mkdir()
                trace = root / "trace"
                trace.touch()
                wrappers = {
                    "id": "#!/bin/sh\nprintf '0\\n'\n",
                    "stat": (
                        "#!/bin/sh\n"
                        'case "$2" in\n'
                        "  %u:%g)\n"
                        '    case "$FIXTURE_CASE:$3" in\n'
                        "      foreign:*/shared) echo 2000:2000 ;;\n"
                        "      badmode:*/shared|existing:*) echo 1000:1000 ;;\n"
                        "      *) echo 0:0 ;;\n"
                        "    esac ;;\n"
                        "  %A)\n"
                        '    case "$FIXTURE_CASE:$3" in\n'
                        "      badmode:*/shared) echo dr-x------ ;;\n"
                        "      *) echo drwx------ ;;\n"
                        "    esac ;;\n"
                        "  *) exit 2 ;;\n"
                        "esac\n"
                    ),
                    "chmod": '#!/bin/sh\nprintf "chmod\\n" >> "$FIXTURE_TRACE"\n',
                    "chown": '#!/bin/sh\nprintf "chown\\n" >> "$FIXTURE_TRACE"\n',
                }
                for name, body in wrappers.items():
                    path = binary / name
                    path.write_text(body, encoding="utf-8")
                    path.chmod(0o700)
                fixture = root / "prepare-state.sh"
                fixture.write_text(
                    source.replace("/state/", str(state) + "/"), encoding="utf-8"
                )
                result = subprocess.run(
                    ["/bin/sh", str(fixture)],
                    env={
                        **os.environ,
                        "PATH": str(binary),
                        "FIXTURE_CASE": scenario,
                        "FIXTURE_TRACE": str(trace),
                    },
                    capture_output=True, text=True, timeout=8, check=False,
                )
                self.assertEqual(result.returncode, status)
                self.assertIn(
                    f"STATE_LAYER_DIAGNOSTIC stage={stage}",
                    result.stdout + result.stderr,
                )
                self.assertEqual(
                    trace.read_text(encoding="utf-8").splitlines(),
                    ["chmod", "chown"] * (mutations // 2),
                )


class BuildDiagnosticPrivacyTests(unittest.TestCase):
    def test_categories_only_never_echoes_build_detail(self):
        script = ROOT / "scripts/ci/project-candidate-build-log.py"
        cases = (
            ("auth.docker.io/token: 429 Too Many Requests", "registry_auth_http_429"),
            ("You have reached your pull rate limit", "registry_pull_limit"),
            ("Unable to locate package SYNTHETIC_PRIVATE", "apt_missing_package"),
            ("Temporary failure resolving SYNTHETIC_PRIVATE", "dns_resolution"),
            ("unrecognized SYNTHETIC_PRIVATE", "unknown"),
            ("auth.docker.io/token: 401 Unauthorized", "unknown"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "build.log"
            for message, category in cases:
                with self.subTest(category=category):
                    log.write_text(message + "\nSYNTHETIC_PRIVATE", encoding="utf-8")
                    result = subprocess.run(
                        ["python3", str(script), str(log), "--categories-only"],
                        capture_output=True, text=True, timeout=8, check=True,
                    )
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout, f"WINE11_CANDIDATE_BUILD category={category}\n")
            log.write_bytes(b"auth.docker.io/token: 429 " + b"x" * 262145)
            result = subprocess.run(
                ["python3", str(script), str(log), "--categories-only"],
                capture_output=True, text=True, timeout=8, check=True,
            )
            self.assertEqual(result.stdout, "WINE11_CANDIDATE_BUILD category=unknown\n")


if __name__ == "__main__":
    unittest.main()
