import os
import tempfile
import unittest
from pathlib import Path

from scripts.rdte import qemu_prefix_progress as progress


class PrefixProgressTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.prefix = root / "prefix"
        self.prefix.mkdir()
        self.proc = root / "proc"
        self.cgroups = root / "cgroups"
        self.pin = root / "pin.json"
        self.cid = "a" * 64
        self.pid = 12
        self.process = self.proc / str(self.pid)
        self.process.mkdir(parents=True)
        self.scope = self.cgroups / f"docker-{self.cid}.scope"
        self.scope.mkdir(parents=True)
        (self.process / "cgroup").write_text(f"0::/{self.scope.name}\n")
        self.set_process_birth(42)
        (self.scope / "cpu.stat").write_text("usage_usec 42\nthrottled_usec 8\n")
        (self.scope / "memory.current").write_text("2048\n")
        (self.scope / "memory.events").write_text("oom_kill 0\n")

    def set_process_birth(self, start):
        fields = ["S", *(["0"] * 18), str(start)]
        (self.process / "stat").write_text(f"{self.pid} (record ) test) {' '.join(fields)}\n")

    def counters(self):
        return progress.scoped_counters(self.pid, self.cid, self.pin, self.proc, self.cgroups)

    def test_scoped_counters_and_same_process_across_samples(self):
        self.assertEqual(self.counters(), ("42", "8", "2048", "0"))
        (self.scope / "cpu.stat").write_text("usage_usec 84\nthrottled_usec 15\n")
        self.assertEqual(self.counters(), ("84", "15", "2048", "0"))
        self.set_process_birth(43)
        self.assertEqual(self.counters(), progress.COUNTERS_UNAVAILABLE)

    def test_foreign_cgroup_cannot_supply_resource_values(self):
        (self.process / "cgroup").write_text(f"0::/docker-{'b' * 64}.scope\n")
        self.assertEqual(self.counters(), progress.COUNTERS_UNAVAILABLE)
        self.assertFalse(self.pin.exists())

    def test_corrupt_counter_does_not_appear_as_zero(self):
        (self.scope / "memory.events").write_text("oom_kill -1\n")
        self.assertEqual(self.counters(), progress.COUNTERS_UNAVAILABLE)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "mkfifo"), "Requires Linux filesystem probes")
    def test_prefix_reads_only_regular_registry_and_real_directories(self):
        self.assertEqual(progress.file_milestones(self.prefix), (0, 0, 0, 0))
        (self.prefix / "drive_c" / "windows" / "system32").mkdir(parents=True)
        system = self.prefix / "system.reg"
        user = self.prefix / "user.reg"
        system.write_bytes(progress.REGISTRY_HEADER)
        user.symlink_to(system)
        self.assertEqual(progress.file_milestones(self.prefix), (1, 1, 1, 0))
        user.unlink()
        os.mkfifo(user)
        self.assertEqual(progress.file_milestones(self.prefix), (1, 1, 1, 0))
