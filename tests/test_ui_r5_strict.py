"""Receiver-strict host smoke test of the actual r4/r5 fragment flow.

No arbitrary Mock attributes, no bypasses of layout, request or rendering.
Framework signatures distinguish View.setMinimumHeight from TextView.setMinHeight.
The fake tree and queued controller replies are not a device/Chaquopy runtime.
"""
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from plugin.src.rewind_core import Policy
from plugin.src.qa_diagnostics import Diagnostics


class LayoutParams:
    def __init__(self,width,height,weight=0.0):
        assert type(width) is int and type(height) is int
        assert type(weight) in (float,int)
        self.width,self.height,self.weight=width,height,weight
        self.gravity=0
        self.margins=(0,0,0,0)

    def setMargins(self,left,top,right,bottom):
        self.margins=(left,top,right,bottom)


class FrameParams:
    def __init__(self,width,height):
        assert type(width) is int and type(height) is int
        self.width,self.height=width,height


class View:
    def __init__(self,context):
        self.context=context
        self.parent=None
        self.minimum_height=0
        self.selected=False
        self.enabled=True
        self.description=None
        self.click=None
        self.long_click=None
        self.params=None
        self.padding=(0,0,0,0)
        self.background=None
        self.width=320
        self.right=100

    def setMinimumHeight(self,height):
        if self.context.fail_tab_height and height==64:
            self.context.fail_tab_height=False
            raise TypeError("PRIVATE_WIDGET_PAYLOAD")
        self.minimum_height=height
    def setSelected(self,value): self.selected=value
    def setEnabled(self,value): self.enabled=value
    def setVisibility(self,value): self.visibility=value
    def setSaveEnabled(self,value): self.save_enabled=value
    def setSaveFromParentEnabled(self,value): self.save_from_parent=value
    def setImportantForAutofill(self,value): self.autofill=value
    def setImportantForContentCapture(self,value): self.content_capture=value
    def setFocusable(self,value): self.focusable=value
    def setContentDescription(self,value): self.description=value
    def setImportantForAccessibility(self,value): self.accessibility=value
    def setPadding(self,l,t,r,b): self.padding=(l,t,r,b)
    def setBackground(self,value): self.background=value
    def setBackgroundColor(self,value): self.background_color=value
    def setLayoutParams(self,params): self.params=params
    def setOnClickListener(self,listener): self.click=listener
    def setOnLongClickListener(self,listener): self.long_click=listener
    def getRootWindowInsets(self): return Insets()
    def getWidth(self): return self.width
    def getRight(self): return self.right
    def isAttachedToWindow(self):
        return self is self.context.root or (self.parent is not None and self.parent.isAttachedToWindow())
    def performClick(self):
        if self.enabled and self.click is not None:
            self.click(self)


class ViewGroup(View):
    def __init__(self,context):
        super().__init__(context)
        self.children=[]

    def addView(self,view,params=None,index_params=None):
        assert isinstance(view,View) and view.parent is None
        index=len(self.children)
        if index_params is not None:
            index,params=params,index_params
        if params is not None:
            assert isinstance(params,self.LayoutParams)
        view.parent=self
        view.params=params
        self.children.insert(index,view)

    def removeView(self,view):
        self.children.remove(view)
        view.parent=None

    def getChildCount(self): return len(self.children)
    def removeAllViews(self):
        for child in self.children:
            child.parent=None
        self.children.clear()


class LinearLayout(ViewGroup):
    LayoutParams=LayoutParams
    HORIZONTAL=0
    VERTICAL=1
    def setOrientation(self,value): self.orientation=value
    def setGravity(self,value): self.gravity=value
    def setBaselineAligned(self,value): self.baseline_aligned=value


class FrameLayout(ViewGroup):
    LayoutParams=FrameParams


class ScrollView(FrameLayout):
    def addView(self,view,params=None):
        assert not self.children, "ScrollView must have exactly one direct child"
        super().addView(view,params)
    def setFillViewport(self,value): self.fill_viewport=value
    def scrollTo(self,x,y): self.scroll=(x,y)
    def getScrollY(self): return getattr(self,"scroll",(0,0))[1]


class HorizontalScrollView(ScrollView):
    def __init__(self,context):
        super().__init__(context)
        self.scroll=(0,0)
        self.scroll_calls=[]

    def setHorizontalScrollBarEnabled(self,value): self.scrollbar=value

    def scrollTo(self,x,y):
        self.scroll_calls.append((x,y))
        super().scrollTo(x,y)

    def layout_chips(self,viewport_width,widths):
        """Model a completed horizontal layout with measured chip widths."""
        strip,=self.children
        assert strip.orientation==LinearLayout.HORIZONTAL
        assert len(strip.children)==len(widths)
        self.width=viewport_width
        x=0
        for chip,width in zip(strip.children,widths):
            assert width>0 and chip.params.width==-2
            left,_,right,_=chip.params.margins
            chip.width=width
            chip.right=x+left+width
            x=chip.right+right
        strip.width=strip.right=x


class TextView(View):
    def __init__(self,context):
        super().__init__(context)
        self.text=""
    def setMinHeight(self,height): self.text_min_height=height
    def setText(self,value): self.text=str(value)
    def getText(self): return self.text
    def setTextSize(self,value): self.size=value
    def setTextColor(self,value): self.color=value
    def setGravity(self,value): self.gravity=value
    def setSingleLine(self,value): self.single_line=value
    def setMaxLines(self,value): self.max_lines=value
    def setTypeface(self,typeface,style): self.typeface,self.style=typeface,style
    def getTypeface(self): return getattr(self,"typeface",None)
    def getPaint(self): return SimpleNamespace(measureText=lambda value:len(value)*8)
    def setHintTextColor(self,value): self.hint_color=value
    def setHint(self,value): self.hint=value
    def setCompoundDrawables(self,left,top,right,bottom): self.drawables=(left,top,right,bottom)
    def setCompoundDrawablePadding(self,value): self.drawable_padding=value


class EditText(TextView):
    def __init__(self,context):
        super().__init__(context)
        self.ime_options=6
        self.text_privacy=[]
    def setInputType(self,value): self.input_type=value
    def getImeOptions(self): return self.ime_options
    def setImeOptions(self,value): self.ime_options=value
    def setText(self,value):
        self.text_privacy.append((getattr(self,"save_enabled",None),
            getattr(self,"save_from_parent",None),getattr(self,"autofill",None),
            getattr(self,"content_capture",None),self.ime_options))
        super().setText(value)


class ImageView(View):
    def setImageResource(self,value): self.resource=value
    def setColorFilter(self,value): self.color=value


class CompoundButton(TextView):
    class OnCheckedChangeListener:
        pass
    def __init__(self,context):
        super().__init__(context)
        self.checked=False
        self.checked_listener=None
    def setChecked(self,value):
        changed=self.checked!=value
        self.checked=value
        if changed and self.checked_listener is not None:
            self.checked_listener.onCheckedChanged(self,value)
    def setOnCheckedChangeListener(self,listener): self.checked_listener=listener


class Switch(CompoundButton):
    def setThumbTintList(self,value): self.thumb_tint=value
    def setTrackTintList(self,value): self.track_tint=value


class ProgressBar(View):
    pass


class DatePicker(FrameLayout):
    def updateDate(self,y,m,d): self.date=(y,m,d)
    def getYear(self): return self.date[0]
    def getMonth(self): return self.date[1]
    def getDayOfMonth(self): return self.date[2]


class GradientDrawable:
    def setColor(self,value):
        assert type(value) is int and -2**31<=value<2**31
        self.color=value
    def setCornerRadius(self,value): self.radius=value
    def mutate(self): return self
    def setTint(self,value): self.tint=value
    def setBounds(self,l,t,r,b): self.bounds=(l,t,r,b)


class Theme:
    key_windowBackgroundWhite=1
    key_windowBackgroundGray=2
    key_windowBackgroundWhiteBlueText=3
    key_windowBackgroundWhiteGrayText=4
    key_windowBackgroundWhiteBlackText=5
    @staticmethod
    def getColor(key): return (0xff123456+key)-2**32


class Insets:
    def getInsets(self,mask):
        assert mask==3
        return SimpleNamespace(left=2,top=24,right=3,bottom=18)


class WindowInsets:
    class Type:
        @staticmethod
        def systemBars(): return 1
        @staticmethod
        def displayCutout(): return 2


class Resources:
    def getDisplayMetrics(self): return SimpleNamespace(density=1.0)
    def getConfiguration(self): return SimpleNamespace(fontScale=1.0)
    def getIdentifier(self,name,kind,package):
        assert kind=="drawable"
        return 106 if name=="msg_search" else 0
    def getDrawable(self,resource,theme):
        assert resource==106
        return GradientDrawable()


class Context:
    def __init__(self):
        self.root=None
        self.toasts=[]
        self.fail_tab_height=False
    def getResources(self): return Resources()
    def getPackageName(self): return "com.exteragram.messenger"
    def getTheme(self): return object()


class Toast:
    LENGTH_SHORT=0
    LENGTH_LONG=1
    def __init__(self,context,text):
        self.context=context
        self.text=text
    @classmethod
    def makeText(cls,context,text,length):
        return cls(context,text)
    def show(self): self.context.toasts.append(self.text)


class ActionBar:
    def __init__(self,context):
        self.back=View(context)
        self.title=None
        self.subtitle=None
        self.add_to_container=False
    def setTitle(self,value): self.title=value
    def setSubtitle(self,value): self.subtitle=value
    def setBackButtonImage(self,value): self.back_resource=value
    def setBackButtonContentDescription(self,value): self.back.description=value
    def getBackButton(self): return self.back
    def setAddToContainer(self,value): self.add_to_container=value


class Fragment:
    def __init__(self,context):
        self.actionbar=ActionBar(context)
        self.fragmentView=None
        self.finished=False
    def getActionBar(self): return self.actionbar
    def getBottomInset(self): return 16
    def finishFragment(self): self.finished=True


class Base:
    def onInsets(self,l,t,r,b): pass
    def onResume(self): pass
    def onPause(self): pass
    def onFragmentDestroy(self): pass
    def onThemeColorsChanged(self): pass


class Dispatch:
    def __init__(self):
        self.delayed=[]
        self.now=0.0
    def __call__(self,callback,delay=0):
        self.delayed.append((self.now+delay/1000,callback))
    def advance(self,seconds):
        until=self.now+seconds
        while self.delayed:
            self.delayed.sort(key=lambda item:item[0])
            if self.delayed[0][0]>until:
                break
            self.now,fn=self.delayed.pop(0)
            fn()
        self.now=until


class Controller:
    """Explicit asynchronous boundary; real fragment code owns rendering."""
    def __init__(self):
        self.scope=("123",("123",),True,1)
        self.pending=[]
        self.requests=[]
        self.diagnostics=Diagnostics({},0)
        self.policy=Policy().to_dict()
        self.policy.update(accounts=["123"],consent=True,recording=False)
        self.capture_status="manual_unbound"
        self.capture_available=False
        self.inactive_accounts=[]
        self.lock_enabled=False
        self.locked=False
        self.suspensions=0
        self.row={"id":"synthetic-record","account":"123","dialog":"456",
                  "title":"Test source","sender":"Test sender","text":"Synthetic preview",
                  "favorite":True,"viewed":False,"category":"personal","kind":"message",
                  "published_ms":int(datetime(2026,1,1,2).timestamp()*1000)}
    def locale(self): return "en"
    def account_context(self): return self.scope
    def capture_presentation(self,context):
        if context!=self.scope or self.locked:
            return None
        selected=bool(set(self.policy["accounts"]).intersection(self.scope[1]))
        return (self.capture_status,self.capture_available,
                self.capture_available and self.policy["recording"],selected)
    def open_session(self): pass
    def close_session(self): pass
    def suspend(self):
        self.suspensions+=1
        self.locked=self.lock_enabled
    def cancel_queries(self): pass
    def cancel_ui_operations(self): pass
    def capture_diagnostic(self,code): self.diagnostics.count(code)
    def qa_measure(self,key,started): self.diagnostics.measure(key,1)
    def qa_ui_stage(self,stage,status="started",exc=None):
        self.diagnostics.ui_stage(stage,status,exc)
    def qa_ui_failure(self,stage,exc=None):
        self.diagnostics.ui_failure(stage,exc)
    def qa_ui_insets(self,status,top=None,bottom=None):
        self.diagnostics.ui_insets(status,top,bottom)
    def qa_report(self): return self.diagnostics.report()
    def request(self,op,params,callback):
        if op=="lock":
            self.suspend()
            op="state"
        assert params["expected_context"]==self.scope
        if "expected_account" in params:
            assert params["expected_account"]==self.scope[0]
        self.pending.append((op,params,callback))
        self.requests.append((op,params))
    def reply(self,expected,*,error=None):
        op,params,callback=self.pending.pop(0)
        assert op==expected,(op,expected)
        if error is not None:
            callback({"ok":False,"error":error})
            return
        if op=="state":
            data=dict(active=self.scope[0],eligible=list(self.scope[1]),account_revision=self.scope[3],account_state_known=self.scope[2],
                      account_available=True,locked=self.locked,policy=self.policy.copy(),
                      options={"hide_text":True,"lock_enabled":self.lock_enabled},
                      capture_status=self.capture_status,capture_available=self.capture_available,count=1,
                      size_bytes=4096,last_saved_ms=None,diagnostics={},inactive_accounts=list(self.inactive_accounts))
        elif op=="query":
            rows=[] if params.get("search") not in ("","Test") else [self.row.copy()]
            data={"rows":rows,"total":len(rows)}
        elif op=="detail":
            assert params["id"]==self.row["id"]
            data=dict(self.row,revision=1,viewed=True)
        elif op=="stats":
            data=dict(total=1,viewed=0,favorites=1,days={"2026-01-01":1},hours={"2":1},
                      categories={"personal":1},kinds={"message":1},accounts={"123":1},
                      sources=[dict(account="123",dialog="456",title="Test source",count=1)])
        else:
            raise AssertionError(op)
        callback({"ok":True,"data":data})


def module(name,**attrs):
    result=ModuleType(name)
    result.__dict__.update(attrs)
    return result


def load_screen(dispatch):
    identity=lambda *a,**k:lambda obj:obj
    mods={
        "android.content":module("android.content",Intent=object),
        "android.content.res":module("android.content.res",ColorStateList=SimpleNamespace(valueOf=lambda x:x)),
        "android.app":module("android.app",Activity=object),
        "android.graphics":module("android.graphics",Typeface=SimpleNamespace(BOLD=1)),
        "android.graphics.drawable":module("android.graphics.drawable",GradientDrawable=GradientDrawable),
        "android.view":module("android.view",Gravity=SimpleNamespace(CENTER=17,CENTER_VERTICAL=16,CENTER_HORIZONTAL=1,END=8388613,BOTTOM=80),WindowInsets=WindowInsets),
        "android.widget":module("android.widget",LinearLayout=LinearLayout,FrameLayout=FrameLayout,TextView=TextView,EditText=EditText,ScrollView=ScrollView,HorizontalScrollView=HorizontalScrollView,Toast=Toast,ImageView=ImageView,ProgressBar=ProgressBar,Switch=Switch,CompoundButton=CompoundButton,DatePicker=DatePicker),
        "android.text":module("android.text",InputType=SimpleNamespace(TYPE_CLASS_TEXT=1,TYPE_TEXT_VARIATION_PASSWORD=128)),
        "android_utils":module("android_utils",OnClickListener=lambda cb:cb,OnLongClickListener=lambda cb:cb,run_on_ui_thread=dispatch),
        "extera_utils.classes":module("extera_utils.classes",Base=Base,java_subclass=identity,joverride=identity,joverload=identity),
        "org.telegram.ui.ActionBar":module("org.telegram.ui.ActionBar",BaseFragment=Fragment,Theme=Theme),
        "org.telegram.messenger":module("org.telegram.messenger",R=SimpleNamespace(drawable=SimpleNamespace(ic_ab_back=100,msg_recent=101,msg_fave=102,msg_stats=103,msg_settings=104))),
        "java":module("java",dynamic_proxy=lambda interface:interface),
    }
    spec=importlib.util.spec_from_file_location("plugin.src.rewind_ui_strict_host",
        Path(__file__).resolve().parents[1]/"plugin/src/rewind_ui.py")
    loaded=importlib.util.module_from_spec(spec)
    return mods,spec,loaded


def walk(view):
    yield view
    if isinstance(view,ViewGroup):
        for child in view.children:
            yield from walk(child)


def texts(view):
    return [v.text for v in walk(view) if isinstance(v,TextView)]


class StrictFlowTests(unittest.TestCase):
    def setUp(self):
        self.dispatch=Dispatch()
        self.controller=Controller()
        self.context=Context()
        mods,spec,loaded=load_screen(self.dispatch)
        scope=patch.dict(sys.modules,mods)
        scope.start()
        self.addCleanup(scope.stop)
        spec.loader.exec_module(loaded)
        loaded.QA_BUILD=loaded.MANUAL_QA=True
        loaded.PLUGIN_NAME="Rewind QA"
        loaded.time=SimpleNamespace(monotonic=lambda:self.dispatch.now)
        self.screen=loaded.RewindScreen(self.controller)
        self.screen.java=Fragment(self.context)

    def create(self,tab):
        self.screen.tab=tab
        root=self.screen.createView(self.context)
        self.context.root=root
        self.assertIs(root,self.screen.java.fragmentView)
        self.assertEqual(self.controller.pending[0][0],"state")
        self.controller.reply("state")
        return root

    def assert_tabs(self,index):
        root=self.screen.root
        self.assertEqual(self.screen.java.actionbar.title,"Rewind QA")
        self.assertTrue(self.screen.java.actionbar.add_to_container)
        self.assertEqual(root.padding,(2,0,3,18))
        self.assertEqual(len(root.children),2, self.context.toasts)
        nav=root.children[1]
        self.assertIsInstance(nav,HorizontalScrollView)
        bar=nav.children[0]
        self.assertEqual(len(bar.children),4,self.context.toasts)
        self.assertEqual([x.description for x in bar.children],
                         ["History","Favorites","Statistics","Settings"])
        self.assertEqual([x.selected for x in bar.children],[i==index for i in range(4)])
        self.assertEqual([x.minimum_height for x in bar.children],[64]*4)
        self.assertFalse(self.context.toasts)
        report=json.loads(self.controller.qa_report())
        self.assertEqual(report["counters"]["ui_error"],0)
        self.assertEqual(report["ui"]["stages"]["tabs"],"ok")
        self.assertEqual(report["ui"]["insets"],{"status":"applied","top":0,"bottom":18})
        return bar.children

    def test_history_full_flow(self):
        self.create(0)
        self.assert_tabs(0)
        self.assertEqual(self.controller.pending[0][0],"query")
        self.assertNotIn("Test source",texts(self.screen.body))
        self.controller.reply("query")
        body=texts(self.screen.body)
        self.assertIn("Records: 1",body)
        self.assertTrue(any("Test source" in t for t in body))
        self.assertIn("Text hidden",body)
        self.assertNotIn("Synthetic preview",body)
        self.dispatch.advance(.11)
        self.assertFalse(self.context.toasts)
        # Real tab click, not a direct call to a stubbed navigation method.
        self.assert_tabs(0)[1].performClick()
        self.controller.reply("state")
        self.assert_tabs(1)
        self.assertTrue(self.controller.pending[0][1]["favorite"])
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(self.screen.body))

    def test_favorites_full_flow(self):
        self.create(1)
        self.assert_tabs(1)
        self.assertTrue(self.controller.pending[0][1]["favorite"])
        self.controller.reply("query")
        self.assertTrue(any(t.startswith("★") for t in texts(self.screen.body)))
        self.assertFalse(self.context.toasts)

    def test_statistics_full_flow(self):
        self.create(2)
        self.assert_tabs(2)
        self.assertEqual(self.controller.pending[0][0],"stats")
        self.controller.reply("stats")
        body=texts(self.screen.body)
        for label in ("Total","Unviewed","By day","By hour","Categories","Personal · 1 · 100.0%","Test source"):
            self.assertIn(label,body)
        bars=[v for v in walk(self.screen.body) if v.description in ("02: 1","03: 0")]
        self.assertEqual(len(bars),2)
        self.assertEqual([v.children[1].children[0].params.height for v in bars],[96,0])
        self.assertFalse(self.context.toasts)

    def test_settings_full_flow(self):
        self.create(3)
        self.assert_tabs(3)
        body=texts(self.screen.body)
        self.assertIn("Recording and retention",body)
        self.assertIn("30 days  ›",body)
        self.assertIn("20000  ›",body)
        self.assertIn("Mandatory encryption · AES-GCM / Android Keystore",body)
        switches={v.description:v for v in walk(self.screen.body) if isinstance(v,Switch)}
        self.assertTrue(switches["Consent to storage"].checked)
        self.assertFalse(switches["Recording"].checked)
        self.assertFalse(switches["Recording"].enabled)
        self.assertFalse(self.controller.pending)
        self.assertFalse(self.context.toasts)

    def test_pending_binding_updates_notice_without_disrupting_query_or_dialog(self):
        self.controller.capture_status="blocked_capture_worker"
        self.controller.capture_available=True
        self.controller.policy["recording"]=True
        root=self.create(0)
        notice=next(v for v in walk(root) if isinstance(v,TextView) and "Waiting for the previous verifier" in v.text)
        serial=self.screen.serial
        body=self.screen.body
        requests=list(self.controller.requests)
        pending=list(self.controller.pending)
        builder=Mock()
        action=Mock()
        with patch.dict(sys.modules,{"ui.alert":module("ui.alert",AlertDialogBuilder=lambda _:builder)}):
            self.screen.confirm("Keep this confirmation",action)
        confirmation=self.screen._confirmation
        self.controller.capture_status="experimental_capture_ready"
        self.dispatch.advance(.6)
        self.assertIn("Start pending",notice.text)
        self.controller.capture_status="experimental_capture_binding"
        self.dispatch.advance(2)
        self.assertIn("Test pair",notice.text)
        self.assertNotIn("pending",notice.text)
        self.assertIs(self.screen._confirmation,confirmation)
        builder.dismiss.assert_not_called()
        self.assertEqual(self.screen.serial,serial)
        self.assertIs(self.screen.body,body)
        self.assertEqual(self.controller.requests,requests)
        self.assertEqual(self.controller.pending,pending)
        builder.set_positive_button.call_args.args[1]()
        action.assert_called_once_with()
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(root))

    def test_cancelled_pending_becomes_ready_without_state_request(self):
        self.controller.capture_status="blocked_capture_worker"
        self.controller.capture_available=True
        root=self.create(3)
        notice=next(v for v in walk(root) if isinstance(v,TextView) and "Waiting for the previous verifier" in v.text)
        switch=next(v for v in walk(root) if isinstance(v,Switch) and v.description=="Recording")
        self.assertFalse(switch.checked)
        serial=self.screen.serial
        requests=list(self.controller.requests)
        self.controller.capture_status="experimental_capture_ready"
        self.dispatch.advance(2)
        self.assertIn("Capture disabled",notice.text)
        self.assertNotIn("Waiting",notice.text)
        self.assertTrue(switch.isAttachedToWindow())
        self.assertFalse(switch.checked)
        self.assertEqual(self.screen.serial,serial)
        self.assertEqual(self.controller.requests,requests)
        self.assertFalse(self.controller.pending)

    def test_capture_failure_replaces_only_recording_control(self):
        self.controller.capture_status="blocked_capture_worker"
        self.controller.capture_available=True
        self.controller.policy["recording"]=True
        root=self.create(3)
        switches={v.description:v for v in walk(root) if isinstance(v,Switch)}
        old=switches["Recording"]
        consent=switches["Consent to storage"]
        serial=self.screen.serial
        requests=list(self.controller.requests)
        self.controller.capture_status="blocked_capture_binding"
        self.controller.capture_available=False
        self.dispatch.advance(1.6)
        self.assertEqual(self.screen.serial,serial)
        self.assertEqual(self.controller.requests,requests)
        self.assertTrue(consent.isAttachedToWindow())
        self.assertFalse(old.isAttachedToWindow())
        new=next(v for v in walk(root) if isinstance(v,Switch) and v.description=="Recording")
        self.assertFalse(new.checked)
        self.assertFalse(new.enabled)
        self.assertTrue(any("Capture unavailable" in s for s in texts(root)))
        # A detached switch cannot submit a stale recording change.
        old.setChecked(False)
        new.performClick()
        self.assertFalse(self.controller.pending)

    def test_pending_transition_preserves_settings_choices_filter_and_fallback_confirmation(self):
        self.controller.capture_status="blocked_capture_worker"
        self.controller.capture_available=True
        self.controller.policy["recording"]=True
        root=self.create(3)
        self.screen.settings_choices("Choose retention",[(7,"7 days"),(30,"30 days")],30,"retention_days")
        serial=self.screen.serial
        body=self.screen.body
        self.controller.capture_status="experimental_capture_binding"
        self.dispatch.advance(1.6)
        self.assertEqual(self.screen.subpage,"settings_choices")
        self.assertIs(self.screen.body,body)
        self.assertEqual(self.screen.serial,serial)
        self.assertFalse(self.controller.pending)
        self.assertIn("7 days",texts(root))
        self.screen.select_tab(0)
        self.controller.capture_status="blocked_capture_worker"
        self.controller.reply("state")
        self.controller.reply("query")
        self.screen.filter_page()
        body=self.screen.body
        serial=self.screen.serial
        self.controller.capture_status="experimental_capture_binding"
        self.dispatch.advance(1.6)
        self.assertEqual(self.screen.subpage,"filters")
        self.assertIs(self.screen.body,body)
        self.assertEqual(self.screen.serial,serial)
        action=Mock()
        self.controller.capture_status="blocked_capture_worker"
        with patch.dict(sys.modules,{"ui.alert":None}):
            self.screen.confirm("Confirm local action",action)
        token=self.screen._confirmation
        serial=self.screen.serial
        self.controller.capture_status="experimental_capture_ready"
        self.dispatch.advance(1.6)
        self.assertEqual(self.screen.subpage,"confirm")
        self.assertIs(self.screen._confirmation,token)
        self.assertEqual(self.screen.serial,serial)
        self.assertFalse(self.controller.pending)
        self.screen._finish_confirmation(token[1],True)
        action.assert_called_once_with()

    def test_delayed_state_reply_is_not_requeued_by_status_observer(self):
        self.controller.capture_status="blocked_capture_worker"
        self.controller.capture_available=True
        self.controller.policy["recording"]=True
        root=self.create(3)
        self.screen.refresh()
        request=self.controller.pending[0]
        serial=self.screen.serial
        requests=list(self.controller.requests)
        self.controller.capture_status="experimental_capture_binding"
        self.dispatch.advance(3)
        self.assertEqual(self.screen.serial,serial)
        self.assertEqual(self.controller.requests,requests)
        self.assertEqual(self.controller.pending,[request])
        self.controller.reply("state")
        self.assertTrue(any("Test pair" in s for s in texts(root)))
        self.assertFalse(self.controller.pending)

    def test_native_tab_failure_records_safe_stage_and_retry_rebuilds(self):
        self.context.fail_tab_height=True
        root=self.create(0)
        report_text=self.controller.qa_report()
        report=json.loads(report_text)
        self.assertEqual(report["counters"]["ui_error"],1)
        self.assertEqual(report["ui"]["stages"]["tabs"],"failed")
        self.assertEqual(report["ui"]["stages"]["recovery"],"ok")
        self.assertTrue(any(f["stage"]=="tabs" and f["exception"]=="TypeError"
                            for f in report["ui"]["failures"]))
        self.assertNotIn("PRIVATE_WIDGET_PAYLOAD",report_text)
        self.assertFalse(self.controller.pending)
        self.assertTrue(self.context.toasts)
        retry=next(v for v in walk(root) if isinstance(v,TextView) and "Retry" in v.text and v.click)
        retry.performClick()
        self.controller.reply("state")
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(self.screen.body))
        nav=root.children[1]
        self.assertEqual(len(nav.children[0].children),4)
        self.assertTrue(nav.children[0].children[0].selected)
        report=json.loads(self.controller.qa_report())
        self.assertEqual(report["counters"]["ui_error"],1)
        self.assertEqual(report["ui"]["stages"]["tabs"],"ok")

    def test_theme_and_resume_keep_recovery_until_explicit_retry(self):
        self.context.fail_tab_height=True
        root=self.create(0)
        self.screen.onThemeColorsChanged()
        self.assertFalse(self.controller.pending)
        self.assertTrue(any("UI error" in t for t in texts(root)))
        self.screen.onPause()
        self.screen.onResume()
        self.assertFalse(self.controller.pending)
        retry=next(v for v in walk(root) if isinstance(v,TextView) and "Retry" in v.text and v.click)
        retry.performClick()
        self.controller.reply("state")
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(self.screen.body))
        generation=self.screen.watch_generation
        self.controller.scope=("999",("999",),True,2)
        self.dispatch.advance(.5)
        self.assertNotIn("Test source",texts(root))
        self.assertEqual(self.screen.watch_generation,generation)
        self.assertEqual(self.controller.pending[-1][0],"state")

    def test_independent_inset_callback_failure_recovers(self):
        root=self.create(0)
        self.controller.reply("query")
        with patch.object(root,"setPadding",side_effect=TypeError("PRIVATE_INSET_PAYLOAD")):
            self.screen.onInsets(0,20,0,18)
        report_text=self.controller.qa_report()
        report=json.loads(report_text)
        self.assertEqual(report["counters"]["ui_error"],1)
        self.assertEqual(report["ui"]["stages"]["insets"],"failed")
        self.assertEqual(report["ui"]["insets"]["status"],"failed")
        self.assertEqual(report["ui"]["stages"]["recovery"],"ok")
        self.assertNotIn("PRIVATE_INSET_PAYLOAD",report_text)
        self.assertNotIn("Test source",texts(root))
        self.assertTrue(any("UI error" in t for t in texts(root)))

    def test_actionbar_back_failure_recovers(self):
        root=self.create(0)
        self.controller.reply("query")
        with patch.object(self.screen.java,"finishFragment",side_effect=TypeError("PRIVATE_BACK_PAYLOAD")):
            self.screen.java.actionbar.back.performClick()
        report_text=self.controller.qa_report()
        report=json.loads(report_text)
        self.assertEqual(report["counters"]["ui_error"],1)
        self.assertEqual(report["ui"]["stages"]["action"],"failed")
        self.assertNotIn("PRIVATE_BACK_PAYLOAD",report_text)
        self.assertTrue(any("UI error" in t for t in texts(root)))

    def test_inset_sources_unavailable_are_not_reported_as_observed(self):
        root=self.create(0)
        self.controller.reply("query")
        with patch.object(root,"getRootWindowInsets",return_value=None),patch.object(
                self.screen.java,"getBottomInset",side_effect=AttributeError("PRIVATE_INSET_PROBE")):
            self.screen._layout_apply_insets(root)
        report_text=self.controller.qa_report()
        report=json.loads(report_text)
        self.assertEqual(report["ui"]["insets"],{"status":"unavailable","top":0,"bottom":0})
        self.assertEqual(report["counters"]["ui_error"],0)
        self.assertNotIn("PRIVATE_INSET_PROBE",report_text)

    def test_first_consent_is_separate_and_decline_returns_to_history(self):
        self.controller.policy["consent"]=False
        root=self.create(0)
        self.assertIn("Allow storage",texts(root))
        self.assertFalse(self.controller.pending)
        self.assertFalse(any(isinstance(v,EditText) for v in walk(root)))
        decline=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Not now")
        decline.performClick()
        self.controller.reply("state")
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(root))
        self.assertNotIn("Allow storage",texts(root))
        self.assertEqual(self.screen.java.actionbar.subtitle,"History")

    def test_history_and_statistics_chips_scroll_with_short_subtitles(self):
        root=self.create(1)
        self.controller.reply("query")
        self.assertEqual(self.screen.java.actionbar.subtitle,"Favorites")
        strip=next(v for v in walk(self.screen.body) if isinstance(v,HorizontalScrollView))
        self.assertEqual(texts(strip),["All","Personal","Groups","Channels","Service","Filters"])
        self.assertEqual(strip.children[0].params.width,-2)
        self.assertTrue(all(v.params.width==-2 for v in strip.children[0].children))
        strip.layout_chips(320,[56,88,80,96,80,84])
        selected,=[v for v in strip.children[0].children if v.selected]
        self.assertEqual(selected.text,"All")
        self.assertEqual(selected.getRight(),59)
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll,(0,0))
        self.assertTrue(all(call==(0,0) for call in strip.scroll_calls))
        self.screen.select_tab(2)
        self.controller.reply("state")
        self.controller.reply("stats")
        self.assertEqual(self.screen.java.actionbar.subtitle,"Statistics")
        strip=next(v for v in walk(self.screen.stats_controls) if isinstance(v,HorizontalScrollView))
        self.assertIn("All time",texts(strip))
        self.assertIn("Calendar",texts(strip))
        strip.layout_chips(320,[74,90,90,96,100,110])
        selected,=[v for v in strip.children[0].children if v.selected]
        self.assertEqual(selected.text,"All time")
        self.assertEqual(selected.getRight(),477)
        self.assertEqual(strip.scroll_calls,[])
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[(160,0)])
        self.assertEqual(strip.scroll,(160,0))

    def custom_period_strip(self):
        # A custom historical range selects Calendar, the very last chip.
        self.screen.stats_period=(1704067200000,1704153600000)
        self.create(2)
        self.controller.reply("stats")
        strip=next(v for v in walk(self.screen.stats_controls) if isinstance(v,HorizontalScrollView))
        strip.layout_chips(320,[74,90,90,96,100,110])
        selected,=[v for v in strip.children[0].children if v.selected]
        self.assertIs(selected,strip.children[0].children[-1])
        self.assertEqual(selected.text,"Calendar")
        self.assertEqual(selected.getRight(),593)
        self.assertGreater(selected.getRight(),strip.getWidth())
        self.assertTrue(strip.isAttachedToWindow())
        self.assertTrue(selected.isAttachedToWindow())
        self.assertEqual(strip.scroll_calls,[])
        return strip,selected

    def test_selected_last_period_reveals_exact_positive_offset(self):
        strip,_=self.custom_period_strip()
        self.dispatch.advance(.09)
        self.assertEqual(strip.scroll_calls,[])
        self.dispatch.advance(.02)
        self.assertEqual(strip.scroll_calls,[(276,0)])
        self.assertEqual(strip.scroll,(276,0))

    def test_selected_category_reveals_exact_positive_offset(self):
        self.screen.filters["category"]="service"
        self.create(0)
        self.controller.reply("query")
        strip=next(v for v in walk(self.screen.body) if isinstance(v,HorizontalScrollView))
        strip.layout_chips(320,[56,88,80,96,80,84])
        selected,=[v for v in strip.children[0].children if v.selected]
        self.assertEqual(selected.text,"Service")
        self.assertEqual(selected.getRight(),427)
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[(110,0)])

    def test_stale_chip_reveal_after_tab_change_does_not_scroll(self):
        strip,_=self.custom_period_strip()
        serial=self.screen.serial
        self.screen.select_tab(3)
        self.controller.reply("state")
        self.assertNotEqual(self.screen.serial,serial)
        self.assertFalse(strip.isAttachedToWindow())
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[])

    def test_stale_chip_reveal_checks_generation_even_while_attached(self):
        strip,selected=self.custom_period_strip()
        # Isolate the serial guard from the attachment guard: a generation
        # can become stale before Android finishes replacing its view tree.
        self.screen.serial+=1
        self.assertTrue(strip.isAttachedToWindow())
        self.assertTrue(selected.isAttachedToWindow())
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[])

    def test_detached_chip_reveal_after_period_replacement_does_not_scroll(self):
        strip,_=self.custom_period_strip()
        serial=self.screen.serial
        self.screen.stats_range(None,None)
        self.controller.reply("stats")
        self.assertEqual(self.screen.serial,serial)
        self.assertFalse(strip.isAttachedToWindow())
        replacement=next(v for v in walk(self.screen.stats_controls) if isinstance(v,HorizontalScrollView))
        replacement.layout_chips(320,[74,90,90,96,100,110])
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[])
        self.assertEqual(replacement.scroll_calls,[(160,0)])

    def test_detached_selected_chip_does_not_scroll_attached_strip(self):
        strip,selected=self.custom_period_strip()
        row=strip.children[0]
        row.removeAllViews()
        self.assertTrue(strip.isAttachedToWindow())
        self.assertFalse(selected.isAttachedToWindow())
        self.dispatch.advance(.11)
        self.assertEqual(strip.scroll_calls,[])

    def test_theme_refresh_after_filters_returns_to_queryable_history(self):
        root=self.create(0)
        self.controller.reply("query")
        filters=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Filters")
        filters.performClick()
        self.assertEqual(self.screen.subpage,"filters")
        self.assertEqual(self.screen.java.actionbar.title,"Filters")
        self.screen.onThemeColorsChanged()
        self.controller.reply("state")
        self.assertIsNone(self.screen.subpage)
        self.controller.reply("query")
        self.assertIn("Records: 1",texts(root))
        self.assertTrue(any("Test source" in t for t in texts(root)))

    def test_favorites_filter_is_fixed_without_destroying_history_choice(self):
        self.screen.filters={"favorite":False}
        root=self.create(1)
        self.assertIs(self.controller.pending[0][1]["favorite"],True)
        self.controller.pending.pop(0)[2]({"ok":True,"data":{"rows":[],"total":0}})
        self.assertIn("No favorites yet",texts(root))
        filters=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Filters")
        filters.performClick()
        self.assertNotIn("Favorites",texts(root))
        self.assertIn("Viewed",texts(root))
        self.assertIs(self.screen.filters["favorite"],False)
        self.screen.go_back()
        self.controller.reply("state")
        self.controller.reply("query")
        self.assert_tabs(1)[0].performClick()
        self.controller.reply("state")
        self.assertIs(self.controller.pending[0][1]["favorite"],False)

    def test_filter_date_editor_preserves_existing_inclusive_range(self):
        start=datetime(2026,1,3)
        end=datetime(2026,1,6)
        self.screen.filters={"start_ms":int(start.timestamp()*1000),"end_ms":int(end.timestamp()*1000)}
        root=self.create(0)
        self.controller.reply("query")
        filters=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Filters")
        filters.performClick()
        first,last=[v for v in walk(root) if isinstance(v,DatePicker)]
        self.assertEqual(first.date,(2026,0,3))
        self.assertEqual(last.date,(2026,0,5))
        next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Apply dates").performClick()
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["start_ms"],int(start.timestamp()*1000))
        self.assertEqual(self.controller.pending[0][1]["end_ms"],int(end.timestamp()*1000))

    def test_switch_status_is_explicit_and_disabled_state_is_inert(self):
        root=self.create(3)
        switches={v.description:v for v in walk(root) if isinstance(v,Switch)}
        on,off=switches["Consent to storage"],switches["Recording"]
        self.assertIn("Consent to storage\nOn",texts(on.parent))
        self.assertIn("Recording\nOff · Unavailable",texts(off.parent))
        self.assertNotEqual(on.track_tint,off.track_tint)
        self.assertTrue(on.checked)
        self.assertFalse(off.checked)
        self.assertFalse(off.enabled)
        off.performClick()
        off.parent.performClick()
        self.assertFalse(self.controller.pending)
        calls=[]
        self.screen.switch("Disabled on",True,calls.append,enabled=False)
        disabled=next(v for v in walk(root) if isinstance(v,Switch) and v.description=="Disabled on")
        self.assertIn("Disabled on\nOn · Unavailable",texts(disabled.parent))
        self.assertTrue(disabled.checked)
        self.assertFalse(disabled.enabled)
        disabled.parent.performClick()
        self.assertFalse(calls)
        # Fallback is not color-dependent either.
        with patch.object(sys.modules["android.widget"],"Switch",side_effect=RuntimeError("unsupported")):
            self.screen.switch("Fallback",False,calls.append,enabled=False)
        fallback=next(v for v in walk(root) if isinstance(v,TextView) and "Fallback" in v.text)
        self.assertIn("Off · Unavailable",fallback.text)
        self.assertFalse(fallback.enabled)
        fallback.performClick()
        self.assertFalse(calls)
        self.controller.locale=lambda:"ru"
        self.screen.switch("Запись",False,calls.append,enabled=False)
        self.assertIn("Запись\nВыкл. · Недоступно",texts(root))

    def test_account_labels_and_inactive_actions_preserve_exact_ids(self):
        active,other,old1,old2="123","123456789012","987654321012","987654321112"
        self.controller.scope=(active,(active,other),True,1)
        self.controller.policy["accounts"]=[active,other]
        self.controller.inactive_accounts=[old1,old2]
        self.controller.policy["exclusions"]=[[other,"456"],[old2,"789"]]
        root=self.create(3)
        ids=(active,other,old1,old2)
        labels=[self.screen.account_label(a) for a in ids]
        self.assertEqual(len(set(labels)),4)
        self.assertTrue(labels[0].endswith("(current)"))
        def no_raw_ids():
            visible="\n".join(texts(root)+[v.description or "" for v in walk(root)])
            for a in ids:
                self.assertNotIn(a,visible)
        no_raw_ids()
        # Explicit account selection and cleanup scopes use original IDs.
        self.screen.clear_page()
        no_raw_ids()
        choice=next(v for v in walk(root) if isinstance(v,TextView) and v.text==labels[1])
        choice.performClick()
        next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Service").performClick()
        op,params,_=self.controller.pending.pop(0)
        self.assertEqual((op,params["account"],params["all_accounts"],params["category"]),("query",other,True,"service"))
        self.screen.go_back()
        self.controller.reply("state")
        self.screen.exclusions()
        no_raw_ids()
        excluded=next(v for v in walk(root) if isinstance(v,TextView) and labels[3] in v.text and "789" in v.text)
        excluded.performClick()
        op,params,_=self.controller.pending.pop(0)
        self.assertEqual((op,params["patch"]["exclusions"]),("settings",[[other,"456"]]))
        self.screen.go_back()
        self.controller.reply("state")
        self.assertEqual([self.screen.account_label(a) for a in ids],labels)
        target=next(v for v in walk(root) if isinstance(v,TextView) and "Clear logged-out" in v.text and labels[3] in v.text)
        target.parent.performClick()
        no_raw_ids()
        self.assertTrue(any(labels[3] in t for t in texts(root)))
        next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Confirm").performClick()
        op,params,_=self.controller.pending.pop(0)
        self.assertEqual((op,params["inactive"],params["confirmed"]),("clear_inactive",old2,True))
        self.assertEqual(params["expected_context"],self.controller.scope)

    def test_account_label_consistent_in_statistics_filter_and_detail(self):
        account="123456789012"
        self.controller.scope=(account,(account,),True,1)
        self.controller.policy["accounts"]=[account]
        self.controller.row["account"]=account
        self.screen.filters={"all_accounts":True}
        root=self.create(2)
        _,_,reply=self.controller.pending.pop(0)
        reply({"ok":True,"data":{"total":1,"viewed":0,"favorites":1,
              "days":{"2026-01-01":1},"hours":{"2":1},"categories":{"personal":1},
              "kinds":{"message":1},"accounts":{account:1},
              "sources":[{"account":account,"dialog":"456","title":"Test source","count":1}]}})
        label=self.screen.account_label(account)
        self.assertIn(label+" · 1 · 100.0%",texts(root))
        source=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Test source · "+label)
        self.assertNotIn(account,"\n".join(texts(root)))
        source.parent.performClick()
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["account"],account)
        self.controller.reply("query")
        next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Filters").performClick()
        self.assertIn(label,texts(root))
        self.assertNotIn(account,"\n".join(texts(root)))
        self.screen.go_back()
        self.controller.reply("state")
        self.controller.reply("query")
        next(v for v in walk(root) if v.long_click is not None).performClick()
        self.controller.reply("state")
        self.assertEqual(self.controller.pending[0][1]["account"],account)
        self.controller.reply("detail")
        self.assertIn(label,texts(root))
        self.assertNotIn(account,"\n".join(texts(root)))

    def test_inactive_confirmation_cannot_delete_reactivated_account(self):
        old="987654321012"
        self.controller.inactive_accounts=[old]
        root=self.create(3)
        target=next(v for v in walk(root) if isinstance(v,TextView) and "Clear logged-out" in v.text)
        target.parent.performClick()
        confirm=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Confirm")
        # A reactivated account invalidates the displayed context.
        self.controller.scope=("123",("123",old),True,2)
        confirm.performClick()
        self.assertFalse(any(op=="clear_inactive" for op,_ in self.controller.requests))

    def test_explicit_lock_clears_private_ui_before_state_reply_even_if_queue_full(self):
        self.controller.lock_enabled=True
        root=self.create(3)
        private=next(t for t in texts(root) if self.screen.account_label("123") in t)
        stale_state=self.screen.state.copy()
        self.screen.request("state",{},self.screen.render)
        lock=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Lock")
        # setting_row handles clicks on the enclosing row.
        lock.parent.performClick()
        self.assertTrue(self.controller.locked)
        self.assertGreater(self.controller.suspensions,0)
        self.assertNotIn(private,texts(root))
        self.assertEqual(self.screen.state,{})
        self.assertIsNone(self.screen.detail_id)
        self.assertEqual(self.screen.filters,{})
        # Simulate delivery of an old unlocked result despite service cancellation.
        self.controller.pending.pop(0)[2]({"ok":True,"data":stale_state})
        self.assertNotIn(private,texts(root))
        self.controller.reply("state",error="queue_full")
        self.assertNotIn(private,texts(root))
        self.assertIn("Retry",texts(root))
        retry=next(v for v in walk(root) if isinstance(v,TextView) and v.text=="Retry")
        retry.performClick()
        self.controller.reply("state")
        self.assertIn("Unlock",texts(root))
        self.assertNotIn(private,texts(root))

    def test_local_subtree_and_editable_privacy_precede_data(self):
        self.screen.filters["search"]="Test"
        root=self.create(0)
        self.assertFalse(root.save_enabled)
        self.assertFalse(root.save_from_parent)
        self.assertEqual((root.autofill,root.content_capture),(8,8))
        search=next(v for v in walk(root) if isinstance(v,EditText))
        self.assertEqual(search.text,"Test")
        self.assertEqual(search.text_privacy,[(False,False,8,8,0x01000006)])
        password=self.screen.field(self.screen.body,"Password","synthetic secret",password=True)
        self.assertEqual(password.text_privacy,[(False,False,8,8,0x01000006)])

    def test_input_privacy_failure_never_materializes_user_data(self):
        self.screen.filters["search"]="Test"
        with patch.object(EditText,"setImportantForContentCapture",side_effect=AttributeError("unsupported")), patch.object(EditText,"setText",autospec=True) as set_text:
            root=self.create(0)
            set_text.assert_not_called()
        self.assertFalse(self.controller.pending)
        self.assertNotIn("Test",texts(root))
        self.assertTrue(any("UI error" in t for t in texts(root)))

    def test_root_privacy_failure_cannot_retry_into_private_ui(self):
        with patch.object(LinearLayout,"setImportantForContentCapture",side_effect=AttributeError("unsupported")):
            root=self.screen.createView(self.context)
            self.context.root=root
            self.assertFalse(self.controller.pending)
            retry=next(v for v in walk(root) if isinstance(v,TextView) and "Retry" in v.text and v.click)
            retry.performClick()
            self.assertFalse(self.controller.pending)
            self.assertTrue(any("UI error" in t for t in texts(root)))

    def test_screenshot_limit_disclosed_in_both_languages(self):
        root=self.create(3)
        self.assertTrue(any("screenshots" in t and "recent" in t for t in texts(root)))
        self.controller.locale=lambda:"ru"
        self.screen.refresh()
        self.controller.reply("state")
        self.assertTrue(any("скриншот" in t and "недавних" in t for t in texts(root)))


if __name__=="__main__":
    unittest.main()
