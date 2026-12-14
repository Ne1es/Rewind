"""Synthetic active-inventory benchmark; run with PYTHONPATH=.:tests.

No Android/Java overhead or device RAM is measured. Compare revisions in
separate checkouts using the same interpreter and this exact fixture.
"""
import gc,json,statistics,time,tracemalloc
from test_active_notifications import FakeAndroid,Posted
from plugin.src.active_notifications import ActiveNotificationCapture,MAX_ACTIVE

def fixture():
    android=FakeAndroid()
    android.boundary.avatar=lambda *_:""
    def save(*args,receipt):
        receipt.set_result("saved")
        return True
    capture=ActiveNotificationCapture(None,save,lambda *a:a,lambda ticket,*a:ticket==a,lambda _:None,lambda:True)
    return android,capture

def entries(revision):
    return [Posted(key=str(i),text=str(revision)) for i in range(MAX_ACTIVE)]

samples=[]
for _ in range(5):
    android,capture=fixture()
    android.entries=entries(0)
    seen=capture.scan(android.boundary,1000,{},lambda:True)
    start=time.perf_counter()
    for _ in range(10):
        seen=capture.scan(android.boundary,1000,seen,lambda:True)
    samples.append((time.perf_counter()-start)*100)
android,capture=fixture()
gc.collect()
tracemalloc.start()
seen={}
for rev in range(8):
    android.entries=entries(rev)
    seen=capture.scan(android.boundary,1000,seen,lambda:True)
gc.collect()
current,peak=tracemalloc.get_traced_memory()
tracemalloc.stop()
print(json.dumps({"active_keys":len(seen),"stable_scan_median_ms":round(statistics.median(samples),3),"revision_sequence_retained_bytes":current,"revision_sequence_peak_bytes":peak,"scans_per_sample":10,"samples":5,"revisions_per_key":8}))
