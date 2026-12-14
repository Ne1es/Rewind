"""Explicit-device, fail-closed ARM64 acceptance helper.

Never installs over an existing app, clears data, reads private app storage,
logs in, roots, or changes settings. Manual UI and publication assertions
remain separate from automated evidence. Run --help.
"""
import argparse
import hashlib
import json
import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from build import build

ROOT=Path(__file__).resolve().parents[1]
PACKAGE="com.exteragram.messenger"
APK_SHA="6820377359819f5ccfd8470964e05659b5b8430e7a1d9c17461eb12734f8e320"


class Blocked(RuntimeError):
    pass


def sha(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file,"sha256").hexdigest()


def acceptance_ids():
    text=(ROOT/"docs/requirements/ACCEPTANCE.md").read_text()
    return re.findall(r"^- ([A-E][0-9]{2}):",text,re.M)


class Device:
    def __init__(self,adb,serial,confirmation):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",serial) or serial!=confirmation:
            raise Blocked("explicit_test_device_confirmation_required")
        self.adb,self.serial=adb,serial

    def run(self,*args,timeout=30):
        try:
            result=subprocess.run([self.adb,"-s",self.serial,*args],
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,check=False)
        except (OSError,subprocess.TimeoutExpired):
            raise Blocked("adb_unavailable_or_timeout") from None
        if result.returncode:
            raise Blocked("adb_command_failed")
        return result.stdout.decode("utf-8",errors="replace").strip()

    def prop(self,key):
        return self.run("shell","getprop",key)

    def preflight(self):
        if self.run("get-state")!="device":
            raise Blocked("device_not_authorized")
        result={k:self.prop(k) for k in (
            "ro.product.cpu.abi","ro.product.cpu.abilist","ro.dalvik.vm.native.bridge",
            "ro.build.version.sdk","ro.build.version.security_patch","sys.boot_completed")}
        if result["ro.product.cpu.abi"]!="arm64-v8a" or result["ro.dalvik.vm.native.bridge"] not in ("","0"):
            raise Blocked("not_native_arm64")
        if not result["ro.build.version.sdk"].isdigit() or int(result["ro.build.version.sdk"])<24:
            raise Blocked("unsupported_api")
        if result["sys.boot_completed"]!="1" or self.run("shell","service","check","package")!="Service package: found":
            raise Blocked("boot_not_complete")
        return result

    def package_paths(self):
        # Listing a single package's public APK path is not private app data.
        # pm path can exit nonzero when absent; use exact package list first.
        listing=self.run("shell","pm","list","packages",PACKAGE)
        if "package:"+PACKAGE not in listing.splitlines():
            return []
        paths=self.run("shell","pm","path",PACKAGE).splitlines()
        if not paths or any(not re.fullmatch(r"package:/[A-Za-z0-9_./=+~-]+\.apk",x) for x in paths):
            raise Blocked("unexpected_apk_path")
        return [x[8:] for x in paths]

    def verify_client(self):
        paths=self.package_paths()
        if len(paths)!=1:
            raise Blocked("exact_single_apk_required")
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"client.apk"
            self.run("pull",paths[0],str(path),timeout=120)
            if not path.is_file() or sha(path)!=APK_SHA:
                raise Blocked("installed_client_hash_mismatch")
        return {"apk_sha256":APK_SHA,"client":"13.2.2","version_code":73039}

    def install_client(self,apk):
        if sha(apk)!=APK_SHA:
            raise Blocked("source_apk_hash_mismatch")
        if self.package_paths():
            raise Blocked("existing_client_not_modified")
        # Automated install is limited to modern dedicated single-user
        # devices. Never infer package absence from the current user alone.
        api=self.prop("ro.build.version.sdk")
        if not api.isdigit() or int(api)<30:
            raise Blocked("automatic_install_requires_api30_plus")
        users=self.run("shell","pm","list","users").splitlines()
        if (len(users)!=2 or users[0].strip()!="Users:"
                or not re.fullmatch(r"\s*UserInfo\{0:[^{}]+\}(?: running)?\s*",users[1])):
            raise Blocked("automatic_install_requires_single_owner_user")
        listing=self.run("shell","pm","list","packages","-u","--user","0",PACKAGE)
        if listing:
            raise Blocked("existing_or_ambiguous_package_not_modified")
        # AOSP defaults to replacement; -R explicitly disables it. Unknown
        # option or duplicate package must fail, never retry without -R.
        result=self.run("install","--no-streaming","-R","--user","0",str(apk),timeout=240)
        if "Success" not in [line.strip() for line in result.splitlines()]:
            raise Blocked("install_not_confirmed")
        return self.verify_client()

    def open_settings(self):
        self.verify_client()
        result=self.run("shell","am","start","-W","-a","android.intent.action.VIEW",
                        "-d","tg://extera","-n",PACKAGE+"/org.telegram.ui.LaunchActivity",timeout=90)
        if "Status: ok" not in result:
            raise Blocked("settings_launch_not_confirmed")
        return {"settings_intent_started":True,"sdk_ready":"NOT VERIFIED"}

    def stage(self,archive):
        self.verify_client()
        name="Rewind-QA-"+secrets.token_hex(8)+".elyx"
        dest="/sdcard/Download/"+name
        if self.run("shell","test","!","-e",dest)!="":
            raise Blocked("unexpected_remote_path")
        self.run("push",str(archive),dest,timeout=60)
        # Verify the transfer by pulling only the newly-created QA file.
        with tempfile.TemporaryDirectory() as directory:
            copied=Path(directory)/name
            self.run("pull",dest,str(copied),timeout=60)
            if sha(copied)!=sha(archive):
                raise Blocked("qa_archive_transfer_mismatch")
        return {"staged_path":dest,"sha256":sha(archive),"plugin_install":"NOT VERIFIED"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--serial",required=True)
    p.add_argument("--confirm-test-device",required=True,help="Repeat serial; confirms dedicated authorized test device")
    p.add_argument("--adb",default="adb")
    p.add_argument("--out",type=Path,required=True,help="New evidence JSON path; never overwrites")
    p.add_argument("--apk",type=Path,default=ROOT/"vendor/exteraGram-13.2.2.apk")
    p.add_argument("--qa-pair",action="append",nargs=2,default=[])
    p.add_argument("--controlled-accounts",action="store_true",help="Confirm all accounts and peers in test are controlled")
    p.add_argument("action",choices=("preflight","install-client","verify-client","open-settings","stage-qa"))
    args=p.parse_args()
    if args.out.exists():
        p.error("evidence output already exists")
    report={"schema":1,"action":args.action,"utc_ms":int(time.time()*1000),
            "status":"BLOCKED","acceptance":{id_:"NOT RUN" for id_ in acceptance_ids()}}
    try:
        device=Device(args.adb,args.serial,args.confirm_test_device)
        report["device"]=device.preflight()
        if args.action=="install-client":
            report["result"]=device.install_client(args.apk)
        elif args.action=="verify-client":
            report["result"]=device.verify_client()
        elif args.action=="open-settings":
            report["result"]=device.open_settings()
        elif args.action=="stage-qa":
            if args.qa_pair and (not args.controlled_accounts or int(report["device"]["ro.build.version.sdk"])<30):
                raise Blocked("bound_qa_requires_controlled_accounts_and_api30_plus")
            with tempfile.TemporaryDirectory() as directory:
                archive=Path(directory)/"Rewind-QA.elyx"
                build(archive,qa=True,qa_pairs=args.qa_pair)
                report["result"]=device.stage(archive)
                report["result"]["bound"]=bool(args.qa_pair)
        report["status"]="STEP PASS"
    except (Blocked,ValueError,OSError) as exc:
        report["reason"]=str(exc) if isinstance(exc,Blocked) else "local_input_or_build_error"
    args.out.parent.mkdir(parents=True,exist_ok=True)
    with args.out.open("x") as file:
        json.dump(report,file,indent=2)
        file.write("\n")
    print(json.dumps(report,indent=2))
    return 0 if report["status"]=="STEP PASS" else 1


if __name__=="__main__":
    raise SystemExit(main())
