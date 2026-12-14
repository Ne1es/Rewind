"""Host tests of acceptance helper guards; never invoke ADB."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock,patch


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
try:
    import android_acceptance as qa
finally:
    sys.path.pop(0)


class AcceptanceGuardTests(unittest.TestCase):
    def test_explicit_device_required(self):
        for serial,confirm in (("abc","def"),("a;echo","a;echo"),("","")):
            with self.assertRaises(qa.Blocked):
                qa.Device("adb",serial,confirm)

    def test_every_adb_command_bound_to_serial(self):
        d=qa.Device("adb","emulator-5570","emulator-5570")
        with patch.object(qa.subprocess,"run",return_value=Mock(returncode=0,stdout=b"device\n")) as run:
            self.assertEqual(d.run("get-state"),"device")
            self.assertEqual(run.call_args.args[0],["adb","-s","emulator-5570","get-state"])

    def test_preflight_refuses_translation_and_incomplete_boot(self):
        d=qa.Device("adb","test","test")
        d.run=Mock(side_effect=lambda *a,**kw:"device" if a==("get-state",) else "Service package: found")
        props={"ro.product.cpu.abi":"arm64-v8a","ro.dalvik.vm.native.bridge":"0",
               "ro.build.version.sdk":"35","sys.boot_completed":"1"}
        d.prop=lambda k:props.get(k,"")
        self.assertEqual(d.preflight()["sys.boot_completed"],"1")
        for key,value in (("ro.product.cpu.abi","x86_64"),("ro.dalvik.vm.native.bridge","libndk_translation.so"),("sys.boot_completed","")):
            old=props[key]
            props[key]=value
            with self.assertRaises(qa.Blocked):
                d.preflight()
            props[key]=old

    def test_install_never_replaces_existing_package(self):
        d=qa.Device("adb","test","test")
        d.package_paths=Mock(return_value=["/data/app/client/base.apk"])
        d.run=Mock()
        with patch.object(qa,"sha",return_value=qa.APK_SHA):
            with self.assertRaisesRegex(qa.Blocked,"existing_client_not_modified"):
                d.install_client(Path("dummy.apk"))
        d.run.assert_not_called()

    def test_acceptance_ids_cover_original_protocol(self):
        self.assertEqual(set(qa.acceptance_ids()),
            {f"{group}{i:02}" for group,n in (("A",5),("B",7),("C",9),("D",5),("E",4)) for i in range(1,n+1)})

    def test_install_passes_explicit_no_replace_and_owner_user(self):
        d=qa.Device("adb","test","test")
        d.package_paths=Mock(return_value=[])
        d.prop=Mock(return_value="35")
        d.run=Mock(side_effect=["Users:\n\tUserInfo{0:Owner:13} running","","Success"])
        d.verify_client=Mock(return_value={"verified":True})
        with patch.object(qa,"sha",return_value=qa.APK_SHA):
            self.assertEqual(d.install_client(Path("dummy.apk")),{"verified":True})
        d.run.assert_called_with("install","--no-streaming","-R","--user","0","dummy.apk",timeout=240)

    def test_install_refuses_other_users_or_retained_package(self):
        for outputs in (["Users:\n UserInfo{0:Owner:13} running\n UserInfo{10:Work:30}"],
                        ["Users:\n UserInfo{0:Owner:13} running","package:"+qa.PACKAGE]):
            d=qa.Device("adb","test","test")
            d.package_paths=Mock(return_value=[])
            d.prop=Mock(return_value="35")
            d.run=Mock(side_effect=outputs)
            with patch.object(qa,"sha",return_value=qa.APK_SHA):
                with self.assertRaises(qa.Blocked):
                    d.install_client(Path("dummy.apk"))
            self.assertFalse(any(call.args[0]=="install" for call in d.run.call_args_list))
