"""Product UI flows with receiver-strict Android models (not native evidence)."""
from datetime import datetime, timedelta
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_ui_r5_strict as strict
from plugin.src.rewind_core import UNKNOWN_ACCOUNT


class ProductController(strict.Controller):
    """Model the new minimal controller, deliberately without removed fields."""
    def __init__(self):
        super().__init__()
        self.capture_status="active_capture_running"
        self.capture_available=True
        self.saved_revision=0
        self.policy=dict(recording=True)
        self.hide_text=True
        self.row.update(account=UNKNOWN_ACCOUNT,dialog="unattributed",category="unknown",
                        kind="message",sender="",revision="abcdef0123456789")
        for key in ("favorite","viewed"):
            self.row.pop(key,None)
        self.count=1

    def history_revision(self,context):
        return self.saved_revision if context==self.scope else None

    def capture_presentation(self,context):
        if context!=self.scope:
            return None
        return (self.capture_status,self.capture_available,self.policy["recording"],True)

    def state(self):
        return dict(active=self.scope[0],eligible=list(self.scope[1]),
                    account_revision=self.scope[3],account_state_known=self.scope[2],
                    account_available=True,policy=self.policy.copy(),
                    options={"hide_text":self.hide_text},
                    product_capture=True,capture_status=self.capture_status,
                    capture_available=self.capture_available,capture_selection_available=True,
                    capture_control={"recording":self.policy["recording"],"pending":False},
                    count=self.count,storage_full=False)

    def request(self,op,params,callback):
        assert op in ("state","settings","query","detail","stats","clear","clear_preview"),op
        if op=="query":
            assert not set(params)&{"viewed","favorite","dialog","kind","category","sort","start_ms","end_ms"}
            assert params.get("all_accounts") is True
        super().request(op,params,callback)

    def reply(self,expected,*,error=None):
        if expected not in ("state","settings","query","detail","stats","clear","clear_preview"):
            return super().reply(expected,error=error)
        op,params,callback=self.pending.pop(0)
        assert op==expected,(op,expected)
        if error:
            callback({"ok":False,"error":error})
            return
        if op=="settings":
            for key,value in params["patch"].items():
                if key=="hide_text":
                    self.hide_text=value
                elif key=="reset":
                    assert value is True
                    self.hide_text=False
                else:
                    raise AssertionError("Unexpected product settings key: "+key)
        if op in ("state","settings"):
            data=self.state()
        elif op=="detail":
            assert params["id"]==self.row["id"]
            data=self.row.copy()
        elif op=="query":
            rows=[self.row.copy()] if self.count and params.get("search","") in ("","Test") else []
            data={"rows":rows,"total":len(rows)}
        elif op=="clear_preview":
            data={"total":self.count}
        elif op=="stats":
            data=dict(total=1,days={"2026-01-01":1},hours={"2":1},
                      kinds={"message":1},accounts={UNKNOWN_ACCOUNT:1},
                      sources=[dict(account=UNKNOWN_ACCOUNT,dialog="unattributed",title="Test source",count=1)])
        else:
            assert params["confirmed"] and params["all_accounts"] and params["all_local"]
            assert params["expected_count"]==self.count
            self.count=0
            data={"changed":1}
        callback({"ok":True,"data":data})


class NativeMenuItem(strict.View):
    def __init__(self,context,resource):
        super().__init__(context)
        self.resource=resource
        self.field=None
        self.expanded=False
        self.attached=True
    def isAttachedToWindow(self): return self.attached
    def setIsSearchField(self,value):
        self.field=strict.EditText(self.context) if value else None
    def getSearchField(self): return self.field
    def openSearch(self,keyboard): self.expanded=True
    def isSearchFieldVisible(self): return self.expanded


class NativeMenu:
    def __init__(self,context):
        self.context=context
        self.items={}
    def addItem(self,key,resource):
        item=NativeMenuItem(self.context,resource)
        self.items[key]=item
        return item
    def clearItems(self):
        for item in self.items.values():
            item.attached=False
        self.items.clear()


class NativeActionBar(strict.ActionBar):
    def __init__(self,context):
        super().__init__(context)
        self.menu=NativeMenu(context)
    def createMenu(self): return self.menu
    def closeSearchField(self):
        for item in self.menu.items.values():
            item.expanded=False


class ProductPolishTests(unittest.TestCase):
    def setUp(self):
        self.dispatch=strict.Dispatch()
        self.controller=ProductController()
        self.context=strict.Context()
        modules,spec,loaded=strict.load_screen(self.dispatch)
        scope=patch.dict(sys.modules,modules)
        scope.start()
        self.addCleanup(scope.stop)
        spec.loader.exec_module(loaded)
        loaded.QA_BUILD=loaded.MANUAL_QA=False
        loaded.PLUGIN_NAME="Rewind"
        loaded.time=SimpleNamespace(monotonic=lambda:self.dispatch.now)
        self.loaded=loaded
        self.screen=loaded.RewindScreen(self.controller)
        self.screen.java=strict.Fragment(self.context)

    def create(self,tab=0,*,native=True):
        if native:
            self.screen.java.actionbar=NativeActionBar(self.context)
            sys.modules["org.telegram.messenger"].R.drawable.msg_search=106
            sys.modules["org.telegram.messenger"].R.drawable.ic_ab_other=107
        self.screen.subpage={0:None,2:"statistics",3:"settings"}[tab]
        self.context.root=self.screen.createView(self.context)
        self.controller.reply("state")
        self.assertFalse(self.context.toasts)

    def click_row(self,title):
        view=next(v for v in strict.walk(self.screen.body)
                  if v.click is not None and (v.description or "").startswith(title+", "))
        view.performClick()
        return view

    def click_text(self,title):
        view=next(v for v in strict.walk(self.screen.body)
                  if isinstance(v,strict.TextView) and v.click is not None and v.text==title)
        view.performClick()
        return view

    def switches(self):
        return {v.description:v for v in strict.walk(self.screen.body) if isinstance(v,strict.Switch)}

    def card_views(self):
        return [v for v in strict.walk(self.screen.body) if v.click is not None and v.minimum_height==64]

    def test_native_history_search_settings_no_tabs_and_stale_menu(self):
        self.create()
        s=self.screen
        self.controller.reply("query")
        bar=s.java.actionbar
        self.assertEqual(bar.title,"Rewind")
        self.assertEqual(len(s.root.children),1)
        self.assertEqual(set(bar.menu.items),{1,2})
        search,settings=bar.menu.items[1],bar.menu.items[2]
        self.assertEqual((search.description,settings.description),("Search","Settings"))
        field=search.getSearchField()
        self.assertFalse(field.save_enabled)
        self.assertEqual(field.autofill,8)
        self.assertEqual(field.content_capture,8)
        self.assertEqual(field.ime_options&0x01000000,0x01000000)
        search.performClick()
        self.assertTrue(search.expanded)
        field.setText("Test")
        self.dispatch.advance(.5)
        self.assertEqual(self.controller.pending[0][1]["search"],"Test")
        self.controller.reply("query")
        settings.performClick()
        self.assertEqual(field.text,"")
        self.controller.reply("state")
        self.assertEqual(s.subpage,"settings")
        self.assertEqual(set(bar.menu.items),set())
        self.assertFalse(settings.isAttachedToWindow())
        settings.performClick()
        self.assertFalse(self.controller.pending)
        self.assertFalse(s.onBackPressed(False))
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["search"],"Test")
        self.controller.reply("query")

    def test_settings_only_minimal_features_and_incremental_hide_text(self):
        self.create(3)
        s=self.screen
        labels=strict.texts(s.body)
        self.assertEqual(set(self.switches()),{"Hide text"})
        for text in ("Statistics","Clear history","Rewind 1.0.0"):
            self.assertIn(text,labels)
        for text in ("Accounts","Categories","Recording","Record notifications","Advanced","Retention","Diagnostics","Encrypted export","Protect favorites","Protected entry","Consent to storage"):
            self.assertNotIn(text,labels)
        stat_row=next(v for v in strict.walk(s.body) if (v.description or "").startswith("Statistics, "))
        self.switches()["Hide text"].setChecked(False)
        self.assertEqual(self.controller.pending[0][1]["patch"],{"hide_text":False})
        self.controller.reply("settings")
        self.assertFalse(self.switches()["Hide text"].checked)
        self.assertTrue(stat_row.isAttachedToWindow())
        self.assertTrue(self.controller.policy["recording"])
        self.assertFalse(self.controller.pending)

    def test_account_filter_only_on_multi_account_history(self):
        self.controller.scope=("123",("123","456"),True,1)
        self.create(3)
        self.assertNotIn("Accounts",strict.texts(self.screen.body))
        self.assertNotIn("Categories",strict.texts(self.screen.body))
        self.screen.go_back()
        self.controller.reply("state")
        self.controller.reply("query")
        self.click_text("All accounts")
        self.controller.reply("state")
        self.assertFalse(self.switches())
        self.assertNotIn("Categories",strict.texts(self.screen.body))
        self.click_row("Account 2")
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["account"],"456")
        self.controller.reply("query")
        self.click_text("Account 2")
        self.controller.reply("state")
        self.click_row("All accounts")
        self.controller.reply("state")
        self.assertTrue(self.controller.pending[0][1]["all_accounts"])
        self.assertNotIn("account",self.controller.pending[0][1])
        self.controller.reply("query")

    def test_legacy_filters_not_applied_in_single_account_history(self):
        self.screen.filters={"category":"unknown","account":"123"}
        self.create()
        params=self.controller.pending[0][1]
        self.assertNotIn("category",params)
        self.assertNotIn("account",params)
        self.controller.reply("query")
        for text in ("All","All accounts","Categories"):
            self.assertNotIn(text,strict.texts(self.screen.body))

    def test_compact_history_dates_and_detail_without_viewed_or_favorite(self):
        self.create()
        s=self.screen
        op,params,callback=self.controller.pending.pop(0)
        now=datetime.now()
        rows=[dict(self.controller.row,id=str(i),published_ms=int(dt.timestamp()*1000))
              for i,dt in enumerate((now,now,now-timedelta(days=1)))]
        callback({"ok":True,"data":{"rows":rows,"total":3}})
        labels=strict.texts(s.body)
        self.assertEqual(labels.count("Today"),1)
        self.assertEqual(labels.count("Yesterday"),1)
        self.assertNotIn("Synthetic preview",labels)
        self.assertIn("Text hidden",labels)
        self.assertIn("Test source",labels)
        self.assertFalse(any("●" in text or "★" in text for text in labels))
        cards=self.card_views()
        self.assertEqual(len(cards),3)
        self.assertTrue(all(card.long_click is None for card in cards))
        cards[0].performClick()
        self.controller.reply("state")
        params=self.controller.pending[0][1]
        self.assertEqual(params["id"],"0")
        self.assertNotIn("viewed",params)
        self.controller.row["id"]="0"
        self.controller.reply("detail")
        labels=strict.texts(s.body)
        self.assertIn("Synthetic preview",labels)
        self.assertIn("Copy text",labels)
        self.assertFalse(any("favorite" in text.lower() or "Exclude" in text for text in labels))

    def test_clear_count_confirmation_and_statistics(self):
        self.create(3)
        s=self.screen
        self.click_row("Clear history")
        self.assertEqual(self.controller.pending[0][0],"clear_preview")
        self.controller.reply("clear_preview")
        self.assertTrue(any("Count: 1" in text for text in strict.texts(s.body)))
        self.click_text("Confirm")
        self.assertTrue(self.controller.pending[0][1]["confirmed"])
        self.controller.reply("clear")
        self.controller.reply("state")
        self.assertIn("0  ›",strict.texts(s.body))
        self.assertFalse(s.java.actionbar.menu.items)
        self.assertTrue(self.controller.policy["recording"])
        self.click_row("Statistics")
        self.controller.reply("state")
        self.controller.reply("stats")
        labels=strict.texts(s.body)
        self.assertIn("Total",labels)
        self.assertIn("By day",labels)
        self.assertIn("By hour",labels)
        for label in ("Favorites","Viewed","Unviewed","Types","Accounts","Sources"):
            self.assertNotIn(label,labels)
        s.go_back()
        self.controller.reply("state")
        self.assertEqual(s.subpage,"settings")

    def test_fallback_search_and_settings_when_actionbar_menu_unavailable(self):
        self.create(native=False)
        self.controller.reply("query")
        self.click_text("Settings")
        self.controller.reply("state")
        self.assertNotIn("⋮",strict.texts(self.screen.body))
        self.assertNotIn("Reset settings",strict.texts(self.screen.body))
        self.assertNotIn("Advanced",strict.texts(self.screen.body))

    def test_storage_full_status_updates_attached_history_without_reload(self):
        self.create()
        self.controller.reply("query")
        screen=self.screen
        status=screen._capture_notice_view[2]
        rows=screen.history_results
        self.assertEqual(status.visibility,8)
        self.controller.capture_status="storage_full"
        self.controller.policy["recording"]=False
        self.dispatch.advance(.5)
        self.assertEqual(status.text,"Storage full")
        self.assertEqual(status.visibility,0)
        self.assertIs(screen.history_results,rows)
        self.controller.capture_status="active_capture_running"
        self.controller.policy["recording"]=True
        self.dispatch.advance(.5)
        self.assertEqual(status.visibility,8)
        self.assertFalse(screen.state["storage_full"])

    def test_multiple_kinds_and_contrast(self):
        self.create(2)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(op,"stats")
        callback({"ok":True,"data":dict(total=3,days={"2026-01-01":3},hours={"2":3},
                 kinds={"message":2,"service":1},accounts={UNKNOWN_ACCOUNT:3},sources=[])})
        labels=strict.texts(self.screen.body)
        self.assertIn("Types",labels)
        self.assertTrue(any(label.startswith("Message · 2") for label in labels))
        self.assertNotIn("Categories",labels)
        for white,gray in ((-1,-0x101011),(-0xdfdfdf,-0xd5d5d6)):
            backgrounds=self.loaded._product_surfaces(white,gray)
            for preferred in (white,gray,-0x555556):
                value=self.loaded._readable_color(preferred,backgrounds,4.5)
                self.assertTrue(all(self.loaded._contrast(value,bg)>=4.5 for bg in backgrounds))

    def test_avatar_rejects_bad_and_oversized_data(self):
        s=self.screen
        for value in (None,"bad","A"*32769,5):
            self.assertIsNone(s._product_avatar_bitmap(value))

    def test_avatar_completes_before_attachment_and_reuses_cached_bitmap(self):
        from concurrent.futures import Future
        self.create()
        self.controller.reply("query")
        screen=self.screen
        executor=Mock()
        screen._product_avatar_executor=executor
        screen._product_avatar_pending={}
        future=Future()
        executor.submit.return_value=future
        bitmap=object()

        class Photo(strict.ImageView):
            def setImageBitmap(self,value):
                self.bitmap=value
            # Deliberately omit optional ScaleType / clipping APIs.

        with patch.object(sys.modules["android.widget"],"ImageView",Photo):
            parent=screen.column()
            row=dict(self.controller.row,avatar_png="test-avatar")
            screen.product_avatar(parent,row,40)
            slot=parent.children[0]
            self.assertFalse(slot.isAttachedToWindow())
            self.assertIsInstance(slot.children[0],strict.TextView)
            future.set_result(bitmap)
            self.dispatch.advance(.02)
            self.assertIs(slot.children[0].bitmap,bitmap)
            screen.body.addView(parent)
            self.assertTrue(slot.isAttachedToWindow())

            other=screen.column()
            screen.product_avatar(other,row,52)
            self.assertIs(other.children[0].bitmap,bitmap)
            executor.submit.assert_called_once()

            # A different image that completes after navigation cannot be
            # applied to the old slot.
            later=Future()
            executor.submit.return_value=later
            old=screen.column()
            screen.product_avatar(old,dict(row,avatar_png="other-avatar"),40)
            old_slot=old.children[0]
            screen.serial+=1
            later.set_result(object())
            self.dispatch.advance(.02)
            self.assertIsInstance(old_slot.children[0],strict.TextView)

    def test_avatar_queue_rapid_pages_never_submits_obsolete_backlog(self):
        from concurrent.futures import Future
        from hashlib import sha256
        self.create()
        screen=self.screen
        executor=Mock()
        submitted=[]
        def submit(fn,encoded):
            future=Future()
            submitted.append((encoded,future))
            return future
        executor.submit.side_effect=submit
        screen._product_avatar_executor=executor
        screen._product_avatar_pending={}
        class Photo(strict.ImageView):
            def setImageBitmap(self,value):
                self.bitmap=value
        def page(number):
            op,params,callback=self.controller.pending.pop(0)
            self.assertEqual(op,"query")
            self.assertEqual(params["offset"],number*50)
            rows=[dict(self.controller.row,id=f"{number}-{i}",avatar_png=f"photo-{number}-{i}")
                  for i in range(50)]
            callback({"ok":True,"data":{"rows":rows,"total":150}})
            return [r[3] for job in screen._product_avatar_pending.values() for r in job[1]]
        with patch.object(sys.modules["android.widget"],"ImageView",Photo):
            first=page(0)
            self.assertEqual(len(first),50)
            self.assertEqual(len(submitted),1)
            screen.page(50)
            second=page(1)
            self.assertEqual(len(second),50)
            screen.page(50)
            third=page(2)
            self.assertEqual(len(third),50)
            self.assertEqual(len(submitted),1)
            # Finishing the sole obsolete decode starts the actual current
            # page, not another stale executor task.
            submitted[0][1].set_result("obsolete")
            self.dispatch.advance(.02)
            self.assertEqual(submitted[1][0],"photo-2-0")
            for i in range(50):
                encoded,future=submitted[i+1]
                self.assertEqual(encoded,f"photo-2-{i}")
                future.set_result(encoded)
                self.dispatch.advance(.02)
            self.assertEqual(len(submitted),51)
            self.assertFalse(screen._product_avatar_pending)
            self.assertIsNone(screen._product_avatar_active)
            self.assertEqual([slot.children[0].bitmap for slot in third],
                             [f"photo-2-{i}" for i in range(50)])
            self.assertTrue(all(isinstance(slot.children[0],strict.TextView) for slot in first+second))
            self.assertNotIn(sha256(b"photo-0-0").digest(),screen._product_avatar_cache)
            self.assertLessEqual(len(screen._product_avatar_cache),48)

    def test_avatar_queue_stats_period_replacement_and_submit_retry(self):
        from concurrent.futures import Future
        self.create(2)
        screen=self.screen
        executor=Mock()
        submitted=[]
        fail_next=[True]
        def submit(fn,encoded):
            if fail_next[0]:
                fail_next[0]=False
                raise RuntimeError("temporary submission failure")
            future=Future()
            submitted.append((encoded,future))
            return future
        executor.submit.side_effect=submit
        screen._product_avatar_executor=executor
        screen._product_avatar_pending={}
        class Photo(strict.ImageView):
            def setImageBitmap(self,value):
                self.bitmap=value
        def period(number):
            op,_,callback=self.controller.pending.pop(0)
            self.assertEqual(op,"stats")
            sources=[dict(account="123",dialog=str(i),title="Same",count=1,
                          avatar_png=f"stats-{number}-{i}") for i in range(50)]
            callback({"ok":True,"data":dict(total=50,days={"2026-01-01":50},hours={"2":50},
                       kinds={},accounts={},sources=sources)})
            return [r[3] for job in screen._product_avatar_pending.values() for r in job[1]]
        with patch.object(sys.modules["android.widget"],"ImageView",Photo):
            old=period(0)
            self.assertEqual(len(old),50)
            self.assertEqual(len(submitted),1)
            self.assertEqual(submitted[0][0],"stats-0-0")
            screen.stats_range(None,None)
            current=period(1)
            self.assertEqual(len(current),50)
            self.assertEqual(len(submitted),1)
            submitted[0][1].set_result("obsolete")
            self.dispatch.advance(.02)
            self.assertEqual(submitted[1][0],"stats-1-0")
            # A failed future is retried rather than poisoning the bitmap cache.
            submitted[1][1].set_exception(RuntimeError("temporary decode failure"))
            self.dispatch.advance(.02)
            self.assertEqual(submitted[2][0],"stats-1-0")
            # Fail the completion dispatch; the UI watcher must still drain it.
            with patch.object(self.loaded,"run_on_ui_thread",side_effect=RuntimeError("dispatch failed")):
                submitted[2][1].set_result("stats-1-0")
            self.dispatch.advance(.6)
            self.assertEqual(current[0].children[0].bitmap,"stats-1-0")
            self.assertEqual(submitted[3][0],"stats-1-1")
            for i in range(1,50):
                encoded,future=submitted[i+2]
                future.set_result(encoded)
                self.dispatch.advance(.02)
            self.assertEqual([slot.children[0].bitmap for slot in current],
                             [f"stats-1-{i}" for i in range(50)])
            self.assertTrue(all(isinstance(slot.children[0],strict.TextView) for slot in old))
            self.assertFalse(screen._product_avatar_pending)
            self.assertIsNone(screen._product_avatar_active)

    def test_avatar_live_reconcile_reuses_active_image_only_for_current_owners(self):
        from concurrent.futures import Future
        self.create()
        screen=self.screen
        executor=Mock()
        future=Future()
        executor.submit.side_effect=[RuntimeError("temporary submission failure"),future]
        screen._product_avatar_executor=executor
        screen._product_avatar_pending={}
        screen._product_avatar_active=None
        class Photo(strict.ImageView):
            def setImageBitmap(self,value):
                self.bitmap=value
        with patch.object(sys.modules["android.widget"],"ImageView",Photo):
            _,_,callback=self.controller.pending.pop(0)
            row=dict(self.controller.row,id="old",avatar_png="same-photo")
            callback({"ok":True,"data":{"rows":[row],"total":1}})
            old_slot=next(iter(screen._product_avatar_pending.values()))[1][0][3]
            self.assertIsNone(screen._product_avatar_active)
            # No additional render is needed to retry the one visible image.
            self.dispatch.advance(.6)
            self.assertIs(screen._product_avatar_active[1],future)
            self.assertEqual(executor.submit.call_count,2)
            screen.render_rows({"rows":[dict(row,id="new")],"total":1})
            job=next(iter(screen._product_avatar_pending.values()))
            self.assertEqual(len(job[1]),1)
            new_slot=job[1][0][3]
            self.assertIsNot(old_slot,new_slot)
            self.assertFalse(old_slot.isAttachedToWindow())
            future.set_result("shared")
            self.dispatch.advance(.02)
            self.assertIsInstance(old_slot.children[0],strict.TextView)
            self.assertEqual(new_slot.children[0].bitmap,"shared")
            self.assertEqual(executor.submit.call_count,2)

    def test_same_statistics_result_keeps_native_chart_views(self):
        self.create(2)
        self.controller.reply("stats")
        screen=self.screen
        original=tuple(screen.stats_box.children)
        screen.stats_range(*screen.stats_period)
        self.controller.reply("stats")
        self.assertEqual(tuple(screen.stats_box.children),original)

    def test_chart_period_motion_interrupts_at_displayed_height_and_cancels(self):
        enabled=Mock(return_value=True)
        animation=strict.module("android.animation",ValueAnimator=SimpleNamespace(areAnimatorsEnabled=enabled))
        with patch.dict(sys.modules,{"android.animation":animation}):
            self.create(2)
            s=self.screen
            def deliver(counts):
                op,_,callback=self.controller.pending.pop(0)
                self.assertEqual(op,"stats")
                callback({"ok":True,"data":dict(total=sum(counts.values()),days={"2026-01-01":sum(counts.values())},
                          hours=counts,kinds={},accounts={},sources=[])})
            deliver({"2":1,"3":2})
            key=("hours","02")
            def fill():
                return next(entry[1] for entry in s._chart_entries if entry[0]==key)
            self.assertEqual(fill().params.height,0)
            self.dispatch.advance(.048)
            partial=fill().params.height
            self.assertGreater(partial,0)
            self.assertLess(partial,44)
            old_fill=fill()
            s.stats_range(None,None)
            self.dispatch.advance(.24)
            self.assertEqual(old_fill.params.height,partial)
            deliver({"2":4,"3":1})
            new_fill=fill()
            self.assertEqual(new_fill.params.height,partial)
            self.dispatch.advance(.072)
            self.assertGreater(new_fill.params.height,partial)
            self.dispatch.advance(.24)
            self.assertEqual(new_fill.params.height,88)
            self.assertIsNone(s._chart_motion)

            s.stats_range(None,None)
            deliver({"2":1,"3":4})
            self.dispatch.advance(.048)
            active_fill=fill()
            value=active_fill.params.height
            self.assertGreater(value,22)
            self.assertLess(value,88)
            s.reset_private()
            self.dispatch.advance(.4)
            self.assertEqual(active_fill.params.height,value)
            self.assertIsNone(s._chart_motion)
            self.assertEqual(s._chart_entries,[])

    def test_chart_reduced_motion_and_source_avatar_metadata(self):
        animation=strict.module("android.animation",ValueAnimator=SimpleNamespace(areAnimatorsEnabled=lambda:False))
        with patch.dict(sys.modules,{"android.animation":animation}):
            self.create(2)
            s=self.screen
            op,_,callback=self.controller.pending.pop(0)
            self.assertEqual(op,"stats")
            sources=[dict(account="123",dialog="one",title="Same",count=2,avatar_png="photo-one"),
                     dict(account="123",dialog="two",title="Same",count=1,avatar_png="photo-two")]
            with patch.object(s,"product_avatar",wraps=lambda *a,**kw:None) as avatar:
                callback({"ok":True,"data":dict(total=3,days={"2026-01-01":3},hours={"2":3},
                           kinds={},accounts={},sources=sources)})
            self.assertEqual([call.args[1]["avatar_png"] for call in avatar.call_args_list],
                             ["photo-one","photo-two"])
            self.assertEqual([call.args[1]["dialog"] for call in avatar.call_args_list],
                             ["one","two"])
            self.assertTrue(all(call.kwargs["owner"] is s._stats_avatar_token for call in avatar.call_args_list))
            self.assertEqual(s._chart_values[("hours","02")],88)
            self.assertAlmostEqual(s._chart_values[("sources",("123","one"))],.6667,places=4)
            self.assertIsNone(s._chart_motion)

    def test_deletion_detaches_removed_row_and_animates_retained_rows(self):
        self.create()
        s=self.screen
        _,_,callback=self.controller.pending.pop(0)
        rows=[dict(self.controller.row,id=str(i)) for i in range(3)]
        callback({"ok":True,"data":{"rows":rows,"total":3}})
        old=[s._history_cache[1][("row",str(i))][1] for i in range(3)]
        with patch.object(s,"animate_content") as animate:
            s.render_rows({"rows":rows[1:],"total":2})
        self.assertFalse(old[0].isAttachedToWindow())
        self.assertIs(s._history_cache[1][("row","1")][1],old[1])
        self.assertIs(s._history_cache[1][("row","2")][1],old[2])
        self.assertTrue(old[1].isAttachedToWindow())
        self.assertEqual([call.args[0] for call in animate.call_args_list],old[1:])
        self.assertEqual([call.kwargs["from_y"] for call in animate.call_args_list],[64,64])

    def assert_theme_preserves_search_and_scroll(self,native):
        self.create(native=native)
        self.controller.reply("query")
        s=self.screen
        field=s._product_search
        field.setText("Test")
        s.scroll.scrollTo(0,42)
        s.onThemeColorsChanged()
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["search"],"Test")
        self.controller.reply("query")
        self.dispatch.advance(.01)
        self.assertEqual(s.scroll.getScrollY(),42)
        self.assertEqual(s._product_search.text,"Test")

    def test_native_theme_change_preserves_search_and_scroll(self):
        self.assert_theme_preserves_search_and_scroll(True)

    def test_fallback_theme_change_preserves_search_and_scroll(self):
        self.assert_theme_preserves_search_and_scroll(False)

    def test_capture_commit_updates_only_changed_rows_and_does_not_query_when_idle(self):
        self.create(0)
        s=self.screen
        self.controller.reply("query")
        old=next(v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64)
        root=s.root
        results=s.history_results
        requests=len(self.controller.requests)
        s._history_requery(s.visible_scope)
        self.assertEqual(len(self.controller.requests),requests)
        self.controller.saved_revision+=1
        s._history_requery(s.visible_scope)
        s._history_requery(s.visible_scope)
        self.assertEqual(len(self.controller.pending),1)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(op,"query")
        new=dict(self.controller.row,id="second",published_ms=self.controller.row["published_ms"]+1)
        callback({"ok":True,"data":{"rows":[new,self.controller.row.copy()],"total":2}})
        cards=[v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64]
        self.assertIs(cards[1],old)
        self.assertIs(s.root,root)
        self.assertIs(s.history_results,results)
        self.assertTrue(old.isAttachedToWindow())
        self.assertIsNone(old.long_click)
        s.reset_private()
        self.assertIsNone(s._history_cache)
        self.assertIsNone(s._history_data)
        self.assertIsNone(s._history_requery)


    def test_live_update_defers_while_scrolled_and_retries_after_return(self):
        self.create(0)
        s=self.screen
        self.controller.reply("query")
        old=next(v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64)
        self.controller.saved_revision+=1
        s.scroll.scrollTo(0,200)
        s._history_requery(s.visible_scope)
        self.assertFalse(self.controller.pending)
        s.scroll.scrollTo(0,0)
        s._history_requery(s.visible_scope)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(op,"query")
        s.scroll.scrollTo(0,300)
        new=dict(self.controller.row,id="second",published_ms=self.controller.row["published_ms"]+1)
        callback({"ok":True,"data":{"rows":[new,self.controller.row.copy()],"total":2}})
        self.assertTrue(old.isAttachedToWindow())
        self.assertEqual(len([v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64]),1)
        self.assertEqual(s.scroll.getScrollY(),300)
        s.scroll.scrollTo(0,0)
        s._history_requery(s.visible_scope)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(op,"query")
        callback({"ok":True,"data":{"rows":[new,self.controller.row.copy()],"total":2}})
        self.assertEqual(len([v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64]),2)
        self.assertTrue(old.isAttachedToWindow())


    def test_page_navigation_detaches_old_actions_and_bounds_last_page(self):
        self.create(0)
        s=self.screen
        op,params,callback=self.controller.pending.pop(0)
        callback({"ok":True,"data":{"rows":[self.controller.row.copy()],"total":51}})
        root=s.root
        results=s.history_results
        old_card=next(v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64)
        next_button=self.click_text("Next")
        next_button.performClick()
        self.assertEqual(s.offset,50)
        self.assertFalse(old_card.isAttachedToWindow())
        self.assertFalse(next_button.isAttachedToWindow())
        self.assertEqual(len(self.controller.pending),1)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(params["offset"],50)
        callback({"ok":True,"data":{"rows":[dict(self.controller.row,id="last")],"total":51}})
        self.assertIs(s.root,root)
        self.assertIs(s.history_results,results)
        self.assertNotIn("Next",strict.texts(s.body))
        self.assertIn("Previous",strict.texts(s.body))


    def test_retry_owns_one_request_and_live_failure_preserves_rows(self):
        self.create(0)
        s=self.screen
        self.controller.reply("query",error="queue_full")
        retry=self.click_text("Retry")
        retry.performClick()
        self.assertEqual(len(self.controller.pending),1)
        self.controller.saved_revision+=1
        s._history_requery(s.visible_scope)
        self.assertEqual(len(self.controller.pending),1)
        self.controller.reply("query")
        old=next(v for v in strict.walk(s.body) if v.click is not None and v.minimum_height==64)
        self.controller.saved_revision+=1
        s._history_requery(s.visible_scope)
        self.controller.reply("query",error="queue_full")
        self.assertTrue(old.isAttachedToWindow())
        self.assertIsNotNone(s._history_data)
        s._history_requery(s.visible_scope)
        self.assertFalse(self.controller.pending)
        self.controller.saved_revision+=1
        s._history_requery(s.visible_scope)
        self.controller.reply("query")
        self.assertTrue(old.isAttachedToWindow())


    def test_last_page_disappears_during_query(self):
        self.create(0)
        s=self.screen
        op,params,callback=self.controller.pending.pop(0)
        callback({"ok":True,"data":{"rows":[self.controller.row.copy()],"total":51}})
        self.click_text("Next")
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(params["offset"],50)
        callback({"ok":True,"data":{"rows":[],"total":50}})
        self.assertEqual(s.offset,0)
        self.assertEqual(len(self.controller.pending),1)
        op,params,callback=self.controller.pending.pop(0)
        self.assertEqual(params["offset"],0)
        callback({"ok":True,"data":{"rows":[self.controller.row.copy()],"total":50}})
        self.assertNotIn("Previous",strict.texts(s.body))
        self.assertNotIn("No records on this page",strict.texts(s.body))


    def test_animation_respects_system_setting_detachment_and_failure(self):
        self.create(3)
        s=self.screen
        animator=Mock()
        for name in ("alpha","translationY","setDuration"):
            getattr(animator,name).return_value=animator
        view=Mock()
        view.animate.return_value=animator
        view.isAttachedToWindow.return_value=True
        enabled=Mock(return_value=True)
        animation=strict.module("android.animation",ValueAnimator=SimpleNamespace(areAnimatorsEnabled=enabled))
        with patch.dict(sys.modules,{"android.animation":animation}):
            view.getAlpha.return_value=1.0
            view.getTranslationY.return_value=0.0
            s.animate_content(view,slide=True)
            view.setAlpha.assert_called_once_with(.90)
            view.setTranslationY.assert_called_once_with(4.0)
            animator.setDuration.assert_called_once_with(240)
            animator.start.assert_called_once_with()
            view.reset_mock()
            animator.reset_mock()
            view.getAlpha.return_value=.95
            view.getTranslationY.return_value=2.0
            s.animate_content(view,slide=True)
            animator.cancel.assert_called_once_with()
            view.setAlpha.assert_not_called()
            view.setTranslationY.assert_not_called()
            animator.start.assert_called_once_with()
            view.reset_mock()
            animator.reset_mock()
            enabled.return_value=False
            s.animate_content(view)
            view.animate.assert_not_called()
            enabled.return_value=True
            view.isAttachedToWindow.return_value=False
            s.animate_content(view)
            view.animate.assert_not_called()
            view.isAttachedToWindow.return_value=True
            animator.start.side_effect=RuntimeError("optional animation failure")
            s.animate_content(view)
            view.setAlpha.assert_called_with(1.0)
            view.setTranslationY.assert_called_with(0.0)
        self.assertFalse(self.context.toasts)


    def test_ripple_wraps_existing_background_without_changing_action(self):
        self.create(3)
        s=self.screen
        view=Mock()
        existing=object()
        view.getBackground.return_value=existing
        ripple=Mock()
        drawable=strict.module("android.graphics.drawable",RippleDrawable=ripple,
                               GradientDrawable=strict.GradientDrawable)
        with patch.dict(sys.modules,{"android.graphics.drawable":drawable}):
            s.ripple(view,20)
        ripple.assert_called_once()
        self.assertIs(ripple.call_args.args[1],existing)
        self.assertEqual(ripple.call_args.args[2].radius,20)
        view.setBackground.assert_called_once_with(ripple.return_value)
        view.setOnClickListener.assert_not_called()


if __name__=='__main__':
    unittest.main()
