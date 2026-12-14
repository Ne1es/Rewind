"""Offline synthetic QA-only encrypted fixtures and export verification.

Never invokes ADB, accesses Telegram, or creates plaintext data files.
Fixtures test storage/UI, NOT notification capture. Requires host cryptography.
"""
import argparse
from collections import Counter
from dataclasses import asdict
from getpass import getpass
import hashlib
import json
from pathlib import Path
import re
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from plugin.src.rewind_backup import BackupError, MAX_BACKUP, decode, encode
from plugin.src.rewind_core import Snapshot


class Backend:
    def encrypt(self, key, nonce, data, aad):
        return AESGCM(key).encrypt(nonce, data, aad)

    def decrypt(self, key, nonce, data, aad):
        return AESGCM(key).decrypt(nonce, data, aad)


def validate_pair(pair):
    return (len(pair) == 2 and pair[0] != pair[1] and all(
        re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) < 2**63 for value in pair))


def rows_for(pair, start, end, now_ms, label):
    return [dict(asdict(Snapshot(pair[0], pair[1], "", f"fixture:{label}:{i}",
        "personal", "message", "Synthetic QA fixture", "QA",
        f"REWIND_QA_FIXTURE_{label}_{i:06d} Проверка Unicode {'ordinary' if i%3 else 'rare'}",
        now_ms - (end-i)*1000, "1")), viewed=i%2==0, favorite=i%10==0)
        for i in range(start, end)]


def check_rows(rows, pairs, expected_count):
    if len(rows) != expected_count:
        raise ValueError("count_mismatch")
    identities = set()
    for row in rows:
        if (row["account"], row["dialog"]) not in pairs or not row["text"].startswith("REWIND_QA_"):
            raise ValueError("unexpected_scope_or_content")
        identity = tuple(row[k] for k in ("account", "dialog", "message", "event", "revision"))
        if identity in identities:
            raise ValueError("duplicate_identity")
        identities.add(identity)
    return {"count":len(rows), "viewed":sum(r.get("viewed",False) for r in rows),
            "favorites":sum(r.get("favorite",False) for r in rows),
            "categories":dict(Counter(r["category"] for r in rows)),
            "scope_check":"PASS", "capture_provenance":"NOT VERIFIED"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--qa-pair",action="append",nargs=2,required=True)
    p.add_argument("--controlled-accounts",action="store_true",required=True)
    p.add_argument("--count",type=int,required=True)
    p.add_argument("--out",type=Path,required=True,help="New directory for generation or JSON file for checking")
    p.add_argument("action",choices=("generate","check-export"))
    p.add_argument("--backup",type=Path)
    args=p.parse_args()
    pairs=tuple(tuple(pair) for pair in args.qa_pair)
    if not all(validate_pair(pair) for pair in pairs) or len(set(pairs))!=len(pairs) or not 0<=args.count<=100_000:
        p.error("invalid controlled scope or count")
    if args.out.exists():
        p.error("output already exists")
    if args.action=="generate" and len(pairs)!=1:
        p.error("generate one account at a time")
    if args.action=="check-export" and (args.backup is None or args.backup.stat().st_size>MAX_BACKUP):
        p.error("valid bounded encrypted backup required")
    password=getpass("QA backup password (not Telegram password): ")
    try:
        if args.action=="check-export":
            blob=args.backup.read_bytes()
            report=check_rows(decode(blob,password,Backend(),qa=True),set(pairs),args.count)
            report["sha256"]=hashlib.sha256(blob).hexdigest()
            with args.out.open("x") as f:
                json.dump(report,f,indent=2)
        else:
            if password!=getpass("Repeat QA backup password: "):
                raise ValueError("password_confirmation_mismatch")
            args.out.mkdir(parents=True,exist_ok=False)
            now=int(time.time()*1000)
            label=str(now)
            parts=[]
            for start in range(0,args.count or 1,10_000):
                end=min(start+10_000,args.count)
                rows=rows_for(pairs[0],start,end,now,label)
                blob=encode(rows,password,Backend(),qa=True)
                name=f"fixture-{start:06d}.rewind"
                with (args.out/name).open("xb") as f:
                    f.write(blob)
                parts.append({"file":name,"sha256":hashlib.sha256(blob).hexdigest(),
                              **check_rows(rows,set(pairs),end-start)})
            with (args.out/"manifest.json").open("x") as f:
                json.dump({"purpose":"synthetic import only, not capture", "total":args.count,
                           "parts":parts},f,indent=2)
    except (BackupError,ValueError,OSError):
        p.exit(1,"QA fixture/export verification failed; no content printed. Preserve original backup.\n")
    print("QA-only step complete; no notification-capture claim.")


if __name__=="__main__":
    main()
