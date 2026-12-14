"""Strict host reproduction of the r4 LinearLayout API mismatch.

The Android SDK declares View.setMinimumHeight(int) and
TextView.setMinHeight(int), not LinearLayout.setMinHeight(int).
The official exteraGram APK uses those same framework signatures.
These doubles enforce the receiver API, not actual Android rendering.
"""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from test_ui import load_screen


class LayoutParams:
    def __init__(self,width,height,weight=0.0):
        self.width,self.height,self.weight=width,height,weight

    def setMargins(self,left,top,right,bottom):
        self.margins=(left,top,right,bottom)


class View:
    def __init__(self,context):
        self.context=context
        self.minimum_height=0
        self.background=None
        self.selected=False
        self.listener=None
        self.padding=(0,0,0,0)

    def setMinimumHeight(self,height):
        self.minimum_height=height

    def setBackground(self,drawable):
        self.background=drawable

    def setBackgroundColor(self,color):
        self.color=color

    def setSelected(self,selected):
        self.selected=selected

    def setContentDescription(self,description):
        self.description=description

    def setFocusable(self,focusable):
        self.focusable=focusable

    def setSaveEnabled(self,enabled):
        self.save_enabled=enabled

    def setPadding(self,left,top,right,bottom):
        self.padding=(left,top,right,bottom)

    def setImportantForAccessibility(self,mode):
        self.accessibility=mode

    def setOnClickListener(self,listener):
        self.listener=listener

    def getRootWindowInsets(self):
        return None

    def isAttachedToWindow(self):
        return True


class ViewGroup(View):
    def __init__(self,context):
        super().__init__(context)
        self.children=[]

    def addView(self,view,params):
        self.children.append((view,params))

    def removeAllViews(self):
        self.children.clear()


class LinearLayout(ViewGroup):
    VERTICAL=1
    HORIZONTAL=0
    LayoutParams=LayoutParams

    def setOrientation(self,orientation):
        self.orientation=orientation

    def setGravity(self,gravity):
        self.gravity=gravity

    def setBaselineAligned(self,aligned):
        self.baseline_aligned=aligned


class ScrollView(ViewGroup):
    LayoutParams=LayoutParams

    def setFillViewport(self,fill):
        self.fill_viewport=fill


class HorizontalScrollView(ScrollView):
    def setHorizontalScrollBarEnabled(self,enabled):
        self.scrollbar=enabled

    def getWidth(self):
        return 320

    def scrollTo(self,x,y):
        self.scroll=(x,y)


class TextView(View):
    def setMinHeight(self,height):
        self.text_min_height=height

    def setText(self,text):
        self.text=text

    def setTextSize(self,size):
        self.size=size

    def setTextColor(self,color):
        self.color=color

    def setGravity(self,gravity):
        self.gravity=gravity

    def setSingleLine(self,single):
        self.single_line=single

    def getPaint(self):
        return SimpleNamespace(measureText=lambda text:len(text)*8)


class ImageView(View):
    def setImageResource(self,resource):
        self.resource=resource

    def setColorFilter(self,color):
        self.color=color


class GradientDrawable:
    def setCornerRadius(self,radius):
        self.radius=radius

    def setColor(self,color):
        self.color=color


class LayoutAPITests(unittest.TestCase):
    def test_strict_shell_builds_all_tabs_and_reaches_history_body(self):
        cls=load_screen()
        screen=cls.__new__(cls)
        screen.context=object()
        screen.root=LinearLayout(screen.context)
        screen.java=SimpleNamespace(getBottomInset=lambda:18)
        screen.alive=screen.visible=True
        screen.serial=1
        screen.tab=0
        screen.backup_inflight=False
        screen.tr=lambda ru,en:en
        screen.dp=lambda value:int(value)
        # Theme.getColor returns a signed Java int, not unsigned Python ARGB.
        screen.color=lambda key:(0xff112233 if key=="key_windowBackgroundWhiteBlueText" else 0xff778899)-2**32
        screen._layout_actionbar=lambda title,subtitle:True
        widget=ModuleType("android.widget")
        widget.HorizontalScrollView=HorizontalScrollView
        widget.ImageView=ImageView
        messenger=ModuleType("org.telegram.messenger")
        messenger.R=SimpleNamespace(drawable=SimpleNamespace(
            msg_recent=101,msg_fave=102,msg_stats=103,msg_settings=104))
        delayed=[]
        with patch.dict(sys.modules,{"android.widget":widget,"org.telegram.messenger":messenger}),patch.dict(
                cls.shell.__globals__,{"LinearLayout":LinearLayout,"ScrollView":ScrollView,
                "TextView":TextView,"GradientDrawable":GradientDrawable,
                "Gravity":SimpleNamespace(CENTER_VERTICAL=16,CENTER=17),
                "OnClickListener":lambda callback:callback,
                "run_on_ui_thread":lambda callback,delay:delayed.append(callback)}):
            # r4 raises AttributeError here before the history body can render.
            screen.shell("Rewind","Local notification journal")
        self.assertEqual(len(screen.root.children),2)
        nav=screen.root.children[1][0]
        self.assertIsInstance(nav,HorizontalScrollView)
        bar=nav.children[0][0]
        self.assertEqual(len(bar.children),4)
        for i,(tile,params) in enumerate(bar.children):
            self.assertEqual(tile.minimum_height,64)
            self.assertEqual(tile.selected,i==0)
            self.assertEqual(tile.children[0][0].resource,101+i)
            self.assertTrue(tile.children[1][0].single_line)
            self.assertGreaterEqual(params.width,64)
        self.assertEqual(screen.root.padding,(0,0,0,18))
        self.assertIs(screen.scroll.children[0][0],screen.body)
        self.assertEqual(len(delayed),1)

    def test_tab_failure_is_reported_at_specific_stage_and_propagates(self):
        cls=load_screen()
        screen=cls.__new__(cls)
        failure=AttributeError("synthetic API mismatch")
        screen._layout_tabs_impl=Mock(side_effect=failure)
        screen._layout_shell=Mock(side_effect=lambda *_:screen._layout_tabs())
        with patch.object(cls,"ui_stage",create=True) as stage:
            with self.assertRaises(AttributeError) as caught:
                screen.shell("Rewind")
        self.assertIs(caught.exception,failure)
        self.assertEqual([call.args for call in stage.call_args_list],[
            (screen,"shell","started",None),
            (screen,"tabs","started",None),
            (screen,"tabs","failed",failure),
            (screen,"shell","failed",failure),
        ])

    def test_insets_reports_applied_padding_not_native_header_height(self):
        cls=load_screen()
        screen=cls.__new__(cls)
        screen.java=SimpleNamespace(getBottomInset=lambda:18)
        screen._layout_native_header=True
        screen._layout_native_insets=(4,24,6,20)
        view=LinearLayout(object())
        with patch.object(cls,"ui_stage",create=True) as stage,patch.object(
                cls,"ui_insets",create=True) as insets:
            screen._layout_apply_insets(view)
        self.assertEqual(view.padding,(4,0,6,20))
        insets.assert_called_once_with(screen,"applied",top=0,bottom=20)
        self.assertEqual([call.args for call in stage.call_args_list],[
            (screen,"insets","started",None),(screen,"insets","ok",None)])


if __name__=="__main__":
    unittest.main()
