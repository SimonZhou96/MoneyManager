"""Prove isolation before loading the reminder or executing test fixtures."""
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import unittest


def denied(action):
    try:
        action()
    except PermissionError:
        return True
    raise AssertionError("Operation escaped the sandbox")


stage, outside = (Path(value).resolve() for value in sys.argv[1:])
assert Path.cwd() == stage and Path.home() == stage / "home"
assert set(os.environ) == {
    "HOME", "TMPDIR", "TZ", "PATH", "LC_ALL", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
}
with socket.socket() as probe:
    bind_denied = denied(lambda: probe.bind(("127.0.0.1", 0)))
isolation = {
    "loopback_bind_denied": bind_denied,
    "outside_canary_read_denied": denied((outside / "outside").read_bytes),
    "outside_canary_write_denied": denied(lambda: (outside / "outside-write").touch()),
    "private_home_and_clean_environment": True,
}
guard_hits = []
fixture_forks = []
armed_fork = False


def guard(event, args):
    if event == "os.fork" and armed_fork:
        return
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.posix_spawn")) or event in {
        "os.system", "os.fork", "pty.spawn",
    }:
        guard_hits.append(event)
        raise PermissionError("Offline test guard")


sys.addaudithook(guard)
assert denied(socket.socket) and denied(lambda: os.system("false")) and denied(os.fork)
isolation["python_guard_probes"] = list(guard_hits)
guard_hits.clear()

print("Isolation preflight passed", flush=True)
sys.path.insert(0, str(stage / "code"))

# urllib3 may probe loopback IPv6 during import. The guard rejects socket
# creation before it can bind. Treat that separately from reminder activity.
from worker import h37_alert
import test_h37_alert_p0 as first
import test_h37_alert_reliability as second

assert all(event == "socket.__new__" for event in guard_hits), guard_hits
isolation["blocked_import_socket_probes"] = list(guard_hits)
guard_hits.clear()
assert h37_alert.ROOT.is_relative_to(stage / "home")


def fork_fixture():
    # Only fixed tests call this wrapper. No exec, scheduler, shell or network.
    global armed_fork
    armed_fork = True
    try:
        pid = os.fork()
        if pid:
            fixture_forks.append("isolated_test_child")
        return pid
    finally:
        armed_fork = False


second.FORK = fork_fixture


class AuditResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id().rsplit(".", 1)[-1])


suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(module) for module in (first, second))
result = unittest.TextTestRunner(verbosity=2, resultclass=AuditResult).run(suite)
assert result.wasSuccessful() and not result.skipped and len(result.passed) == result.testsRun
assert not guard_hits, guard_hits

evidence = {
    "scope": "offline P0 and reliability matrix test only",
    "isolation": isolation,
    "test_count": result.testsRun,
    "passed": sorted(result.passed),
    "matrix_tests": {f"R{number}": sorted(name for name in result.passed if name.startswith(f"test_r{number}_"))
                     for number in range(1, 10)},
    "scenarios": {**first.SCENARIO_EVIDENCE, **second.SCENARIOS},
    "controlled_child_processes": len(fixture_forks),
    "source_sha256": {str(path.relative_to(stage / "code")): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in sorted((stage / "code").rglob("*.py"))},
    "fixture_sha256": hashlib.sha256((stage / "data/btc.csv").read_bytes()).hexdigest(),
    "network_guard_hits_during_tests": guard_hits,
    "external_sends": 0,
    "production_state_writes": 0,
    "real_forward_events": 0,
}
(stage / "result.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
