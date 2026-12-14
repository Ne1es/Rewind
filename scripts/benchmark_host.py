"""Host-only benchmark. Does not measure Android, Keystore or a notify hook."""
import json
import platform
import statistics
import tempfile
import time
import tracemalloc
from dataclasses import asdict
from pathlib import Path
from random import Random

from test_core import TestCrypto
from plugin.src.rewind_core import Repository,Snapshot,Policy


def measure(fn,n):
    values=[]
    for _ in range(n):
        begin=time.perf_counter_ns()
        fn()
        values.append((time.perf_counter_ns()-begin)/1e6)
    return {"n":n,"median_ms":round(statistics.median(values),3),
            "p95_ms":round(sorted(values)[max(0,(95*n+99)//100-1)],3)}


def run():
    report={"environment":{"python":platform.python_version(),"platform":platform.platform(),"seed":20261203},
            "note":"Host cryptography backend, local temp DB, no Android/UI, concurrent host workload uncontrolled.",
            "cases":[]}
    for count in (0,1,1000,20000,100000):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"history.sqlite"
            crypto=TestCrypto()
            repo=Repository(path,crypto)
            policy=Policy(consent=True,recording=True,accounts=frozenset(("a","b")),retention_days=None,limit=100000)
            rng=Random(20261203)
            begin=time.perf_counter()
            for start in range(0,count,1000):
                rows=[]
                for i in range(start,min(start+1000,count)):
                    account=("a","b")[i%2]
                    row=Snapshot(account=account,dialog=str(i%200),message=str(i),event=str(i),category=("personal","group","channel","service")[i%4] if i%4!=3 else "personal",kind="message",title="Synthetic "+str(i%200),sender="",text="Синтетика "+("needle" if rng.randrange(5)==0 else "ordinary")+" "+str(i),published_ms=1796250000000+i,revision="1")
                    rows.append(asdict(row))
                repo.import_rows(rows,("a","b"),policy)
            assert repo.count()==count
            elapsed=time.perf_counter()-begin
            n=30 if count<=20000 else 3
            case={"count":count,"populate_seconds":round(elapsed,3)}
            case["page_warm"]=measure(lambda:repo.query(("a","b"),limit=50),30)
            case["search_warm"]=measure(lambda:repo.query(("a","b"),search="needle",limit=50),n)
            case["stats_warm"]=measure(lambda:repo.stats(("a","b")),n)
            repo.close()
            def cold():
                instance=Repository(path,crypto)
                instance.query(("a","b"),limit=50)
                instance.close()
            case["repository_reopen"]=measure(cold,30)
            repo=Repository(path,crypto)
            rows,total=repo.query(("a","b"),limit=50,offset=max(0,count-50))
            assert total==count and len(rows)==min(50,count)
            assert repo.stats(("a","b"))["total"]==count
            case["db_bytes"]=path.stat().st_size
            repo.close()
            report["cases"].append(case)
            print(json.dumps(case,ensure_ascii=False),flush=True)
    return report


if __name__=="__main__":
    import sys
    result=run()
    Path(sys.argv[1]).write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n")
