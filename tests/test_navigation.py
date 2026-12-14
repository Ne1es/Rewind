"""Host tests for explicit native navigation; no Android runtime or user data."""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import plugin.src.android_integration as integration


class Bundle(dict):
    def putLong(self, key, value):
        self[key] = value

    def putInt(self, key, value):
        self[key] = value


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.account = SimpleNamespace(isClientActivated=lambda: True, getClientUserId=lambda: 123)
        self.user_config = SimpleNamespace(selectedAccount=0, MAX_ACCOUNT_COUNT=1,
                                           getInstance=Mock(return_value=self.account))
        self.peer = SimpleNamespace(migrated_to=None)
        self.mc = SimpleNamespace(getUser=Mock(return_value=self.peer),
                                  getChat=Mock(return_value=self.peer),
                                  checkCanOpenChat=Mock(return_value=True))
        self.chat = Mock()
        self.chat_activity = Mock(return_value=self.chat)
        self.fragment = Mock()
        self.fragment.getCurrentAccount.return_value = 0
        self.fragment.presentFragment.return_value = True
        self.chat_object = SimpleNamespace(isForum=Mock(return_value=False),
                                           isMonoForum=Mock(return_value=False),
                                           isNotInChat=Mock(return_value=False))
        self.dialog_object = SimpleNamespace(isUserDialog=lambda value: 0 < value < 2**62,
                                             isChatDialog=lambda value: value < 0)
        modules = {}
        for name, attributes in {
            "android.os": {"Bundle": Bundle},
            "java.lang": {"Long": int},
            "org.telegram.messenger": {"UserConfig": self.user_config,
                "MessagesController": SimpleNamespace(getInstance=lambda slot: self.mc),
                "ChatObject": self.chat_object, "DialogObject": self.dialog_object},
            "org.telegram.ui": {"ChatActivity": self.chat_activity},
        }.items():
            module = modules[name] = ModuleType(name)
            for key, value in attributes.items():
                setattr(module, key, value)
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.version = patch.object(integration, "app_context")
        context = self.version.start().return_value
        self.addCleanup(self.version.stop)
        context.getPackageName.return_value = "com.exteragram.messenger"
        self.package = context.getPackageManager.return_value.getPackageInfo.return_value
        self.package.versionName = "13.2.2"
        self.package.versionCode = 73039
        self.row = {"account": "123", "dialog": "456", "message": "789", "category": "personal"}

    def test_exact_route_only_requests_native_navigation(self):
        self.assertTrue(integration.navigate(self.fragment, self.row, message=True))
        self.mc.checkCanOpenChat.assert_called_once_with({"user_id": 456, "message_id": 789}, self.fragment)
        self.chat_activity.assert_called_once_with({"user_id": 456, "message_id": 789})
        self.chat.setCurrentAccount.assert_called_once_with(0)
        self.fragment.presentFragment.assert_called_once_with(self.chat)

    def test_account_enumeration_distinguishes_logout_from_unknown(self):
        self.assertEqual(integration.accounts(),("123",("123",)))
        for count in (0,-1,65):
            self.user_config.MAX_ACCOUNT_COUNT=count
            with self.assertRaises(RuntimeError):
                integration.accounts()
        self.user_config.MAX_ACCOUNT_COUNT=1
        self.user_config.selectedAccount=1
        with self.assertRaises(RuntimeError):
            integration.accounts()
        self.user_config.selectedAccount=0
        self.account.getClientUserId=lambda:0
        with self.assertRaises(RuntimeError):
            integration.accounts()
        self.account.isClientActivated=lambda:False
        self.assertEqual(integration.accounts(),(None,()))
        self.account.isClientActivated=Mock(side_effect=[False,True])
        with self.assertRaises(RuntimeError):
            integration.accounts()

    def test_account_enumeration_rejects_duplicate_or_unresolved_slots(self):
        self.user_config.MAX_ACCOUNT_COUNT=2
        with self.assertRaises(RuntimeError):
            integration.accounts()
        unknown=SimpleNamespace(isClientActivated=lambda:True,getClientUserId=lambda:0)
        self.user_config.getInstance.side_effect=lambda slot:self.account if slot==0 else unknown
        with self.assertRaises(RuntimeError):
            integration.accounts()

    def test_unknown_or_invalid_message_has_separate_chat_fallback(self):
        for value in ("", "0", "-1", "abc", " 1", "2147483648", "１２"):
            row = dict(self.row, message=value)
            self.assertFalse(integration.message_route_supported(row))
            self.assertFalse(integration.navigate(self.fragment, row, message=True))
        self.chat_activity.assert_not_called()
        self.assertTrue(integration.navigate(self.fragment, dict(self.row, message="")))
        self.chat_activity.assert_called_once_with({"user_id": 456})

    def test_wrong_build_blocks_message_route_but_not_explicit_chat_route(self):
        self.package.versionCode = 73040
        self.assertFalse(integration.message_route_supported(self.row))
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.chat_activity.assert_not_called()
        self.assertTrue(integration.navigate(self.fragment, self.row))

    def test_account_mismatch_or_change_before_present_fails_closed(self):
        self.fragment.getCurrentAccount.return_value = 1
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.fragment.getCurrentAccount.return_value = 0
        self.mc.checkCanOpenChat.side_effect = lambda *_: setattr(self.user_config, "selectedAccount", 1) or True
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.fragment.presentFragment.assert_not_called()

    def test_missing_or_restricted_peer_does_not_open(self):
        self.mc.getUser.return_value = None
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.mc.getUser.return_value = self.peer
        self.mc.checkCanOpenChat.return_value = False
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.chat_activity.assert_not_called()

    def test_forum_migration_and_membership_uncertainty_leave_only_chat_fallback(self):
        row = dict(self.row, dialog="-456", category="group")
        for flag in (self.chat_object.isForum, self.chat_object.isMonoForum, self.chat_object.isNotInChat):
            flag.return_value = True
            self.assertFalse(integration.navigate(self.fragment, row, message=True))
            flag.return_value = False
        self.peer.migrated_to = object()
        self.assertFalse(integration.navigate(self.fragment, row, message=True))
        self.chat_activity.assert_not_called()
        self.assertTrue(integration.navigate(self.fragment, row))
        self.chat_activity.assert_called_once_with({"chat_id": 456})

    def test_secret_and_non_chat_dialogs_not_opened(self):
        for row in (dict(self.row, dialog=str(2**62+1)), dict(self.row, category="service"),
                    dict(self.row, dialog="-456"), dict(self.row, dialog="0")):
            self.assertFalse(integration.navigate(self.fragment, row))
            self.assertFalse(integration.navigate(self.fragment, row, message=True))
        self.fragment.presentFragment.assert_not_called()

    def test_present_failure_is_not_success_or_implicit_fallback(self):
        self.fragment.presentFragment.return_value = False
        self.assertFalse(integration.navigate(self.fragment, self.row, message=True))
        self.chat_activity.assert_called_once_with({"user_id": 456, "message_id": 789})


if __name__ == "__main__":
    unittest.main()
