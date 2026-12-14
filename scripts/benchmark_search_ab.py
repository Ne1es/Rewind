"""Interleaved host search benchmark against a local Git revision.

No plaintext cache, production database, Android access or background service.
Run with PYTHONPATH=.:tests python scripts/benchmark_search_ab.py BASE OUT.
"""
import json
import platform
import statistics
import resource
import subprocess
import sys
import tempfile
import time
import types
from dataclasses import asdict
from pathlib import Path
from random import Random

from plugin.src.rewind_core import Repository, Snapshot, Policy
from test_core import TestCrypto


def benchmark(base, *, scenarios=False):
    root=Path(__file__).resolve().parents[1]
    base=subprocess.check_output(["git","rev-parse",base],cwd=root,text=True).strip()
    source=subprocess.check_output(["git","show",base+":plugin/src/rewind_core.py"],cwd=root)
    baseline=types.ModuleType("rewind_baseline")
    sys.modules[baseline.__name__]=baseline
    exec(compile(source,"rewind_baseline","exec"),baseline.__dict__)
    timings={"baseline":[],"candidate":[]}
    cold={}
    varied={"baseline":{},"candidate":{}}
    extended={}
    retained={}
    with tempfile.TemporaryDirectory() as directory:
        path=Path(directory)/"fixture.sqlite"
        crypto=TestCrypto()
        policy=Policy(consent=True,recording=True,accounts=frozenset(("a","b")),retention_days=None,limit=20000)
        candidate=Repository(path,crypto)
        rng=Random(20261203)
        for start in range(0,20000,1000):
            rows=[]
            for i in range(start,start+1000):
                rows.append(asdict(Snapshot(account=("a","b")[i%2],dialog=str(i%200),
                    message=str(i),event=str(i),category=("personal","group","channel","personal")[i%4],
                    kind="message",title="Synthetic "+str(i%200),sender="",
                    text="Синтетика "+("needle" if rng.randrange(5)==0 else "ordinary")+" "+str(i),
                    published_ms=1796250000000+i,revision="1")))
            candidate.import_rows(rows,("a","b"),policy)
        old=baseline.Repository(path,crypto)
        repos={"baseline":old,"candidate":candidate}
        try:
            def query(repo,term="needle"):
                return repo.query(("a","b"),search=term,limit=50)
            for name in ("baseline","candidate"):
                begin=time.perf_counter_ns()
                actual=query(repos[name])
                cold[name]=round((time.perf_counter_ns()-begin)/1e6,3)
                if name=="baseline":
                    expected=actual
                else:
                    assert expected==actual
            for _ in range(15):
                for name in ("baseline","candidate","candidate","baseline"):
                    begin=time.perf_counter_ns()
                    actual=query(repos[name])
                    elapsed=(time.perf_counter_ns()-begin)/1e6
                    assert actual==expected
                    timings[name].append(elapsed)
            # New terms, including dense and short fallback, against the
            # same authenticated records. Never silently discard cold cost.
            for term in ("ordinary","СИНТЕТИКА","Synthetic 13","needle 19","not present","a"):
                expected=query(old,term)
                for name in ("candidate","baseline"):
                    begin=time.perf_counter_ns()
                    actual=query(repos[name],term)
                    varied[name][term]=round((time.perf_counter_ns()-begin)/1e6,3)
                    assert actual==expected
            for name,repo in repos.items():
                entries=repo._search_filter.entries
                retained[name]={"entries":len(entries),"approx_bytes":
                    sys.getsizeof(entries)+sum(sys.getsizeof(k)+sys.getsizeof(v)+
                    sum(sys.getsizeof(x) for x in v) for k,v in entries.items())}
            if scenarios:
                for label,term,reset in (("cold","needle",True),("dense","ordinary",False)):
                    expected=query(old,term)
                    assert query(candidate,term)==expected
                    measured={"baseline":[],"candidate":[]}
                    for _ in range(15):
                        for name in ("baseline","candidate","candidate","baseline"):
                            if reset:
                                repos[name].clear_search_filter()
                            begin=time.perf_counter_ns()
                            actual=query(repos[name],term)
                            measured[name].append((time.perf_counter_ns()-begin)/1e6)
                            assert actual==expected
                    extended[label]=measured
        finally:
            old.close()
            candidate.close()
    def summarize(timings):
        return {k:{"n":len(v),"median_ms":round(statistics.median(v),3),
                   "p95_ms":round(sorted(v)[(95*len(v)+99)//100-1],3),
                   "samples_ms":[round(x,3) for x in v]} for k,v in timings.items()}
    return {"baseline_revision":base,"python":platform.python_version(),
            "platform":platform.platform(),"records":20000,"seed":20261203,
            "order":"ABBA x15; same fixture, single process, warm; host workload uncontrolled",
            "note":"Host backend, not Android Keystore or UI latency. Cold first search and varied terms measured separately.",
            "cold_first_search_ms":cold,"varied_terms_single_sample_ms":varied,
            "results":summarize(timings),
            "extended_scenarios":{name:summarize(values) for name,values in extended.items()},
            "memory":{"retained_filter":retained,"process_peak_rss_kib_linux":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      "note":"Approximate Python object size, excludes transient per-query memo/allocator overhead. Peak RSS includes both repos and fixture; not Android memory."}}


if __name__=="__main__":
    report=benchmark(sys.argv[1],scenarios="--scenarios" in sys.argv[3:])
    Path(sys.argv[2]).write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps(report["results"],indent=2))
