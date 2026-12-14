"""Behavioral checks for r4 journal UI; Android widgets are synthetic."""
from datetime import datetime
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_ui import load_screen


class DesignTests(unittest.TestCase):
    def setUp(self):
        cls=load_screen()
        self.screen=cls.__new__(cls)
        s=self.screen
        s.alive=s.visible=True
        s.context=Mock()
        s.serial=1
        s.tab=0
        s.subpage=s.detail_id=None
        s.filters={}
        s.selected=set()
        s.offset=s.scroll_y=0
        s.body=Mock()
        s.history_results=Mock()
        s.stats_box=Mock()
        s.stats_generation=0
        s.state={"active":"123","eligible":["123"],"options":{"hide_text":True},
                 "policy":{"recording":False},"capture_status":"experimental_capture_binding"}
        s.controller=Mock()
        s.controller.locale.return_value="en"
        s.visible_scope=("123",("123",),True,1)
        s.controller.account_context.return_value=s.visible_scope
        s.text=Mock()
        s.button=Mock()
        s.request=Mock()
        s.say=Mock()
        s.render_rows=Mock()
        self.ns=cls.observe_search.__globals__

    def test_debounce_rejects_stale_replies_including_return_to_same_query(self):
        s=self.screen
        s.tab=1
        s.filters={"account":"123","all_accounts":True,"search":"first"}
        s.selected={"old"}
        s.offset=50
        field=Mock()
        field.getText.return_value="first"
        clock=[0.0]
        queued=[]
        with patch.dict(self.ns,{"time":SimpleNamespace(monotonic=lambda:clock[0]),
                                 "run_on_ui_thread":lambda fn,delay:queued.append(fn)}):
            s.observe_search(field,s.history_results)
            self.assertEqual(s.request.call_count,1)
            _,params,old,old_failure=s.request.call_args.args
            self.assertEqual(params,{"account":"123","all_accounts":True,"search":"first",
                                     "favorite":True,"offset":50,"limit":50})
            field.getText.return_value="other"
            # Reply before the next observation: widget text is already new.
            old({"rows":[],"total":0})
            old_failure("old_failure")
            s.render_rows.assert_not_called()
            self.assertEqual(s.text.call_count,0)
            clock[0]=0.1
            queued.pop(0)()
            self.assertEqual(s.request.call_count,1)
            self.assertEqual(s.filters["search"],"other")
            s.controller.cancel_queries.assert_called_once_with()
            self.assertEqual(s.offset,0)
            self.assertFalse(s.selected)
            field.getText.return_value="first"
            clock[0]=0.2
            queued.pop(0)()
            old({"rows":[],"total":0})
            s.render_rows.assert_not_called()
            clock[0]=0.49
            queued.pop(0)()
            self.assertEqual(s.request.call_count,1)
            clock[0]=0.51
            queued.pop(0)()
            self.assertEqual(s.request.call_count,2)
            _,params,new,_=s.request.call_args.args
            self.assertEqual(params["search"],"first")
            self.assertEqual(params["offset"],0)
            data={"rows":[],"total":0}
            old(data)
            s.render_rows.assert_not_called()
            new(data)
            s.render_rows.assert_called_once_with(data)
            s.serial+=1
            queued.pop(0)()
            self.assertFalse(queued)
            new(data)
            self.assertEqual(s.render_rows.call_count,1)

    def test_clear_search_preserves_scope_and_resets_paging(self):
        s=self.screen
        s.filters={"search":"one","category":"personal","account":"123","all_accounts":True}
        s.selected={"old"}
        s.offset=50
        s.sync_search("")
        self.assertEqual(s.filters,{"category":"personal","account":"123","all_accounts":True})
        self.assertEqual(s.offset,0)
        self.assertEqual(s.selected,set())

    def test_detached_and_old_account_widgets_cannot_act(self):
        s=self.screen
        view=Mock()
        view.isAttachedToWindow.return_value=True
        action=Mock()
        invoke=s.guarded_action(view,action)
        self.assertTrue(invoke())
        action.assert_called_once_with()
        view.isAttachedToWindow.return_value=False
        self.assertFalse(invoke())
        view.isAttachedToWindow.return_value=True
        old_scope=s.visible_scope
        s.controller.account_context.return_value=("456",("456",),True,2)
        self.assertFalse(invoke())
        s.visible_scope=s.controller.account_context.return_value
        self.assertFalse(invoke())
        s.visible_scope=old_scope
        s.controller.account_context.return_value=old_scope
        s.serial+=1
        self.assertFalse(invoke())
        action.assert_called_once_with()

    def test_stats_rejects_previous_period_success_and_error(self):
        s=self.screen
        s.stats_period_controls=Mock()
        s.render_stats=Mock()
        s.filters={"all_accounts":True,"account":"123"}
        s.stats_range(100,200)
        _,params,old,old_failure=s.request.call_args.args
        self.assertEqual(params,{"all_accounts":True,"account":"123","start_ms":100,"end_ms":200})
        s.stats_range(200,300)
        _,params,new,_=s.request.call_args.args
        self.assertEqual(s.stats_period,(200,300))
        self.assertEqual(params["start_ms"],200)
        before=s.text.call_count
        old({"total":99})
        old_failure("stale")
        self.assertEqual(s.text.call_count,before)
        s.render_stats.assert_not_called()
        new({"total":2})
        s.render_stats.assert_called_once_with({"total":2})

    def test_daily_graph_uses_calendar_gaps_and_clips_long_ranges(self):
        s=self.screen
        stamp=lambda y,m,d:int(datetime(y,m,d).timestamp()*1000)
        values={"2026-01-01":2,"2026-01-03":4}
        graph,clipped=s.daily_series(values,(stamp(2026,1,1),stamp(2026,1,4)))
        self.assertEqual(graph,[("01.01",2),("02.01",0),("03.01",4)])
        self.assertFalse(clipped)
        graph,clipped=s.daily_series(values,(stamp(2026,1,1),stamp(2026,3,1)))
        self.assertTrue(clipped)
        self.assertEqual(len(graph),30)
        self.assertEqual(graph[-1],("28.02",0))
        self.assertEqual(s.daily_series({},(None,None)),([],False))

    def test_stat_widgets_use_only_aggregate_data(self):
        s=self.screen
        s.row=Mock(return_value=Mock())
        s.stat_tile=Mock()
        s.surface=Mock(return_value=Mock())
        s.heading=Mock()
        s.bar_chart=Mock()
        s.distribution=Mock()
        s.setting_row=Mock()
        s.source_filter=Mock()
        s.stats_period=(None,None)
        source={"account":"123","dialog":"456","title":"actual source","count":3}
        data={"total":3,"viewed":1,"favorites":2,"days":{"2026-01-01":3},
              "hours":{"2":2,"23":1},"categories":{"personal":3},"kinds":{"message":3},
              "accounts":{"123":3},"sources":[source]}
        s.render_stats(data)
        self.assertEqual([call.args[1:] for call in s.stat_tile.call_args_list],
                         [("Total",3),("Favorites",2),("Viewed",1),("Unviewed",2)])
        daily,hours=[call.args[1] for call in s.bar_chart.call_args_list]
        self.assertEqual(daily,[("01.01",3)])
        self.assertEqual(len(hours),24)
        self.assertEqual(hours[2],("02",2))
        self.assertEqual(hours[23],("23",1))
        self.assertEqual(sum(v for _,v in hours),3)
        self.assertEqual(s.distribution.call_args_list[0].args[1:],
                         ([("Personal",3)],3))
        self.assertEqual(s.setting_row.call_args.args[1:3],("actual source",3))
        s.setting_row.call_args.args[3]()
        s.source_filter.assert_called_once_with(source)
        s.bar_chart.reset_mock()
        s.distribution.reset_mock()
        s.setting_row.reset_mock()
        s.render_stats({"total":0,"viewed":0,"favorites":0})
        s.bar_chart.assert_not_called()
        s.distribution.assert_not_called()
        s.setting_row.assert_not_called()

    def test_switch_waits_for_confirmed_state_and_respects_disabled_gate(self):
        s=self.screen
        s.settings_group=Mock()
        s.row=Mock(return_value=Mock())
        s.row_divider=Mock()
        s.label=Mock(return_value=Mock())
        s.dp=lambda x:x
        s.color=Mock(return_value=0)
        widget=Mock()
        android=ModuleType("android.widget")
        android.Switch=Mock(return_value=widget)
        params=Mock()
        action=Mock()
        with patch.dict(sys.modules,{"android.widget":android}),patch.dict(self.ns,{
            "Gravity":SimpleNamespace(CENTER_VERTICAL=16),
            "LinearLayout":SimpleNamespace(LayoutParams=params),
            "OnClickListener":lambda fn:fn}):
            s.switch("Recording",False,action)
            widget.setChecked.assert_called_once_with(False)
            widget.setOnClickListener.call_args.args[0](None)
            widget.setChecked.assert_called_with(False)
            action.assert_called_once_with(True)
            s.serial+=1
            widget.setOnClickListener.call_args.args[0](None)
            action.assert_called_once_with(True)
            action.reset_mock()
            widget.reset_mock()
            s.switch("Recording",False,action,enabled=False)
            widget.setEnabled.assert_called_once_with(False)
            widget.setOnClickListener.assert_not_called()
            action.assert_not_called()

    def test_account_name_is_local_and_ordinal_kept_when_cache_matches(self):
        s=self.screen
        user=SimpleNamespace(id=123,first_name="Local",last_name="Name")
        config=Mock()
        config.isClientActivated.return_value=True
        config.getClientUserId.return_value=123
        config.getCurrentUser.return_value=user
        messenger=ModuleType("org.telegram.messenger")
        messenger.UserConfig=SimpleNamespace(MAX_ACCOUNT_COUNT=1,getInstance=lambda _:config)
        with patch.dict(sys.modules,{"org.telegram.messenger":messenger}),patch.dict(self.ns,{
            "QA_BUILD":True,"MANUAL_QA":True}):
            self.assertEqual(s.account_display("123"),"Local Name\nAccount 1 (current)")
            user.id=456
            self.assertEqual(s.account_display("123"),"Account 1 (current)")
            user.id=123
            s.controller.account_context.return_value=("456",("456",),True,2)
            self.assertEqual(s.account_display("123"),"Account 1 (current)")
        self.assertEqual(s.filters,{})

    def test_native_checked_listener_handles_drag_without_optimistic_state(self):
        s=self.screen
        s.settings_group=Mock()
        s.row=Mock(return_value=Mock())
        s.row_divider=Mock()
        s.label=Mock(return_value=Mock())
        s.dp=lambda x:x
        s.color=Mock(return_value=0)
        widget=Mock()
        android=ModuleType("android.widget")
        android.Switch=Mock(return_value=widget)
        android.CompoundButton=SimpleNamespace(OnCheckedChangeListener=object)
        java=ModuleType("java")
        java.dynamic_proxy=lambda interface:object
        action=Mock()
        with patch.dict(sys.modules,{"android.widget":android,"java":java}),patch.dict(self.ns,{
            "Gravity":SimpleNamespace(CENTER_VERTICAL=16),
            "LinearLayout":SimpleNamespace(LayoutParams=Mock()),
            "OnClickListener":lambda fn:fn}):
            s.switch("Recording",False,action)
            listener=widget.setOnCheckedChangeListener.call_args.args[0]
            widget.setOnClickListener.assert_not_called()
            widget.setChecked.side_effect=lambda checked:listener.onCheckedChanged(widget,checked)
            listener.onCheckedChanged(widget,True)
            widget.setChecked.assert_called_with(False)
            action.assert_called_once_with(True)
            s.serial+=1
            listener.onCheckedChanged(widget,True)
            action.assert_called_once_with(True)

    def test_custom_range_fallback_is_inclusive_and_rejects_reversed_dates(self):
        s=self.screen
        a,b=Mock(),Mock()
        a.getText.return_value="2026-02-01"
        b.getText.return_value="2026-02-03"
        s.field=Mock(side_effect=[a,b])
        action=Mock()
        with patch.dict(sys.modules,{"android.widget":ModuleType("android.widget")}):
            s.date_range_controls(s.body,action)
        apply=s.button.call_args.args[2]
        apply()
        expected=(int(datetime(2026,2,1).timestamp()*1000),int(datetime(2026,2,4).timestamp()*1000))
        action.assert_called_once_with(*expected)
        action.reset_mock()
        b.getText.return_value="2026-01-31"
        apply()
        action.assert_not_called()
        s.say.assert_called_once()

    def test_qa_notice_reports_disabled_recording_with_bound_capture(self):
        s=self.screen
        s.qa_diagnostics_link=Mock()
        with patch.dict(self.ns,{"QA_BUILD":True,"MANUAL_QA":True}):
            s.capture_notice()
        message=s.text.call_args.args[1]
        self.assertIn("Capture disabled",message)
        self.assertIn("REWIND_QA_",message)
        s.qa_diagnostics_link.assert_called_once_with()


if __name__=="__main__":
    unittest.main()
