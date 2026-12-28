import importlib.util
from pathlib import Path

import pytest


def load_probe():
    path = Path(__file__).parent / "qualification" / "candidate_resource_probe.py"
    spec = importlib.util.spec_from_file_location("candidate_resource_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = load_probe()


@pytest.fixture
def controls(tmp_path):
    for name, value in {
        "cpu.max": "200000 100000\n",
        "memory.max": "3221225472\n",
        "memory.swap.max": "0\n",
        "pids.max": "512\n",
        "memory.events": "low 0\noom_kill 4\nmax 2\noom 3\noom_group_kill 0\n",
        "pids.events": "max 9\n",
    }.items():
        (tmp_path / name).write_text(value, encoding="ascii")
    return tmp_path


def test_snapshot_namespaces_counters_by_controller(controls):
    assert probe.snapshot(controls, "0::/\n") == (200000, 100000, 2, 3, 4, 9)
    (controls / "pids.events").write_text("max 10\n", encoding="ascii")
    assert probe.snapshot(controls, "0::/\n") == (200000, 100000, 2, 3, 4, 10)


@pytest.mark.parametrize("membership", ["0::/user.slice\n", "1:memory:/\n", "0::/\n1:memory:/\n"])
def test_snapshot_rejects_nonmatching_cgroup_membership(controls, membership):
    with pytest.raises(ValueError):
        probe.snapshot(controls, membership)


@pytest.mark.parametrize("name,value,error", [
    ("cpu.max", "max 100000\n", ValueError),
    ("cpu.max", "200001 100000\n", ValueError),
    ("cpu.max", "0 0\n", ValueError),
    ("memory.max", "max\n", ValueError),
    ("memory.swap.max", "1\n", ValueError),
    ("pids.max", "511\n", ValueError),
    ("pids.events", "max 9\nmax 9\n", ValueError),
    ("pids.events", "max 18446744073709551616\n", ValueError),
    ("pids.events", "max -1\n", ValueError),
    ("pids.events", "oom 0\n", KeyError),
    ("memory.events", "max 2\noom 1\n", KeyError),
    ("memory.events", "max 2\noom 3\noom_kill 4\n" + " " * 4096, ValueError),
    ("memory.swap.max", None, FileNotFoundError),
])
def test_snapshot_rejects_missing_or_invalid_evidence(controls, name, value, error):
    control = controls / name
    if value is None:
        control.unlink()
    else:
        control.write_text(value, encoding="ascii")
    with pytest.raises(error):
        probe.snapshot(controls, "0::/\n")


def test_probe_failure_withholds_arbitrary_error_text(monkeypatch, capsys):
    def inaccessible(*_args):
        raise PermissionError("private path and runtime identity")

    monkeypatch.setattr(probe, "read_control", inaccessible)
    assert probe.main() == 1
    assert capsys.readouterr() == ("", "")
