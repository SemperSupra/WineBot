"""Exercise the builder's ZIP admission and publication with local fixtures."""

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DOWNLOADER = Path(__file__).resolve().parents[1] / "windows-tools/download_tool.sh"


class DownloadToolTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.destination = self.root / "installed"

    def archive(self, name, *entries):
        path = self.root / f"{name}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for entry, payload in entries:
                archive.writestr(entry, payload)
        return path

    def install(self, archive, tool="Tool", digest=None, env=None):
        if digest is None:
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        return subprocess.run(
            ["bash", str(DOWNLOADER), tool, archive.as_uri(), digest, str(self.destination)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )

    def assert_clean(self):
        self.assertEqual(list(self.root.glob(".winebot-tool-install.*")), [])

    def assert_refused(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.destination.exists())
        self.assert_clean()

    def test_publishes_files_and_preserves_safe_mode_bits(self):
        binary = zipfile.ZipInfo("tools/tool.exe")
        binary.create_system = 3
        binary.external_attr = (stat.S_IFREG | 0o4755) << 16
        dos_binary = zipfile.ZipInfo("tools/portable.exe")
        dos_binary.create_system = 0
        dos_binary.external_attr = (stat.S_IFREG | 0o775) << 16
        archive = self.archive("valid", (binary, b"sample"), (dos_binary, b"portable"), ("README.txt", "notes"))
        result = self.install(archive)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.destination / "tools/tool.exe").read_bytes(), b"sample")
        self.assertEqual(stat.S_IMODE((self.destination / "tools/tool.exe").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.destination / "tools/portable.exe").stat().st_mode), 0o644)
        self.assertEqual((self.destination / "README.txt").read_bytes(), b"notes")
        self.assert_clean()

    def test_applies_compatibility_transforms_before_publication(self):
        autoit = self.archive("autoit", ("install/AutoIt3.exe", b"autoit"))
        result = self.install(autoit, "AutoIt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.destination / "AutoIt3.exe").read_bytes(), b"autoit")
        self.assertFalse((self.destination / "install").exists())
        self.destination = self.root / "python-install"
        python = self.archive("python", ("python313._pth", "python313.zip\n#import site\n"))
        result = self.install(python, "Python")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.destination / "python313._pth").read_bytes(), b"python313.zip\nimport site\n")
        self.assert_clean()

    def test_download_and_digest_failures_leave_no_destination(self):
        archive = self.archive("valid", ("tool.exe", "value"))
        self.assert_refused(self.install(archive, digest="0" * 64))
        self.assert_refused(self.install(self.root / "absent.zip", digest="0" * 64))

    def test_invalid_archive_lengths_and_crc_leave_no_destination(self):
        archive = self.archive("valid", ("tool.exe", "unique-fixture-data"))
        data = archive.read_bytes()
        fixtures = {
            "nonzip": b"not an archive",
            "truncated": data[:-15],
            "corrupt-member": data.replace(b"unique-fixture-data", b"changed-fixture-dat"),
        }
        for label, payload in fixtures.items():
            with self.subTest(label=label):
                path = self.root / f"{label}.zip"
                path.write_bytes(payload)
                self.assert_refused(self.install(path))

    def test_refuses_link_entries_and_noncanonical_names(self):
        link = zipfile.ZipInfo("packaged-link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in (link, "folder//tool.dat"):
            with self.subTest(entry=entry):
                self.assert_refused(self.install(self.archive("unsupported", (entry, "fixture"))))

    def test_declared_member_over_limit_refused(self):
        path = self.root / "over-limit.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            with archive.open("large.dat", "w") as member:
                block = b"\x00" * (1024**2)
                for _ in range(33):
                    member.write(block)
        result = self.install(path)
        self.assertIn("extraction limits", result.stderr)
        self.assert_refused(result)

    def test_existing_destination_or_link_is_left_untouched(self):
        self.destination.mkdir()
        (self.destination / "tool.exe").write_bytes(b"previous")
        archive = self.archive("replacement", ("tool.exe", "replacement"))
        self.assertNotEqual(self.install(archive).returncode, 0)
        self.assertEqual((self.destination / "tool.exe").read_bytes(), b"previous")
        self.destination = self.root / "link"
        self.destination.symlink_to(self.root / "missing")
        self.assertNotEqual(self.install(archive).returncode, 0)
        self.assertEqual(self.destination.readlink(), self.root / "missing")
        self.destination = self.root / "absent-parent" / "installed"
        self.assert_refused(self.install(archive))
        self.assertFalse(self.destination.parent.exists())
        self.assert_clean()

    def test_two_full_stages_race_for_dest_and_exactly_one_publishes(self):
        real_mv = shutil.which("mv")
        self.assertIsNotNone(real_mv)
        bin_dir = self.root / "bin"
        ready = self.root / "ready"
        bin_dir.mkdir()
        ready.mkdir()
        mv = bin_dir / "mv"
        mv.write_text(
            '#!/bin/sh\n'
            'touch "$TEST_PUBLISH_BARRIER/$$"\n'
            'for attempt in $(seq 1 200); do\n'
            '  if [ "$(find "$TEST_PUBLISH_BARRIER" -maxdepth 1 -type f | wc -l)" -eq 2 ]; then\n'
            '    exec "$TEST_REAL_MV" "$@"\n'
            '  fi\n'
            '  sleep 0.02\n'
            'done\n'
            'exit 1\n',
            encoding="utf-8",
        )
        mv.chmod(0o755)
        env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               "TEST_PUBLISH_BARRIER": str(ready), "TEST_REAL_MV": real_mv}
        payloads = [b"first", b"second"]
        archives = [self.archive(str(i), ("tool.exe", payload)) for i, payload in enumerate(payloads)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda archive: self.install(archive, env=env), archives))
        winners = [payload for payload, result in zip(payloads, results, strict=True) if result.returncode == 0]
        self.assertEqual(len(list(ready.iterdir())), 2)
        self.assertEqual(len(winners), 1, [result.stderr for result in results])
        self.assertEqual(list(self.destination.iterdir()), [self.destination / "tool.exe"])
        self.assertEqual((self.destination / "tool.exe").read_bytes(), winners[0])
        self.assert_clean()

    def test_refuses_autoit_flatten_file_collision(self):
        archive = self.archive("collision", ("AutoIt3.exe", b"original"), ("install/AutoIt3.exe", b"replacement"))
        self.assert_refused(self.install(archive, "AutoIt"))

    def test_refuses_autoit_flatten_directory_collision(self):
        archive = self.archive("collision", ("tools/first.dat", b"original"), ("install/tools/second.dat", b"new"))
        self.assert_refused(self.install(archive, "AutoIt"))

    def test_refuses_ambiguous_or_nonregular_python_path_config(self):
        fixtures = (
            (("python311._pth", "#import site\n"), ("python313._pth", "#import site\n")),
            (("python311._pth/", b""), ("python.exe", b"fixture")),
            (("python311._pth/", b""), ("python313._pth", "#import site\n")),
        )
        for index, entries in enumerate(fixtures):
            with self.subTest(index=index):
                self.destination = self.root / f"installed-{index}"
                self.assert_refused(self.install(self.archive(f"ambiguous-{index}", *entries), "Python"))

    def test_python_without_path_config_is_preserved(self):
        archive = self.archive("no-config", ("python.exe", b"fixture"))
        result = self.install(archive, "Python")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.destination / "python.exe").read_bytes(), b"fixture")
        self.assert_clean()
