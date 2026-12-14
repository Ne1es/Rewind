"""Detail rendering/action routing with native widget boundary mocked."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_ui import load_screen


class DetailTests(unittest.TestCase):
    def setUp(self):
        cls=load_screen()
        self.screen=cls.__new__(cls)
        screen=self.screen
        screen.controller=Mock()
        screen.controller.locale.return_value="en"
        screen.body=Mock()
        screen.state={"active":"1","options":{"hide_text":True}}
        for attr in ("surface","row","label","column","text","emphasize","heading","button","detail_action","open_chat","request","copy_row","exclude","confirm","scope","account_label","color"):
            setattr(screen,attr,Mock())
        screen.dp=lambda n:n
        screen.scope.return_value={"account":"1","all_accounts":True}
        screen.account_label.return_value="Test account"
        self.data={"id":"entry","title":"Synthetic sender","sender":"Test","text":"REWIND_QA_001","published_ms":1760000000000,"kind":"message","category":"personal","account":"1","dialog":"2","revision":"1","message":"3","favorite":False}
        self.globals=cls.details.__globals__

    def render(self, route):
        with patch.dict(self.globals,{"GradientDrawable":Mock(),"Gravity":SimpleNamespace(CENTER=1,CENTER_VERTICAL=2),"LinearLayout":SimpleNamespace(LayoutParams=Mock()),"message_route_supported":Mock(return_value=route)}):
            self.screen.details(self.data)

    def test_details_preserve_snapshot_and_explicit_routes(self):
        self.render(True)
        s=self.screen
        self.assertIn("REWIND_QA_001",[c.args[1] for c in s.text.call_args_list])
        actions={call.args[2]:call.args[3] for call in s.detail_action.call_args_list}
        actions["Go to message"]()
        s.open_chat.assert_called_once_with(self.data,message=True)
        actions["Copy text"]()
        s.copy_row.assert_called_once_with(self.data)
        actions["Favorite"]()
        self.assertEqual(s.request.call_args.args[:2],("favorite",{"account":"1","all_accounts":True,"ids":["entry"],"value":True}))
        actions["Delete from history"]()
        s.confirm.assert_called_once()
        self.assertEqual(s.request.call_count,1)

    def test_unavailable_message_route_is_disabled_without_implicit_fallback(self):
        self.render(False)
        s=self.screen
        self.assertFalse(any(c.args[2]=="Go to message" for c in s.detail_action.call_args_list))
        disabled=next(c for c in s.button.call_args_list if c.args[1]=="Message navigation unavailable")
        self.assertFalse(disabled.kwargs["enabled"])
        s.open_chat.assert_not_called()


if __name__=="__main__":
    unittest.main()
