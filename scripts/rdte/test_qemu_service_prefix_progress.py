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

    def add_member(self, pid, name, state, start, user_ticks, system_ticks, wait):
        member = self.proc / str(pid)
        member.mkdir(exist_ok=True)
        fields = [state, *(["0"] * 18), str(start)]
        fields[11] = str(user_ticks)
        fields[12] = str(system_ticks)
        (member / "stat").write_text(f"{pid} ({name}) {' '.join(fields)}\n")
        (member / "cgroup").write_text(f"0::/{self.scope.name}\n")
        (member / "wchan").write_text(wait)

    def test_scoped_process_classes_without_raw_names_or_waits(self):
        self.add_member(12, "wineboot.exe", "S", 42, 3, 5, "futex_wait_queue")
        self.add_member(13, "wineserver", "R", 43, 7, 11, "0")
        self.add_member(14, "private fixture", "D", 44, 13, 17, "private wait")
        (self.scope / "cgroup.procs").write_text("14\n12\n13\n")
        self.counters()
        observed = progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups)
        expected = (1, 1, 1, 8, 18, 30, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        self.assertEqual(observed, tuple(map(str, expected)))
        # A foreign scope must not be classified as this workload.
        foreign = self.cgroups / "foreign"
        foreign.mkdir()
        (self.proc / "14" / "cgroup").write_text("0::/foreign\n")
        self.assertIsNone(progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups))

    def test_scoped_setup_and_service_classes_are_subsets_of_other(self):
        self.add_member(12, "wineboot.exe", "S", 42, 3, 5, "futex_wait_queue")
        self.add_member(13, "rundll32.exe", "R", 43, 7, 11, "0")
        self.add_member(14, "services.exe", "S", 44, 13, 17, "0")
        self.add_member(15, "private fixture", "R", 45, 19, 23, "0")
        (self.scope / "cgroup.procs").write_text("12\n13\n14\n15\n")
        self.counters()
        observed = progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups)
        counts = dict(zip(progress.PROCESS_FIELDS, observed))
        self.assertEqual((counts["other"], counts["other_ticks"]), ("3", "90"))
        self.assertEqual((counts["setup"], counts["setup_ticks"]), ("1", "18"))
        self.assertEqual((counts["services"], counts["services_ticks"]), ("1", "30"))
        self.assertEqual(counts["setup_unknown"], "1")
        (self.proc / "13" / "cmdline").write_bytes(b"rundll32.exe\0setupapi,InstallHinfSection\0PreInstall\0" + b"128\0fixture.inf\0")
        counts = dict(zip(progress.PROCESS_FIELDS, progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups)))
        self.assertEqual((counts["setup_preinstall"], counts["setup_unknown"]), ("1", "0"))

    def test_setup_phase_strict_bounded_projection(self):
        path = self.process / "cmdline"
        self.assertEqual(progress.setup_phase(self.process), "unknown")
        for label, expected in ((b"PreInstall", "preinstall"), (b"DefaultInstall", "defaultinstall"), (b"Wow64Install", "wow64install")):
            path.write_bytes(b"rundll32.exe\0setupapi,InstallHinfSection\0" + label + b"\0" + b"128\0fixture.inf\0")
            self.assertEqual(progress.setup_phase(self.process), expected)
        for raw in (b"", b"x" * 4097, b"private PreInstall\0", b"setupapi,InstallHinfSection\0PreInstall\0" + b"127\0", b"setupapi,InstallHinfSection\0PreInstall\0" + b"128", b"rundll32.exe\0setupapi,InstallHinfSection\0PreInstall\0" + b"128\0fixture.inf\0extra\0"):
            path.write_bytes(raw)
            self.assertEqual(progress.setup_phase(self.process), "unknown")

    def test_setup_phase_wine_loader_prefixes(self):
        path = self.process / "cmdline"
        pe = b"C:\\windows\\system32\\rundll32.exe\0setupapi,InstallHinfSection\0DefaultInstall\0" + b"128\0fixture.inf\0"
        for prefix in (b"", b"/opt/wine/bin/wine\0", b"/opt/wine/bin/wine64\0",
                       b"/opt/wine/bin/wine-preloader\0/opt/wine/bin/wine\0",
                       b"/opt/wine/bin/wine64-preloader\0/opt/wine/bin/wine64\0"):
            with self.subTest(prefix=prefix):
                path.write_bytes(prefix + pe)
                self.assertEqual(progress.setup_phase(self.process), "defaultinstall")
        for raw in (b"foreign\0" + pe, b"wine64-preloader\0wine\0" + pe,
                    b"wine\0wine\0wine\0" + pe,
                    b"wine\0" + pe.replace(b"rundll32.exe", b"notepad.exe"),
                    b"wine\0" + pe + b"extra\0"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertEqual(progress.setup_phase(self.process), "unknown")


        self.add_member(12, "wineboot.exe", "D", 42, 3, 5, "private wait")
        self.counters()
        for ids in ("12\n12\n", "".join(f"{i}\n" for i in range(1, 130)), "13\n"):
            (self.scope / "cgroup.procs").write_text(ids)
            self.assertIsNone(progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups))
        (self.scope / "cgroup.procs").write_text("12\n")
        observed = progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups)
        self.assertEqual(dict(zip(progress.PROCESS_FIELDS, observed))["init_wait_unknown"], "1")
        self.set_process_birth(43)
        self.assertIsNone(progress.scoped_processes(self.pid, self.cid, self.pin, self.proc, self.cgroups))

    def test_prefix_root_symlink_cannot_supply_milestones(self):
        (self.prefix / "drive_c" / "windows" / "system32").mkdir(parents=True)
        (self.prefix / "system.reg").write_bytes(progress.REGISTRY_HEADER)
        alias = self.prefix.parent / "foreign-prefix"
        alias.symlink_to(self.prefix, target_is_directory=True)
        self.assertEqual(progress.file_milestones(alias), (0, 0, 0, 0))
