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
from test_h37_alert_reliability import ReliabilityTests,delivery as d,recovery as r,p0,LocalFeed,candle,clock,BAR,TARGET,POLICY, CURSOR
def fresh():
    x=ReliabilityTests()
    x.setUp()
    return x
def crash(fn):
    pid=fork_fixture()
    if not pid:
        try:
            fn()
            os._exit(54)
        except BaseException:
            os._exit(55)
    assert os.waitstatus_to_exitcode(os.waitpid(pid,0)[1])==54
for before in [True,False]:
    x=fresh()
    def inject():
        original=d.connect
        def conn(*a,**kw):
            db=original(*a,**kw)
            def trace(sql):
                if sql.startswith('UPDATE progress SET cursor='): os._exit(54)
            db.set_trace_callback(trace)
            return db
        if before: d.connect=conn
        x.enter()
    crash(inject)
    def counts():
        return [x.rows('select count(*) from '+table)[0][0] for table in ['candles','events','event_identity','outbox','delivery_audit']]
    print('before?',before,counts(),x.rows('select cursor,position from progress'))
    assert counts()==([999,0,0,0,0] if before else [1000,1,1,1,1])
    x.enter()
    assert counts()==[1000,1,1,1,1]
x=fresh()
x.enter()
sink=x.directory/'sink'
def send():
    token=x.claim()
    with sink.open('a') as f:
        f.write(token.delivery_key+'\n')
        f.flush()
        os.fsync(f.fileno())
crash(send)
for dt in [1,10,11,100]:
    assert x.claim(x.now+dt) is None
assert len(sink.read_text().splitlines())==1
print('ack crash',x.rows('select status,generation from outbox'),x.rows('select action from delivery_audit'))
base=r.backup(x.path,x.directory/'base')
with d.connect(x.path) as db:
    db.execute("update outbox set status='pending',generation=0")
    db.execute("update progress set position='null'")
succ=r.backup(x.path,x.directory/'succ')
dest=x.directory/'shadow'
r.restore(base,dest,now_ms=x.now+101,approval_ref='test',evidence_ref='test',successor=succ)
print('inconsistent successor accepted',x.rows('select status,generation,held,position from outbox cross join delivery_control cross join progress p'.replace('select status','select outbox.status'),dest),x.claim(x.now+102,path=dest))
x=fresh()
x.enter()
token=x.claim()
assert x.claim(x.now+10) is None
b=candle(x.first+1)
p0.tick(x.path,LocalFeed([b]),now_ms=clock(x.first+1),policy=POLICY,offline_current=False,offline_target=TARGET,transition=lambda *_:(None,[dict(event='均线离场',time=b.open_time,price=105)]))
assert d.reconcile(x.path,token.delivery_key,now_ms=clock(x.first+1)+1,approval_ref='test',evidence_ref='fixture',receipts=['received'],query_status='queried')
print('late entry confirmation after replay exit',x.rows('select action from delivery_audit'),x.rows('select disposition from events'))
x=fresh()
x.enter()
feed=LocalFeed([candle(x.first+2)])
for i in range(2):
    p0.tick(x.path,feed,now_ms=clock(x.first+2),policy=POLICY,offline_current=True,offline_target=TARGET)
assert len(feed.requests)==1
print('gap',x.rows('select status,cursor,fault_open,gap_end_open,position from progress'))
import pandas as pd
data=pd.read_csv('data/btc.csv')[list(p0.Candle.__dataclass_fields__)]
bars=[p0.Candle(*row) for row in data.iloc[19466:20504].itertuples(index=False,name=None)]
x=fresh()
x.path=x.directory/'A1'
p0.initialize(x.path,bars[:999],None,now_ms=bars[999].open_time)
state=dict(last=bars[998].open_time,position=None,events=[])
for i in range(999,len(bars)):
    b=bars[i]
    h37_alert.advance(state,data.iloc[19466+i-999:19466+i+1].reset_index(drop=True),observed_at_ms=b.close_time+1)
    p0.tick(x.path,LocalFeed([b]),now_ms=b.close_time+1,policy=POLICY,offline_current=False,offline_target=TARGET)
    assert x.rows('select cursor,position from progress')==[(state['last'],d.encode(state['position']))]
    actual=[json.loads(a) for a, in x.rows('select event from events order by bar_open,ordinal')]
    for e in actual: e.pop('model_time_source')
    assert actual==state['events']
print('A1',len(bars)-999,state['events'],x.rows('select count(*) from outbox'))
assert not guard_hits
x=fresh()
x.enter()
x.confirm(x.claim())
b=candle(x.first+1)
now=b.close_time+1
p0.tick(x.path,LocalFeed([b]),now_ms=now,policy=POLICY,offline_current=True,offline_target=TARGET,transition=lambda *_:(None,[dict(event='均线离场',time=b.open_time,price=105)]))
token=x.claim(now)
assert d.record_result(x.path,token,now_ms=now+1,outcome='definite_failure',evidence_ref='reject',retry_delay_ms=BAR)
print('exit retry expires',x.rows('select action from delivery_audit'))
for j in range(1,10):
    x=fresh()
    b=candle(x.first)
    target='local-'+str(j)
    p0.tick(x.path,LocalFeed([b]),now_ms=x.now,policy=POLICY,offline_current=True,offline_target=target,transition=lambda *_:(None,[dict(event='入场',time=b.open_time,price=100),dict(event='止损',time=b.close_time,price=92)]))
    tok=d.claim(x.path,target=target,now_ms=x.now,lease_ms=10)
    if tok.event['event']=='止损':
        print('same bar first claim',target,tok.event,x.rows('select ordinal,kind,status from event_identity join outbox using(event_key) order by ordinal'))
        break
assert not guard_hits
