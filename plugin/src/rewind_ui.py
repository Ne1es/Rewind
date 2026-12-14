"""Native Android journal screen, with explicit blocked integration states."""
from datetime import datetime, timedelta
from functools import wraps, lru_cache
import json
import time
import weakref

from android.content import Intent
from android.app import Activity
from android.graphics.drawable import GradientDrawable
from android.view import Gravity
from android.widget import LinearLayout, TextView, EditText, ScrollView, Toast
from android.text import InputType
from android_utils import OnClickListener, OnLongClickListener, run_on_ui_thread
from extera_utils.classes import Base, java_subclass, joverride, joverload
from org.telegram.ui.ActionBar import BaseFragment, Theme
from .android_security import credential_intent
from .android_integration import copy_sensitive, navigate, message_route_supported, product_diagnostics
from .rewind_core import CATEGORIES, KINDS, Policy, UNKNOWN_ACCOUNT, UNKNOWN_SOURCE
from .rewind_build import QA_BUILD, PLUGIN_NAME, MANUAL_QA

AUTH, EXPORT, IMPORT = 29110, 29111, 29112
CATEGORY = {"personal":("Личные","Personal"),"group":("Группы","Groups"),
            "channel":("Каналы","Channels"),"bot":("Боты","Bots"),"service":("Служебные","Service"),
            "unknown":("Не определена","Unclassified")}
KIND = dict(zip(("message","reply","mention","reaction","photo","video","video_note","voice",
                 "file","incoming_call","missed_call","reminder","service","unknown"),
                (("Сообщение","Message"),("Ответ","Reply"),("Упоминание","Mention"),
                 ("Реакция","Reaction"),("Фото","Photo"),("Видео","Video"),("Видеосообщение","Video note"),
                 ("Голосовое","Voice"),("Файл","File"),("Входящий звонок","Incoming call"),
                 ("Пропущенный звонок","Missed call"),("Напоминание","Reminder"),
                 ("Служебное","Service"),("Неизвестно","Unknown"))))


_TEXT_KEYS = {"key_windowBackgroundWhiteBlackText", "key_windowBackgroundWhiteGrayText",
              "key_windowBackgroundWhiteBlueText"}

def _rgb(color):
    return tuple((int(color) >> shift) & 255 for shift in (16,8,0))

@lru_cache(maxsize=256)
def _luminance(color):
    def linear(channel):
        value=channel/255
        return value/12.92 if value<=0.04045 else ((value+0.055)/1.055)**2.4
    return sum(weight*linear(channel) for weight,channel in zip((.2126,.7152,.0722),_rgb(color)))

def _contrast(a,b):
    light,dark=sorted((_luminance(int(a)),_luminance(int(b))),reverse=True)
    return (light+.05)/(dark+.05)

def _signed_rgb(channels):
    red,green,blue=channels
    return (0xff000000|(red<<16)|(green<<8)|blue)-2**32

@lru_cache(maxsize=128)
def _readable_color(preferred, backgrounds, minimum):
    def score(color):
        return min(_contrast(color,bg) for bg in backgrounds)
    preferred=_signed_rgb(_rgb(preferred))
    if score(preferred)>=minimum:
        return preferred
    original=_rgb(preferred)
    best=preferred
    for step in range(1,33):
        candidates=[_signed_rgb(tuple(round(c+(target-c)*step/32) for c in original)) for target in (0,255)]
        candidate=max(candidates,key=score)
        if score(candidate)>score(best):
            best=candidate
        if score(candidate)>=minimum:
            return candidate
    return best

@lru_cache(maxsize=64)
def _product_surfaces(white,gray):
    # Extremely divergent custom theme surfaces can have no common readable
    # text color. Use the actual primary theme surface for both in that case.
    if _contrast(_readable_color(-1,(white,gray),4.5),white)<4.5 or _contrast(_readable_color(-1,(white,gray),4.5),gray)<4.5:
        return white,white
    return white,gray


def _ui_component(stage):
    """Record an inner rendering boundary; the outer handler recovers once."""
    def decorate(method):
        @wraps(method)
        def invoke(screen,*args,**kwargs):
            name="favorites" if stage=="history" and getattr(screen,"tab",0)==1 else stage
            serial=getattr(screen,"serial",None)
            screen.ui_stage(name,"started")
            try:
                result=method(screen,*args,**kwargs)
            except Exception as exc:
                screen.ui_stage(name,"failed",exc)
                raise
            if getattr(screen,"serial",None)==serial:
                screen.ui_stage(name,"ok")
            return result
        return invoke
    return decorate


@java_subclass(BaseFragment)
class RewindScreen(Base):
    def __init__(self, controller):
        self.controller = controller
        self.context = None
        self.root = None
        self.alive = True
        self.visible = False
        self.serial = 0
        self.tab = 0
        self.filters = {}
        self.selected = set()
        self.offset = 0
        self.state = {}
        self.detail_id = None
        self.subpage = None
        self.auth_token = None
        self.auth_request_code = None
        self.next_activity_code = AUTH
        self.pending_document = None
        self.backup_inflight = False
        self.backup_attempt = None
        self.pending_picker = None
        self.scroll_y = 0
        self.watch_generation = 0
        self._recovering = False
        self.visible_scope = None
        self._capture_notice_view = None
        self._capture_recording_row = None
        self.consent_dismissed = False
        self.history_results = None
        self._clear_history_cache()
        self.stats_box = None
        self.stats_period = None
        self.stats_generation = 0
        self._account_labels = {}
        self._choice_parent = None
        self._settings_pending = None
        self._settings_controls = []
        self._bound_settings = []
        self._settings_status = None
        self._recording_control_ids = set()
        self._product_menu=None
        self._product_search=None
        self._product_search_open=False
        self._product_popup=None
        self.controller.open_session()

    def tr(self,ru,en):
        return ru if self.controller.locale()=="ru" else en

    def dp(self,n):
        return int(n*self.context.getResources().getDisplayMetrics().density+0.5)

    def color(self,key):
        keys=_TEXT_KEYS|{"key_windowBackgroundWhite","key_windowBackgroundGray"}
        if not self.product_ui() or key not in keys:
            return Theme.getColor(getattr(Theme,key))
        palette=getattr(self,"_product_palette_cache",None)
        if palette is None:
            raw={name:int(Theme.getColor(getattr(Theme,name))) for name in keys}
            surfaces=_product_surfaces(raw["key_windowBackgroundWhite"],raw["key_windowBackgroundGray"])
            palette=dict(raw)
            palette["key_windowBackgroundGray"]=surfaces[1]
            for name in _TEXT_KEYS:
                palette[name]=_readable_color(raw[name],surfaces,4.5)
            self._product_theme_raw=raw
            self._product_palette_cache=palette
        return palette[key]

    def label(self,text,size=16,muted=False,accent=False):
        view = TextView(self.context)
        view.setText(str(text))
        view.setTextSize(size)
        key = "key_windowBackgroundWhiteBlueText" if accent else "key_windowBackgroundWhiteGrayText" if muted else "key_windowBackgroundWhiteBlackText"
        view.setTextColor(self.color(key))
        view.setPadding(self.dp(12),self.dp(6 if self.product_ui() else 8),self.dp(12),self.dp(6 if self.product_ui() else 8))
        return view

    def column(self):
        view=LinearLayout(self.context)
        view.setOrientation(LinearLayout.VERTICAL)
        return view

    def row(self,parent):
        line=LinearLayout(self.context)
        line.setOrientation(LinearLayout.HORIZONTAL)
        parent.addView(line,LinearLayout.LayoutParams(-1,-2))
        return line

    def say(self,text):
        if self.context is not None:
            Toast.makeText(self.context,str(text),Toast.LENGTH_SHORT).show()

    def rounded(self,view,gray=True):
        shape=GradientDrawable()
        shape.setColor(self.color("key_windowBackgroundGray" if gray else "key_windowBackgroundWhite"))
        shape.setCornerRadius(self.dp(12 if self.product_ui() else 16))
        view.setBackground(shape)

    def product_ui(self):
        return bool(getattr(self,"state",{}).get("product_capture") and not QA_BUILD)

    def ripple(self,view,radius=14):
        """Local native pressed feedback; optional on an older bridge."""
        if not self.product_ui():
            return
        try:
            from android.graphics.drawable import RippleDrawable
            from android.content.res import ColorStateList
            mask=GradientDrawable()
            mask.setColor(-1)
            mask.setCornerRadius(self.dp(radius))
            tint=0x20000000|(self.color("key_windowBackgroundWhiteBlueText")&0x00ffffff)
            view.setBackground(RippleDrawable(ColorStateList.valueOf(tint),view.getBackground(),mask))
        except Exception:
            # Cosmetic APIs must never turn a supported UI into an error page.
            pass

    def stop_motion(self,view):
        if view is None:
            return
        try:
            view.animate().cancel()
            view.setAlpha(1.0)
            view.setTranslationY(0.0)
        except Exception:
            pass

    def animate_content(self,view,*,slide=False,duration=None,from_y=0):
        """Native enter/update motion; unchanged rows animate only on displacement.

        No delayed callbacks, overlays, or retained private views. Android's
        animation scale is respected, and unsupported APIs remain static.
        """
        if not self.product_ui() or view is None or not self.alive or not self.visible:
            return
        try:
            from android.animation import ValueAnimator
            if not ValueAnimator.areAnimatorsEnabled() or not view.isAttachedToWindow():
                return
            animator=view.animate()
            animator.cancel()
            try:
                alpha=float(view.getAlpha())
                translation=float(view.getTranslationY())
            except Exception:
                alpha,translation=1.0,0.0
            if from_y:
                # The row itself has already been moved by the native layout;
                # visually continue from its previous position.
                view.setTranslationY(translation+float(from_y))
            elif alpha>=0.999 and abs(translation)<0.01:
                view.setAlpha(0.90 if slide else 0.95)
                view.setTranslationY(float(self.dp(4)) if slide else 0.0)
            try:
                from android.view.animation import DecelerateInterpolator
                animator.setInterpolator(DecelerateInterpolator(1.0))
            except Exception:
                pass
            animator.alpha(1.0).translationY(0.0).setDuration(duration or (240 if slide else 180)).start()
        except Exception:
            self.stop_motion(view)

    def surface(self,parent,gray=False):
        card=self.column()
        self.rounded(card,gray)
        card.setPadding(self.dp(4),self.dp(4),self.dp(4),self.dp(4))
        layout=LinearLayout.LayoutParams(-1,-2)
        layout.setMargins(self.dp(4),self.dp(4),self.dp(4),self.dp(4))
        parent.addView(card,layout)
        return card

    def heading(self,parent,text):
        view=self.text(parent,text,14,True)
        self.emphasize(view)
        return view

    def emphasize(self,view):
        from android.graphics import Typeface
        view.setTypeface(view.getTypeface(),Typeface.BOLD)

    def chip(self,parent,text,action,selected=False,weight=False):
        view=self.button(parent,text,action,weight)
        shape=GradientDrawable()
        shape.setCornerRadius(self.dp(20))
        accent=self.color("key_windowBackgroundWhiteBlueText")
        shape.setColor((0x24000000|(accent&0x00ffffff)) if selected and self.product_ui()
                       else self.color("key_windowBackgroundWhiteBlueText" if selected else "key_windowBackgroundGray"))
        view.setBackground(shape)
        if selected:
            view.setTextColor(accent if self.product_ui() else self.color("key_windowBackgroundWhite"))
        view.setSelected(selected)
        view.setMinHeight(self.dp(48))
        self.ripple(view,20)
        return view

    def chip_strip(self,parent,items):
        from android.widget import HorizontalScrollView
        scroll=HorizontalScrollView(self.context)
        scroll.setHorizontalScrollBarEnabled(False)
        strip=LinearLayout(self.context)
        strip.setOrientation(LinearLayout.HORIZONTAL)
        scroll.addView(strip,HorizontalScrollView.LayoutParams(-2,-2))
        parent.addView(scroll,LinearLayout.LayoutParams(-1,-2))
        chosen=None
        for label,action,selected in items:
            view=self.chip(strip,label,action,selected)
            layout=LinearLayout.LayoutParams(-2,-2)
            layout.setMargins(self.dp(3),self.dp(3),self.dp(3),self.dp(3))
            view.setLayoutParams(layout)
            if selected:
                chosen=view
        if chosen is not None:
            serial=self.serial
            ref=weakref.ref(self)
            def reveal():
                screen=ref()
                if screen is None or not screen.alive or not screen.visible or screen.serial!=serial:
                    return
                try:
                    if scroll.isAttachedToWindow() and chosen.isAttachedToWindow():
                        scroll.scrollTo(max(0,chosen.getRight()-scroll.getWidth()+screen.dp(3)),0)
                except Exception as exc:
                    screen.ui_stage("action","skipped",exc)
            try:
                run_on_ui_thread(reveal,100)
            except Exception as exc:
                self.ui_stage("action","skipped",exc)
        return scroll

    def setting_row(self,parent,title,value,action,*,avatar_title=None):
        self.row_divider(parent)
        line=self.row(parent)
        line.setGravity(Gravity.CENTER_VERTICAL)
        line.setMinimumHeight(self.dp(48))
        if avatar_title is not None:
            self.product_avatar(line,{"title":avatar_title},34)
        name=self.label(title,16)
        line.addView(name,LinearLayout.LayoutParams(0,-2,1.0))
        right=self.label((str(value)+"  " if value!="" else "")+"›",14,muted=True)
        right.setGravity(Gravity.END|Gravity.CENTER_VERTICAL)
        line.addView(right,LinearLayout.LayoutParams(-2,-2))
        line.setContentDescription(title+", "+str(value))
        invoke=self.guarded_action(line,action)
        line.setOnClickListener(OnClickListener(lambda _:invoke()))
        self.ripple(line)
        return line

    def row_divider(self,parent,*,on_white=False):
        if parent.getChildCount():
            divider=TextView(self.context)
            divider.setBackgroundColor(self.color("key_windowBackgroundGray" if on_white else "key_windowBackgroundWhite"))
            layout=LinearLayout.LayoutParams(-1,max(1,self.dp(1)))
            layout.setMargins(self.dp(58 if on_white else 12),0,self.dp(12),0)
            parent.addView(divider,layout)

    def safe_click(self,action):
        if self.alive and self.visible:
            try:
                action()
            except Exception as exc:
                self.ui_failure("action",exc)

    def guarded_action(self,view,action,*,account_independent=False):
        """A detached or obsolete widget cannot act on a newer screen/account."""
        serial=self.serial
        scope=getattr(self,"visible_scope",None)
        settings_control=(self.product_ui() and getattr(self,"tab",None)==3
                          and getattr(self,"detail_id",None) is None and not account_independent)
        if settings_control:
            if not hasattr(self,"_settings_controls"):
                self._settings_controls=[]
            self._settings_controls.append((serial,view))
            if getattr(self,"_settings_pending",None)==serial:
                try:
                    view.setEnabled(False)
                except Exception:
                    pass
        def invoke():
            if not self.alive or not self.visible or self.serial!=serial:
                return False
            try:
                if not view.isAttachedToWindow():
                    return False
                if settings_control and getattr(self,"_settings_pending",None)==serial:
                    return False
                if not account_independent and scope is not None and (self.visible_scope!=scope or self.controller.account_context()!=scope):
                    return False
                self.safe_click(action)
                return True
            except Exception as exc:
                self.ui_failure("action",exc)
                return False
        return invoke

    def button(self,parent,text,fn,weight=False,enabled=True,*,account_independent=False):
        view=self.label(text,14,muted=not enabled,accent=enabled)
        view.setGravity(Gravity.CENTER)
        view.setMinHeight(self.dp(48))
        view.setEnabled(enabled)
        if enabled:
            invoke=self.guarded_action(view,fn,account_independent=account_independent)
            view.setOnClickListener(OnClickListener(lambda _:invoke()))
            self.ripple(view)
        parent.addView(view,LinearLayout.LayoutParams(0 if weight else -1,-2,1.0 if weight else 0.0))
        return view

    def text(self,parent,text,size=16,muted=False):
        view=self.label(text,size,muted)
        parent.addView(view,LinearLayout.LayoutParams(-1,-2))
        return view

    @staticmethod
    def _private_view(view):
        # View APIs: exclude this local subtree from parent state saving,
        # Autofill and Content Capture. Never modify the host Activity Window.
        # Both NO_EXCLUDE_DESCENDANTS constants are 8 (API 26/29+).
        # Do not silently proceed with private data if the bridge lacks an API.
        view.setSaveEnabled(False)
        view.setSaveFromParentEnabled(False)
        view.setImportantForAutofill(8)
        view.setImportantForContentCapture(8)

    def field(self,parent,hint,value="",password=False):
        view=EditText(self.context)
        self._private_view(view)
        view.setTextColor(self.color("key_windowBackgroundWhiteBlackText"))
        view.setHintTextColor(self.color("key_windowBackgroundWhiteGrayText"))
        view.setTextSize(16)
        view.setSingleLine(True)
        view.setHint(hint)
        view.setMinHeight(self.dp(48))
        if password:
            view.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD)
        # Set after input type/single-line configuration, before user data.
        # This is an IME request, not a guarantee of keyboard behavior.
        view.setImeOptions(int(view.getImeOptions())|0x01000000)
        view.setText(str(value))
        parent.addView(view,LinearLayout.LayoutParams(-1,-2))
        return view

    def request(self,op,params,success,failure=None):
        self.ui_stage("request")
        try:
            self._request(op,params,success,failure)
        except Exception as exc:
            self.ui_failure("request",exc)
        else:
            self.ui_stage("request","ok")

    def _request(self,op,params,success,failure=None):
        bound=self.state.get("active")
        context=self.controller.account_context()
        if ((bound is not None and bound!=context[0])
                or (self.visible_scope is not None and self.visible_scope!=context)):
            self._discard_external_requests()
            self.reset_private()
            self.refresh()
            return
        if bound is not None:
            params=dict(params,expected_account=bound)
        params=dict(params,expected_context=context)
        if op=="state" and self.visible_scope is None:
            # Observe changes even while a state reply is pending and may
            # be discarded by the controller's generation guard.
            self.visible_scope=context
        serial=self.serial
        def result(reply):
            if not self.alive or not self.visible or serial!=self.serial:
                return
            self.ui_stage("callback")
            try:
                if self.controller.account_context()!=context:
                    self._discard_external_requests()
                    self.reset_private()
                    self.refresh()
                    self.ui_stage("callback","skipped")
                    return
                if reply.get("ok"):
                    success(reply["data"])
                else:
                    code=reply.get("error","operation_failed")
                    if failure is not None:
                        failure(code)
                    else:
                        self.error(code)
            except Exception as exc:
                self.ui_failure("callback",exc)
            else:
                if serial==self.serial:
                    self.ui_stage("callback","ok")
        self.controller.request(op,params,result)

    def error(self,code):
        self.say(self.tr("Операция недоступна: ","Operation unavailable: ")+str(code))
        if hasattr(self,"body") and self.body is not None:
            self.text(self.body,self.tr("Ошибка: ","Error: ")+str(code),14,True)
        else:
            self.ui_failure("callback")

    def ui_stage(self,stage,status="started",exc=None):
        try:
            self.controller.qa_ui_stage(stage,status,exc)
        except Exception:
            # Telemetry cannot break or alter the application operation.
            pass

    def ui_insets(self,status,top=None,bottom=None):
        try:
            self.controller.qa_ui_insets(status,top,bottom)
        except Exception:
            pass

    def ui_failure(self,stage,exc=None):
        """One terminal error, then fail closed without re-entering shell()."""
        try:
            self.controller.qa_ui_failure(stage,exc)
        except Exception:
            pass
        if not getattr(self,"alive",False) or not getattr(self,"visible",False):
            return
        self._recovering_product=self.product_ui()
        self._recovering=True
        self.ui_stage("recovery")
        self.serial=getattr(self,"serial",0)+1
        self.watch_generation=getattr(self,"watch_generation",0)+1
        # Invalidate all in-flight actions, private results, auth and backup
        # operations even when the previous shell was only partially created.
        safe=True
        for cleanup in (self.controller.suspend,self._discard_external_requests,self.reset_private):
            try:
                cleanup()
            except Exception as recovery_error:
                self.ui_stage("recovery","failed",recovery_error)
                safe=False
        try:
            if self.root is not None:
                self.root.removeAllViews()
            self.body=self.scroll=None
            if not safe:
                raise RuntimeError("recovery_cleanup_failed")
            self._ui_recovery_page()
            self.ui_stage("recovery","ok")
        except Exception as recovery_error:
            self.ui_stage("recovery","failed",recovery_error)
            # The simple recovery UI can also fail at a native boundary.
            # Never keep partial private widgets visible or retry automatically.
            self.visible=False
            try:
                self.controller.close_session()
            except Exception as close_error:
                self.ui_stage("recovery","failed",close_error)
            try:
                if self.root is not None:
                    self.root.removeAllViews()
            except Exception as close_error:
                self.ui_stage("recovery","failed",close_error)
                try:
                    # If the native container cannot be cleared, hide it
                    # before attempting to close the fragment.
                    self.root.setVisibility(8)
                except Exception as hide_error:
                    self.ui_stage("recovery","failed",hide_error)
            try:
                self.java.finishFragment()
            except Exception as close_error:
                self.ui_stage("recovery","failed",close_error)
        try:
            if getattr(self,"_recovering_product",False):
                self.say(self.tr("Ошибка интерфейса","UI error"))
            else:
                self.say(self.tr("Ошибка интерфейса. Диагностика доступна в менеджере плагинов.",
                                 "UI error. Diagnostics are available in the plugin manager."))
        except Exception as notice_error:
            self.ui_stage("diagnostics","skipped",notice_error)

    def _ui_recovery_page(self):
        # Use only ordinary TextViews and addView(View); do not depend on the
        # failed ActionBar, tabs, theme, body, or custom layout constructors.
        if self.root is None:
            raise RuntimeError("recovery_root_missing")
        serial=self.serial
        message=TextView(self.context)
        if getattr(self,"_recovering_product",False):
            message.setText(self.tr("Ошибка интерфейса. Повторите попытку.","UI error. Try again."))
        else:
            message.setText("Ошибка интерфейса / UI error\nПовторите попытку или скопируйте QA-диагностику в менеджере плагинов.\nRetry or copy QA diagnostics in the plugin manager.")
        self.root.addView(message)
        button=TextView(self.context)
        button.setText("Повторить / Retry")
        def retry(_):
            if not self.alive or not self.visible or self.serial!=serial:
                return
            self.serial+=1
            try:
                self._recovering=False
                self.watch_account()
                self.refresh()
            except Exception as exc:
                self.ui_failure("recovery",exc)
        button.setOnClickListener(OnClickListener(retry))
        self.root.addView(button)
        if QA_BUILD and MANUAL_QA:
            diagnostic=TextView(self.context)
            diagnostic.setText("Скопировать QA-диагностику / Copy QA diagnostics")
            def copy_diagnostics(_):
                if not self.alive or not self.visible or self.serial!=serial:
                    return
                try:
                    content=self.controller.qa_report()
                    if type(content) is not str or not content:
                        raise RuntimeError("report_unavailable")
                    copy_sensitive(content)
                    self.say("QA report copied / Отчёт скопирован")
                except Exception as exc:
                    self.ui_stage("diagnostics","skipped",exc)
                    try:
                        self.say("Copy QA diagnostics in the plugin manager / Скопируйте отчёт в менеджере плагинов")
                    except Exception as notice_error:
                        self.ui_stage("diagnostics","skipped",notice_error)
            diagnostic.setOnClickListener(OnClickListener(copy_diagnostics))
            self.root.addView(diagnostic)

    def scope(self):
        if self.product_ui():
            account=self.filters.get("account")
            eligible=self.state.get("eligible",())
            return {"all_accounts":True,"account":account} if len(eligible)>1 and account in eligible else {"all_accounts":True}
        return {key:self.filters[key] for key in ("account","all_accounts") if key in self.filters}

    def _discard_external_requests(self):
        token=getattr(self,"auth_token",None)
        if token is not None:
            self.controller.cancel_auth(token)
        if self.backup_inflight:
            self.controller.cancel_ui_operations()
        self.backup_inflight=False
        self.backup_attempt=None
        self.pending_document=self.pending_picker=self.auth_token=None
        self.auth_request_code=None

    def reset_private(self):
        self._clear_product_menu()
        if self.product_ui():
            self.tab=0
        self._product_search_open=False
        self._product_avatar_cache=None
        self._product_palette_cache=None
        self._product_avatar_pending={}
        self._product_avatar_active=None
        executor=getattr(self,"_product_avatar_executor",None)
        self._product_avatar_executor=None
        if executor is not None:
            executor.shutdown(wait=False,cancel_futures=True)
        self._clear_history_cache()
        self.stop_motion(getattr(self,"body",None))
        self.stop_motion(getattr(self,"history_results",None))
        self.stop_motion(getattr(self,"stats_box",None))
        dismiss=getattr(self,"_dismiss_confirmation",None)
        if dismiss is not None:
            dismiss()
        if self.subpage=="backup" or self.backup_inflight:
            if self.backup_inflight:
                self.controller.cancel_ui_operations()
            self.backup_inflight=False
            self.backup_attempt=None
            self.pending_document=None
        self.serial+=1
        self.state={}
        self._capture_notice_view=None
        self._capture_recording_row=None
        self._account_labels={}
        self._choice_parent=None
        self._settings_pending=None
        self._settings_controls=[]
        self._bound_settings=[]
        self._settings_status=None
        self._recording_control_ids=set()
        self.selected.clear()
        self.detail_id=None
        self.subpage=None
        self.filters={}
        self.offset=0
        self.scroll_y=0
        self.visible_scope=None
        self.consent_dismissed=False
        self.history_results=None
        self.stats_box=None
        self.stats_period=None
        self.stats_generation=getattr(self,"stats_generation",0)+1
        self.stats_controls=None
        self.settings_group=None
        if self.root is not None:
            self.root.removeAllViews()
        self.body=None
        self.scroll=None

    def background(self):
        self.visible=False
        self.watch_generation+=1
        try:
            self.controller.suspend()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
        try:
            self.reset_private()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
            if self.root is not None:
                try:
                    self.root.removeAllViews()
                except Exception as cleanup_error:
                    self.ui_stage("recovery","failed",cleanup_error)
                    try:
                        self.root.setVisibility(8)
                    except Exception as hide_error:
                        self.ui_stage("recovery","failed",hide_error)

    @joverride()
    def createView(self,context):
        self.ui_stage("lifecycle")
        try:
            self.context=context
            self.visible=True
            self.root=self.column()
            self._private_view(self.root)
            self._layout_native_header=False
            self._layout_native_insets=(0,0,0,0)
            self._layout_native_insets_observed=False
            self.java.fragmentView=self.root
            self._resume_visible_ui()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
        else:
            self.ui_stage("lifecycle","ok")
        return self.root

    @joverride()
    def onResume(self):
        try:
            super().onResume()
            self.visible=True
            self._resume_visible_ui()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)

    def _resume_visible_ui(self):
        if getattr(self,"_recovering",False):
            # A theme/lifecycle event must not reopen a private journal after
            # its account watcher was invalidated. Only explicit Retry can.
            if self.root is not None:
                self.root.removeAllViews()
                self.serial+=1
                self._ui_recovery_page()
            return
        self.watch_account()
        if self.root is not None:
            self.refresh()

    @joverride()
    def onPause(self):
        try:
            self.background()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
        finally:
            try:
                super().onPause()
            except Exception as exc:
                self.ui_failure("lifecycle",exc)

    @joverride()
    def onFragmentDestroy(self):
        self.alive=False
        try:
            self.background()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
        finally:
            try:
                self.controller.close_session()
            except Exception as exc:
                self.ui_failure("lifecycle",exc)
            self.pending_document=self.pending_picker=self.auth_token=None
            self.root=self.context=None
            try:
                super().onFragmentDestroy()
            except Exception as exc:
                self.ui_failure("lifecycle",exc)

    @joverride()
    def onThemeColorsChanged(self):
        self._product_palette_cache=None
        try:
            super().onThemeColorsChanged()
            if self.visible and self.root is not None and not getattr(self,"_recovering",False):
                if self.product_ui() and getattr(self,"history_results",None) is not None:
                    # Preserve the current query and viewport when rebuilding
                    # the native menu and palette for a new theme.
                    field=getattr(self,"_product_search",None)
                    if field is not None:
                        self.sync_search(str(field.getText()))
                    self.scroll_y=self.scroll.getScrollY()
                self.refresh()
        except Exception as exc:
            self.ui_failure("lifecycle",exc)

    @joverload("onBackPressed",["boolean"])
    def onBackPressed(self,fromGesture):
        try:
            if self.product_ui():
                return not self._product_back()
            if self.subpage is not None or self.detail_id is not None or self.selected:
                self.go_back()
                return False
            if self._can_return_from_statistics():
                self.select_tab(3)
                return False
        except Exception as exc:
            self.ui_failure("lifecycle",exc)
        return True

    def go_back(self):
        if self.product_ui():
            self._product_back()
            return
        if (self.product_ui() and self.selected and self.subpage is None
                and self.detail_id is None and getattr(self,"_history_data",None) is not None):
            self.selected.clear()
            self.render_rows(self._history_data)
            return
        if self.subpage=="backup":
            self.controller.cancel_ui_operations()
            self.backup_inflight=False
            self.backup_attempt=None
        self.pending_document=None
        previous=self.subpage
        self.detail_id=self.subpage=None
        if self.product_ui() and self.tab==3:
            if previous=="product_diagnostics":
                self.subpage="advanced_settings"
            elif previous=="settings_choices":
                self.subpage=getattr(self,"_choice_parent",None)
        self._choice_parent=None
        self.selected.clear()
        self.refresh()

    def _can_return_from_statistics(self):
        return (self.product_ui() and self.tab==2 and self.state.get("account_available")
                and not self.state.get("locked") and not self.state.get("storage_error"))

    def _layout_back(self):
        if not self.alive or not self.visible:
            return
        if self.product_ui():
            if not self._product_back():
                self.java.finishFragment()
            return
        if self.subpage is not None or self.detail_id is not None or self.selected:
            self.go_back()
        elif self._can_return_from_statistics():
            self.select_tab(3)
        else:
            self.java.finishFragment()

    def _product_back(self):
        if self.detail_id is not None:
            self.detail_id=None
        elif self.subpage in ("confirm","statistics"):
            self.subpage="settings"
            self.tab=3
        elif self.subpage in ("settings","filters","account_settings","category_settings"):
            self.subpage=None
            self.tab=0
        elif getattr(self,"_product_search_open",False):
            item=getattr(self,"_product_search_item",None)
            if item is not None:
                try:
                    if not item.isSearchFieldVisible():
                        self._product_search_open=False
                        return False
                    self.java.getActionBar().closeSearchField()
                    self._product_search.setText("")
                except Exception:
                    pass
            self._product_search_open=False
            self.filters.pop("search",None)
            self.offset=self.scroll_y=0
        else:
            return False
        self.refresh()
        return True

    def _product_open(self,page):
        self.tab=3 if page=="settings" else 2 if page=="statistics" else 0
        self.subpage=page
        self.detail_id=None
        self.refresh()

    def _clear_product_menu(self):
        # The fragment's ActionBar is outside its private root.
        field=getattr(self,"_product_search",None)
        menu=getattr(self,"_product_menu",None)
        popup=getattr(self,"_product_popup",None)
        self._product_search=self._product_menu=self._product_popup=None
        self._product_search_item=None
        if popup is not None:
            try: popup.dismiss()
            except Exception: pass
        if field is not None:
            try: field.setText("")
            except Exception: pass
        if menu is not None:
            try: self.java.getActionBar().closeSearchField()
            except Exception: pass
            try: menu.clearItems()
            except Exception: pass

    def _product_actionbar_menu(self,kind):
        """Use native ActionBar APIs present in the exact client DEX."""
        if not getattr(self,"_layout_native_header",False):
            return False
        try:
            from org.telegram.messenger import R
            bar=self.java.getActionBar()
            menu=bar.createMenu()
            self._product_menu=menu
            menu.clearItems()
            if kind=="history":
                search=menu.addItem(1,R.drawable.msg_search)
                search.setContentDescription(self.tr("Поиск","Search"))
                search.setIsSearchField(True)
                field=search.getSearchField()
                self._private_view(field)
                field.setImeOptions(int(field.getImeOptions())|0x01000000)
                field.setHint(self.tr("Поиск","Search"))
                self._product_search=field
                self._product_search_item=search
                settings=menu.addItem(2,R.drawable.msg_settings)
                settings.setContentDescription(self.tr("Настройки","Settings"))
                def open_settings():
                    self.sync_search(str(field.getText()))
                    self._product_open("settings")
                action=self.guarded_action(settings,open_settings)
                settings.setOnClickListener(OnClickListener(lambda _:action()))
                def toggle():
                    if search.isSearchFieldVisible():
                        bar.closeSearchField()
                        self._product_search_open=False
                        field.setText("")
                    else:
                        search.openSearch(True)
                        self._product_search_open=True
                invoke=self.guarded_action(search,toggle)
                search.setOnClickListener(OnClickListener(lambda _:invoke()))
                if self.filters.get("search") or self._product_search_open:
                    self._product_search_open=True
                    search.openSearch(False)
                field.setText(self.filters.get("search",""))
                return True
        except Exception as exc:
            self.ui_stage("actionbar","skipped",exc)
            self._clear_product_menu()
        return False

    def _layout_stage(self,stage,status="started",exc=None):
        # Optional during isolated worktree tests; the integrated diagnostics
        # implementation is owned by the diagnostics worker.
        report=getattr(type(self),"ui_stage",None)
        if report is not None:
            report(self,stage,status,exc)

    def _layout_actionbar(self,title,subtitle):
        """Use this fragment's native ActionBar, never the activity window."""
        self._layout_stage("actionbar")
        bar=None
        try:
            from org.telegram.messenger import R
            bar=self.java.getActionBar()
            if bar is None:
                self._layout_stage("actionbar","skipped")
                return False
            bar.setTitle(title)
            bar.setSubtitle(subtitle or None)
            bar.setBackButtonImage(R.drawable.ic_ab_back)
            bar.setBackButtonContentDescription(self.tr("Назад","Back"))
            back=bar.getBackButton()
            if back is None:
                raise RuntimeError("actionbar_back_unavailable")
            ref=weakref.ref(self)
            def invoke(_):
                screen=ref()
                if screen is not None:
                    screen.safe_click(screen._layout_back)
            back.setOnClickListener(OnClickListener(invoke))
            bar.setAddToContainer(True)
            self._layout_stage("actionbar","ok")
            return True
        except Exception as exc:
            self._layout_stage("actionbar","failed",exc)
            # A different SDK may lack a method. Retain the local header/back
            # rather than making the entire journal inaccessible.
            if bar is None:
                try:
                    bar=self.java.getActionBar()
                except Exception:
                    pass
            if bar is not None:
                try:
                    bar.setAddToContainer(False)
                except Exception:
                    pass
            return False

    def _layout_apply_insets(self,view):
        self._layout_stage("insets")
        try:
            self._layout_apply_insets_impl(view)
        except Exception as exc:
            self._layout_stage("insets","failed",exc)
            report=getattr(type(self),"ui_insets",None)
            if report is not None:
                report(self,"failed")
            raise
        self._layout_stage("insets","ok")

    def _layout_apply_insets_impl(self,view):
        """Absolute padding, excluding the IME and the native header's top inset."""
        left,top,right,bottom=getattr(self,"_layout_native_insets",(0,0,0,0))
        observed=getattr(self,"_layout_native_insets_observed",False)
        try:
            bottom=max(bottom,int(self.java.getBottomInset()))
            observed=True
        except Exception as exc:
            self._layout_stage("insets","skipped",exc)
        try:
            insets=view.getRootWindowInsets()
        except Exception as exc:
            insets=None
            self._layout_stage("insets","skipped",exc)
        if insets is not None:
            try:
                from android.view import WindowInsets
                safe=insets.getInsets(WindowInsets.Type.systemBars()|WindowInsets.Type.displayCutout())
                left=max(left,int(safe.left))
                top=max(top,int(safe.top))
                right=max(right,int(safe.right))
                bottom=max(bottom,int(safe.bottom))
                observed=True
            except Exception as exc:
                self._layout_stage("insets","skipped",exc)
                # API 26–29, or an SDK without the nested Type proxy.
                # Stable bottom inset avoids treating a resized keyboard as
                # navigation bar padding.
                try:
                    left=max(left,int(insets.getSystemWindowInsetLeft()))
                    top=max(top,int(insets.getSystemWindowInsetTop()))
                    right=max(right,int(insets.getSystemWindowInsetRight()))
                    bottom=max(bottom,int(insets.getStableInsetBottom()))
                    observed=True
                except Exception as fallback_error:
                    self._layout_stage("insets","skipped",fallback_error)
                try:
                    cutout=insets.getDisplayCutout()
                    if cutout is not None:
                        left=max(left,int(cutout.getSafeInsetLeft()))
                        top=max(top,int(cutout.getSafeInsetTop()))
                        right=max(right,int(cutout.getSafeInsetRight()))
                        bottom=max(bottom,int(cutout.getSafeInsetBottom()))
                        observed=True
                except Exception as cutout_error:
                    self._layout_stage("insets","skipped",cutout_error)
        top=0 if getattr(self,"_layout_native_header",False) else max(0,top)
        bottom=max(0,bottom)
        view.setPadding(max(0,left),top,max(0,right),bottom)
        report=getattr(type(self),"ui_insets",None)
        if report is not None:
            report(self,"applied" if observed else "unavailable",top=top,bottom=bottom)

    @joverride()
    def onInsets(self,left,top,right,bottom):
        # BaseFragment owns its insets listener; don't replace or consume it.
        try:
            super().onInsets(left,top,right,bottom)
            self._layout_native_insets=tuple(max(0,int(value)) for value in (left,top,right,bottom))
            self._layout_native_insets_observed=True
            if getattr(self,"root",None) is not None and not getattr(self,"_recovering",False):
                self._layout_apply_insets(self.root)
        except Exception as exc:
            self.ui_insets("failed")
            if getattr(self,"_recovering",False):
                self.ui_stage("insets","failed",exc)
            else:
                self.ui_failure("insets",exc)

    def _layout_tab_width(self,label,text):
        from math import ceil
        try:
            measured=ceil(float(label.getPaint().measureText(text)))
        except Exception:
            try:
                scale=max(1.0,float(self.context.getResources().getConfiguration().fontScale))
            except Exception:
                scale=1.0
            measured=ceil(len(text)*self.dp(10)*scale)
        return max(self.dp(64),measured+2*self.dp(6))

    def _layout_tabs(self):
        self._layout_stage("tabs")
        try:
            self._layout_tabs_impl()
        except Exception as exc:
            self._layout_stage("tabs","failed",exc)
            raise
        self._layout_stage("tabs","ok")

    def _layout_tabs_impl(self):
        if self.product_ui():
            self._product_navigation()
            return
        from android.widget import HorizontalScrollView, ImageView
        nav=HorizontalScrollView(self.context)
        nav.setFillViewport(True)
        nav.setHorizontalScrollBarEnabled(False)
        nav.setSaveEnabled(False)
        self.root.addView(nav,LinearLayout.LayoutParams(-1,-2))
        bar=LinearLayout(self.context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setGravity(Gravity.CENTER_VERTICAL)
        bar.setBaselineAligned(False)
        bar.setPadding(self.dp(4),self.dp(4),self.dp(4),self.dp(4))
        nav.addView(bar,HorizontalScrollView.LayoutParams(-2,-2))
        active_color=self.color("key_windowBackgroundWhiteBlueText")
        muted_color=self.color("key_windowBackgroundWhiteGrayText")
        ref=weakref.ref(self)
        serial=self.serial
        selected_view=None
        for i,(ru,en,resource,fallback) in enumerate((
                ("История","History","msg_recent","◷"),
                ("Избранное","Favorites","msg_fave","★"),
                ("Статистика","Statistics","msg_stats","▥"),
                ("Настройки","Settings","msg_settings","⚙"))):
            name=self.tr(ru,en)
            active=i==self.tab
            color=active_color if active else muted_color
            tile=self.column()
            tile.setGravity(Gravity.CENTER)
            tile.setPadding(self.dp(6),self.dp(6),self.dp(6),self.dp(6))
            # LinearLayout inherits View.setMinimumHeight(int); setMinHeight
            # belongs to TextView, not ViewGroup (r4 native shell regression).
            tile.setMinimumHeight(self.dp(60 if self.product_ui() else 64))
            tile.setSelected(active)
            tile.setContentDescription(name)
            tile.setFocusable(True)
            tile.setSaveEnabled(False)
            if active:
                shape=GradientDrawable()
                shape.setCornerRadius(self.dp(16))
                shape.setColor(0x22000000|(active_color&0x00ffffff))
                tile.setBackground(shape)
                selected_view=tile
            try:
                from org.telegram.messenger import R
                icon=ImageView(self.context)
                icon.setImageResource(getattr(R.drawable,resource))
                icon.setColorFilter(color)
            except Exception:
                icon=TextView(self.context)
                icon.setText(fallback)
                icon.setTextSize(20)
                icon.setTextColor(color)
                icon.setGravity(Gravity.CENTER)
            icon.setImportantForAccessibility(2)  # Parent owns the tab label.
            tile.addView(icon,LinearLayout.LayoutParams(self.dp(24),self.dp(24)))
            label=TextView(self.context)
            label.setText(name)
            label.setTextSize(12)
            label.setTextColor(color)
            label.setSingleLine(True)
            label.setGravity(Gravity.CENTER)
            label.setImportantForAccessibility(2)
            if self.product_ui():
                label.setPadding(0,self.dp(3),0,0)
                if active:
                    self.emphasize(label)
            tile.addView(label,LinearLayout.LayoutParams(-1,-2))
            width=self._layout_tab_width(label,name)
            # At ordinary widths fillViewport distributes spare space. When
            # font scaling/narrow width needs more space, the entire label
            # stays readable and tabs scroll horizontally instead of shrinking.
            params=LinearLayout.LayoutParams(width,-2,1.0)
            params.setMargins(self.dp(2),0,self.dp(2),0)
            bar.addView(tile,params)
            def choose(_,i=i):
                screen=ref()
                if (screen is not None and screen.alive and screen.visible
                        and screen.serial==serial and not screen.backup_inflight):
                    screen.select_tab(i)
            tile.setOnClickListener(OnClickListener(choose))
            self.ripple(tile,16)
        if selected_view is not None:
            def reveal():
                screen=ref()
                if screen is not None and screen.alive and screen.visible and screen.serial==serial:
                    try:
                        if nav.isAttachedToWindow():
                            nav.scrollTo(max(0,selected_view.getRight()-nav.getWidth()),0)
                    except Exception:
                        pass
            run_on_ui_thread(reveal,100)

    def _product_navigation(self):
        """Two journal tabs and one compact settings entry, with scalable text."""
        from android.widget import HorizontalScrollView, ImageView
        nav=HorizontalScrollView(self.context)
        nav.setFillViewport(True)
        nav.setHorizontalScrollBarEnabled(False)
        nav.setSaveEnabled(False)
        self.root.addView(nav,LinearLayout.LayoutParams(-1,-2))
        bar=LinearLayout(self.context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setGravity(Gravity.CENTER_VERTICAL)
        bar.setPadding(self.dp(8),self.dp(3),self.dp(8),self.dp(3))
        nav.addView(bar,HorizontalScrollView.LayoutParams(-2,-2))
        active_color=self.color("key_windowBackgroundWhiteBlueText")
        muted_color=self.color("key_windowBackgroundWhiteGrayText")
        ref=weakref.ref(self)
        scope=self.visible_scope
        for tab,name in ((0,self.tr("История","History")),
                         (1,self.tr("Избранное","Favorites")),
                         (3,self.tr("Настройки","Settings"))):
            active=tab==self.tab or (tab==3 and self.tab==2)
            tile=self.column()
            tile.setGravity(Gravity.CENTER)
            tile.setMinimumHeight(self.dp(48))
            tile.setContentDescription(name)
            tile.setFocusable(True)
            tile.setSelected(active)
            tile.setSaveEnabled(False)
            if active:
                shape=GradientDrawable()
                shape.setColor(0x20000000|(active_color&0x00ffffff))
                shape.setCornerRadius(self.dp(12))
                tile.setBackground(shape)
            color=active_color if active else muted_color
            if tab==3:
                try:
                    from org.telegram.messenger import R
                    child=ImageView(self.context)
                    child.setImageResource(R.drawable.msg_settings)
                    child.setColorFilter(color)
                except Exception:
                    child=self.label("⚙",22,accent=active,muted=not active)
                    child.setGravity(Gravity.CENTER)
                    child.setPadding(0,0,0,0)
                tile.addView(child,LinearLayout.LayoutParams(self.dp(24),self.dp(24)))
                width=self.dp(48)
                weight=0.0
            else:
                child=self.label(name,15,accent=active,muted=not active)
                child.setGravity(Gravity.CENTER)
                child.setSingleLine(True)
                if active:
                    self.emphasize(child)
                tile.addView(child,LinearLayout.LayoutParams(-1,-2))
                width=self._layout_tab_width(child,name)+self.dp(12)
                weight=1.0
            child.setImportantForAccessibility(2)
            layout=LinearLayout.LayoutParams(width,-2,weight)
            layout.setMargins(self.dp(2),0,self.dp(2),0)
            bar.addView(tile,layout)
            def choose(_,target=tab):
                screen=ref()
                if (screen is not None and screen.alive and screen.visible
                        and nav.isAttachedToWindow() and screen.visible_scope==scope
                        and screen.controller.account_context()==scope and not screen.backup_inflight
                        and screen.tab!=target):
                    screen.select_tab(target)
            tile.setOnClickListener(OnClickListener(choose))
            self.ripple(tile,12)

    def _layout_loading(self):
        try:
            from android.widget import ProgressBar
            progress=ProgressBar(self.context)
            params=LinearLayout.LayoutParams(self.dp(32),self.dp(32))
            params.gravity=Gravity.CENTER_HORIZONTAL
            params.setMargins(0,self.dp(24),0,self.dp(8))
            self.body.addView(progress,params)
        except Exception:
            pass
        self.text(self.body,self.tr("Загрузка…","Loading…"),14,True)

    def _layout_state_error(self,_code):
        if not self.alive or not self.visible or self.root is None:
            return
        self.shell(PLUGIN_NAME,self.tr("Журнал недоступен","Journal unavailable"),False)
        self.text(self.body,self.tr("Не удалось загрузить состояние журнала. Попробуйте ещё раз.",
                                   "Could not load journal state. Please try again."),14,True)
        self.button(self.body,self.tr("Повторить","Retry"),lambda:self.refresh())

    def shell(self,title,subtitle="",tabs=True):
        self._capture_notice_view=None
        self._capture_recording_row=None
        self._layout_stage("shell")
        try:
            self._layout_shell(title,subtitle,tabs)
        except Exception as exc:
            self._layout_stage("shell","failed",exc)
            raise
        self._layout_stage("shell","ok")

    def _layout_shell(self,title,subtitle,tabs):
        self._clear_product_menu()
        if self.product_ui():
            tabs=False
        self._clear_history_cache()
        self.stop_motion(getattr(self,"body",None))
        self.stop_motion(getattr(self,"history_results",None))
        self.stop_motion(getattr(self,"stats_box",None))
        self._settings_pending=None
        self._settings_controls=[]
        self._bound_settings=[]
        self._settings_status=None
        self._recording_control_ids=set()
        self.root.removeAllViews()
        self.root.setBackgroundColor(self.color("key_windowBackgroundWhite"))
        if tabs and title!=PLUGIN_NAME:
            if not self.product_ui() or self.tab in (2,3):
                subtitle=title+(" · "+subtitle if subtitle else "")
            title=PLUGIN_NAME
        self._layout_native_header=self._layout_actionbar(title,subtitle)
        if not self._layout_native_header:
            header=self.row(self.root)
            back=self.button(header,"‹",self._layout_back,True)
            back.setContentDescription(self.tr("Назад","Back"))
            head=self.column()
            header.addView(head,LinearLayout.LayoutParams(0,-2,5.0))
            self.text(head,title,23)
            if subtitle:
                self.text(head,subtitle,13,True)
        if tabs and self.product_ui():
            self._layout_tabs()
        self.scroll=ScrollView(self.context)
        self.scroll.setFillViewport(True)
        self.scroll.setSaveEnabled(False)
        self.root.addView(self.scroll,LinearLayout.LayoutParams(-1,0,1.0))
        self.body=self.column()
        self.body.setPadding(self.dp(8),0,self.dp(8),self.dp(12) if self.product_ui() else self.dp(8))
        self.scroll.addView(self.body,ScrollView.LayoutParams(-1,-2))
        if tabs and not self.product_ui():
            self._layout_tabs()
        elif not tabs:
            self._layout_stage("tabs","skipped")
        self._layout_apply_insets(self.root)

    def select_tab(self,i):
        self.tab=i
        self.history_results=None
        self.stats_box=None
        self.offset=0
        self.scroll_y=0
        self.detail_id=self.subpage=None
        self._choice_parent=None
        self.selected.clear()
        self.refresh()

    def refresh(self):
        if not self.visible or self.root is None or getattr(self,"_recovering",False):
            return
        self.ui_stage("refresh")
        try:
            self._refresh()
        except Exception as exc:
            self.ui_failure("refresh",exc)
        else:
            self.ui_stage("refresh","ok")

    def _refresh(self):
        # Retry after an unsupported bridge must not bypass root privacy.
        self._private_view(self.root)
        dismiss=getattr(type(self),"_dismiss_confirmation",None)
        if dismiss is not None:
            dismiss(self)
        if self.backup_inflight:
            if (self.pending_document is not None
                    and self.pending_document[2]==self.controller.account_context()):
                # Theme refresh must not invalidate the completion callback
                # or hide cancellation while the operation owns this page.
                self.password_page()
                return
            self._discard_external_requests()
            self.reset_private()
        cancel_queries=getattr(getattr(self,"controller",None),"cancel_queries",None)
        if cancel_queries is not None:
            cancel_queries()
        self.serial+=1
        self._clear_product_menu()
        # Keep the existing shell only while it is known private-safe and
        # no content from a different tab/detail is left actionable.
        self._clear_history_cache()
        self.history_results=None
        self._capture_notice_view=None
        self._capture_recording_row=None
        if self.product_ui() and getattr(self,"body",None) is not None and self.visible_scope==self.controller.account_context():
            self.stop_motion(self.body)
            self.body.removeAllViews()
            self._layout_loading()
        else:
            self.shell(PLUGIN_NAME,self.tr("Локальный журнал уведомлений","Local notification journal"),False)
            self._layout_loading()
        self.request("state",{},self.render,self._layout_state_error)

    def watch_account(self):
        self.watch_generation+=1
        generation=self.watch_generation
        ref=weakref.ref(self)
        def check():
            screen=ref()
            if screen is None or not screen.alive or not screen.visible or screen.watch_generation!=generation:
                return
            try:
                scope=screen.controller.account_context()
                if screen.visible_scope is not None and scope!=screen.visible_scope:
                    screen._discard_external_requests()
                    screen.reset_private()
                    screen.refresh()
                elif QA_BUILD or screen.state.get("product_capture"):
                    screen._sync_capture_presentation(scope)
                    screen._pump_avatars()
                    requery=getattr(screen,"_history_requery",None)
                    if requery is not None:
                        requery(scope)
                if screen.watch_generation==generation:
                    run_on_ui_thread(check,500)
            except Exception as exc:
                screen.ui_failure("watch",exc)
        run_on_ui_thread(check,500)

    @_ui_component("render")
    def render(self,state):
        context=self.controller.account_context()
        if (state.get("account_revision")!=context[3]
                or state.get("account_state_known") is not context[2]
                or ("active" in state and (state["active"],tuple(state["eligible"]))!=context[:2])):
            self._discard_external_requests()
            self.reset_private()
            self.refresh()
            return
        self.state=state
        self.visible_scope=context
        self.history_results=None
        self.stats_box=None
        self.stats_controls=None
        if self.product_ui():
            self._render_minimal_product(state)
            return
        if QA_BUILD and MANUAL_QA and self.subpage=="qa_diagnostics":
            self.qa_diagnostics_page()
            return
        if state.get("storage_error"):
            self.shell(PLUGIN_NAME,self.tr("Хранилище недоступно","Storage unavailable"),False)
            self.text(self.body,self.tr("Данные не удалены. Проверьте ключ и совместимость SDK.","Data was not erased. Check the key and SDK compatibility."))
            self.text(self.body,self.tr("После устранения причины перезапустите плагин.","After resolving the cause, restart the plugin."),14,True)
            self.button(self.body,self.tr("Закрыть","Close"),lambda:self.java.finishFragment())
            self.qa_diagnostics_link()
            return
        if not state.get("account_available"):
            heading=self.tr("Нет активного аккаунта","No active account") if context[2] else self.tr("Состояние аккаунтов недоступно","Account state unavailable")
            self.shell(PLUGIN_NAME,heading,False)
            if state.get("capture_control"):
                self._restricted_capture_controls()
            if context[2] and state.get("local_cleanup_available"):
                self.text(self.body,self.tr("Локальные записи вышедших аккаунтов скрыты. Можно удалить их после системной аутентификации.","Logged-out account records are hidden. You can delete them after device authentication."),14,True)
                self.button(self.body,self.tr("Удалить всю локальную историю","Delete all local history"),
                    lambda:self.confirm(self.tr("Удалить локальную историю всех вышедших аккаунтов, включая избранное? Данные Telegram не изменяются.","Delete all logged-out accounts’ local history, including favorites? Telegram data is not changed."),
                        lambda:self.authenticate(False,cleanup=True)))
            self.qa_diagnostics_link()
            return
        if state.get("locked"):
            self.shell(PLUGIN_NAME,self.tr("Журнал заблокирован","Journal locked"),False)
            self._screen_privacy_notice(self.body)
            if state.get("capture_control"):
                self._restricted_capture_controls()
            self.button(self.body,self.tr("Разблокировать","Unlock"),lambda:self.authenticate(False))
            self.qa_diagnostics_link()
            return
        if self.pending_document:
            self.password_page()
            return
        # Ordinary refresh returns to the current tab (or detail). A
        # transient filter/confirmation/settings page cannot keep its old
        # navigation marker after its widgets and callbacks are replaced.
        self.subpage=None
        if self.detail_id:
            self.shell(self.tr("Уведомление","Notification"),tabs=False)
            self.request("detail",dict(self.scope(),id=self.detail_id),self.details)
        elif self.tab==2:
            self.statistics()
        elif self.tab==3:
            self.settings()
        else:
            self.history()
        # History and detail callbacks animate their own populated content.
        # Avoid nested animations on the same initial result.
        if self.history_results is None and not self.detail_id:
            self.animate_content(self.body,slide=True)

    def _render_minimal_product(self,state):
        if state.get("storage_error") or not state.get("account_available") or state.get("locked"):
            if state.get("storage_error"):
                title=self.tr("Хранилище недоступно","Storage unavailable")
            elif state.get("locked"):
                title=self.tr("Журнал заблокирован","Journal locked")
            else:
                title=self.tr("Нет активного аккаунта","No active account")
            self.shell(PLUGIN_NAME,tabs=False)
            self.text(self.body,title,16,True)
            self.button(self.body,self.tr("Повторить","Retry"),self.refresh)
            return
        self.filters.pop("category",None)  # discard legacy UI filters
        eligible=state.get("eligible",())
        if len(eligible)<=1 or self.filters.get("account") not in eligible:
            self.filters.pop("account",None)
        if self.detail_id:
            self.shell(self.tr("Уведомление","Notification"),tabs=False)
            self.request("detail",dict(self.scope(),id=self.detail_id),self.details)
        elif self.subpage=="settings":
            self.tab=3
            self.product_settings()
        elif self.subpage=="account_settings" and len(eligible)>1:
            self.tab=0
            self.product_account_settings()
        elif self.subpage=="statistics":
            self.tab=2
            self.statistics()
        elif self.subpage=="filters" and len(eligible)>1:
            self.tab=0
            self.product_account_settings()
        else:
            self.tab=0
            self.subpage=None
            self.product_history()

    def capture_notice(self,parent=None):
        parent=self.body if parent is None else parent
        if self.product_ui():
            message=self._product_capture_message()
            view=self.text(parent,message,12,True)
            view.setVisibility(0 if message else 8)
            self._capture_notice_view=(self.serial,self.body,view,message)
            return
        if self.state.get("protected_capacity"):
            self.text(parent,self.tr("Лимит занят защищённым избранным. Новые уведомления не сохраняются до освобождения места или увеличения лимита.",
                "Protected favorites fill the record limit. New notifications cannot be saved until space is freed or the limit is increased."),14,True)
        if self.state.get("diagnostics",{}).get("verifier_queue_full",0):
            self.text(parent,self.tr("Часть событий пропущена из-за переполнения очереди проверки.",
                "Some events were skipped because the verification queue was full."),14,True)
        if QA_BUILD:
            message=self._qa_capture_message()
            view=self.text(parent,message,13,True)
            self._capture_notice_view=(self.serial,self.body,view,message)
            self.qa_diagnostics_link()
        elif self.state.get("product_capture"):
            message=self._product_capture_message()
            view=self.text(parent,message,12,True)
            view.setPadding(self.dp(12),self.dp(4),self.dp(12),self.dp(4))
            self._capture_notice_view=(self.serial,self.body,view,message)
        elif self.state.get("capture_status")!="verified":
            self.text(parent,self.tr("Захват заблокирован: безопасная интеграция с публикацией уведомлений не подтверждена.","Capture blocked: safe notification publication integration is not verified."),14,True)
        elif not self.state["policy"]["recording"]:
            self.text(parent,self.tr("Запись остановлена. Сохранённая история доступна.","Recording is paused. Saved history remains available."),14,True)

    def _product_capture_message(self):
        if self.state.get("capture_status")=="storage_recovery_error":
            return self.tr("Ошибка записи. Повторим автоматически.","Storage write failed. Retrying automatically.")
        if self.state.get("storage_full") or self.state.get("capture_status")=="storage_full":
            return self.tr("Хранилище заполнено","Storage full")
        status=self.state.get("capture_status")
        recording=self.state.get("policy",{}).get("recording")
        if not recording:
            return self.tr("Запись недоступна","Recording unavailable")
        if status=="active_capture_running":
            return ""
        if status in ("blocked_capture_worker","active_capture_ready"):
            return self.tr("Запуск записи…","Starting recording…")
        if status=="active_capture_retry":
            return self.tr("Ожидание службы уведомлений","Waiting for notification service")
        if status=="active_query_retry":
            return self.tr("Не удаётся получить уведомления. Повторим автоматически.","Cannot read notifications. Retrying automatically.")
        return self.tr("Запись недоступна","Recording unavailable")

    def _qa_capture_message(self):
        status=self.state.get("capture_status")
        if status in ("experimental_capture_ready","experimental_capture_binding"):
            message=self.tr("QA · Тестовая пара, только REWIND_QA_.","QA · Test pair, REWIND_QA_ only.")
            if not self.state.get("policy",{}).get("recording"):
                message=self.tr("Запись выкл. · ","Capture disabled. ")+message
            elif status=="experimental_capture_ready":
                message=self.tr("QA · Запуск ожидается. Уведомления не принимаются.","QA · Start pending. No notifications accepted.")
        elif status=="manual_unbound":
            message=self.tr("QA · Нет тестовой пары. Запись выкл.","QA · No test pair. Capture disabled.")
        elif status=="manual_account_blocked":
            message=self.tr("QA · Аккаунты не изолированы. Запись выкл.","QA · Accounts not isolated. Capture disabled.")
        elif status=="blocked_capture_worker":
            message=self.tr("QA · Ожидание завершения предыдущей проверки. Уведомления не принимаются.","QA · Waiting for the previous verifier to exit. No notifications accepted.")
        else:
            message=self.tr("QA · Захват недоступен. Проверьте SDK и отчёт.","QA · Capture unavailable. Check SDK and report.")
        return message

    def _recording_control(self):
        policy=self.state["policy"]
        value=policy["recording"]
        if self.product_ui():
            can_start=self.state.get("capture_available",self.state.get("capture_status") in
                                     ("active_capture_ready","active_capture_running","active_capture_retry","storage_full"))
            return value,bool(value or can_start)
        can_start=(self.state.get("capture_available",self.state["capture_status"]=="verified") and policy["consent"]
                   and self.state.get("capture_selection_available",bool(set(policy["accounts"]).intersection(self.state["eligible"]))))
        return value, bool(value or can_start)

    def _sync_capture_presentation(self,context):
        # A detached shell (loading, filter, backup, fallback confirmation...)
        # owns no status label. Never refresh or invalidate its callbacks.
        binding=getattr(self,"_capture_notice_view",None)
        if (binding is None or self.visible_scope!=context or not self.state.get("policy")
                or binding[:2]!=(self.serial,self.body)
                or not binding[2].isAttachedToWindow()):
            return
        snapshot=self.controller.capture_presentation(context)
        if snapshot is None:
            return
        status,available,recording,selected=snapshot
        self.state.update(capture_status=status,capture_available=available,
                          capture_selection_available=selected)
        self.state["policy"]["recording"]=recording
        if self.product_ui():
            self.state["storage_full"]=status=="storage_full"
        message=self._qa_capture_message() if QA_BUILD else self._product_capture_message()
        if message!=binding[3]:
            binding[2].setText(message)
            if self.product_ui():
                binding[2].setVisibility(0 if message else 8)
            self._capture_notice_view=(*binding[:3],message)
        row=getattr(self,"_capture_recording_row",None)
        if (row is not None and row[:2]==binding[:2] and row[2].isAttachedToWindow()
                and row[3]!=self._recording_control()):
            # Only replace the recording row, with its own immutable action
            # callbacks; all other controls and active requests stay intact.
            self._render_recording_control(row[2])
            self.animate_content(row[2])

    def _render_recording_control(self,parent):
        control=self._recording_control()
        # A capture-status change replaces this one row, not the page.
        # Drop its previous registered widgets so a long-running watcher
        # cannot accumulate detached controls.
        previous_ids=getattr(self,"_recording_control_ids",set())
        self._settings_controls=[entry for entry in getattr(self,"_settings_controls",[])
                                 if id(entry[1]) not in previous_ids]
        start=len(self._settings_controls)
        parent.removeAllViews()
        previous=self.settings_group
        try:
            self.settings_group=parent
            title=self.tr("Запись уведомлений","Record notifications") if self.product_ui() else self.tr("Запись","Recording")
            self.switch(title,control[0],self.set_recording,enabled=control[1],
                        account_independent=bool(self.state.get("product_capture") and control[0]))
        finally:
            self.settings_group=previous
        self._recording_control_ids={id(view) for _,view in self._settings_controls[start:]}
        self._capture_recording_row=(self.serial,self.body,parent,control)

    def _restricted_capture_controls(self):
        control=self.state["capture_control"]
        self.text(self.body,self.tr(
            "История недоступна, но запись можно остановить независимо от аккаунта.",
            "History is unavailable, but recording can be stopped independently of the account."),14,True)
        if control["pending"]:
            self.text(self.body,self.tr("Сохранение отключено. Изменение настроек ожидает записи.",
                "Capture is paused. Settings change is pending persistence."),14,True)
        else:
            self.text(self.body,self.tr("Настройка записи: ","Recording setting: ")+
                (self.tr("Вкл.","On") if control["recording"] else self.tr("Выкл.","Off")),14,True)
            if control["recording"] and self.state.get("capture_status")!="active_capture_running":
                self.text(self.body,self.tr("Наблюдатель ещё не работает.","Observer is not running yet."),14,True)
        self.text(self.body,self.tr("Согласие: ","Consent: ")+
            (self.tr("Разрешено","Granted") if control["consent"] else self.tr("Отозвано","Revoked")),14,True)
        self.button(self.body,self.tr("Остановить запись","Stop recording"),
                    lambda:self._revoke_product_capture(False),enabled=control["recording"],account_independent=True)
        self.button(self.body,self.tr("Отозвать согласие","Revoke consent"),
                    lambda:self._revoke_product_capture(True),enabled=control["consent"],account_independent=True)

    def _revoke_product_capture(self,revoke_consent):
        # A reduction of permissions is safe even if account_context has
        # changed since the widget was rendered. Return no private data.
        serial=self.serial
        patch={"recording":False}
        if revoke_consent:
            patch["consent"]=False
        def result(reply):
            if not self.alive or not self.visible or serial!=self.serial:
                return
            if not reply.get("ok"):
                self.say(self.tr("Запись приостановлена; сохранение настроек: ",
                                 "Recording paused; settings persistence: ")+reply.get("error","operation_failed"))
            self.refresh()
        self.controller.request("settings",{"patch":patch},result)

    def set_consent(self,value):
        if not value and self.state.get("product_capture"):
            self._revoke_product_capture(True)
            return
        policy=self.state["policy"]
        accounts=policy["accounts"] or ([self.state["active"]] if value else [])
        patch={"consent":value,"recording":False,"accounts":accounts}
        if value and self.state.get("product_capture"):
            patch["accounts"]=sorted(set(accounts)|{UNKNOWN_ACCOUNT})
            patch["categories"]=sorted(set(policy["categories"])|{"unknown"})
        self.patch(patch)

    def set_recording(self,value):
        if self.product_ui():
            if not value:
                self._revoke_product_capture(False)
            elif self._recording_control()[1]:
                self.patch({"recording":True})
            return
        if not value and self.state.get("product_capture"):
            self._revoke_product_capture(False)
            return
        policy=self.state["policy"]
        if value and (not policy["consent"] or not self.state.get("capture_available",self.state.get("capture_status")=="verified")
                      or not self.state.get("capture_selection_available",bool(set(policy["accounts"]).intersection(self.state["eligible"])))):
            return
        self.patch({"recording":value})

    def consent_panel(self,parent=None):
        parent=self.body if parent is None else parent
        policy=self.state["policy"]
        if policy["consent"] or self.consent_dismissed:
            return
        if self.state.get("product_capture"):
            self.text(parent,self.tr(
                "Сохраняются стандартные заголовки и тексты активных уведомлений exteraGram на разблокированном устройстве. Аккаунт может быть неизвестен; такие записи всех аккаунтов находятся в общем локальном зашифрованном журнале.",
                "Standard titles and texts of active exteraGram notifications are saved while the device is unlocked. Account identity may be unknown; unattributed records from all accounts share a local encrypted journal."),14)
        else:
            self.text(parent,self.tr(
                "Разрешённые опубликованные уведомления хранятся на устройстве в зашифрованном виде. Секретные, защищённые и скрытые исключены.",
                "Permitted published notifications are encrypted on this device. Secret, protected and hidden notifications are excluded."),14)
        days=policy["retention_days"]
        retention=self.tr("бессрочно","unlimited") if days is None else str(days)+self.tr(" дней"," days")
        self.text(parent,self.tr("Срок: ","Retention: ")+retention+" · "+self.tr("Лимит записей: ","Record limit: ")+str(policy["limit"]),14,True)
        self.text(parent,self.tr("Согласие не включает запись. Его можно отозвать в настройках.","Consent does not enable recording. Revoke it in Settings."),14,True)
        self._screen_privacy_notice(parent)
        self.button(parent,self.tr("Разрешить хранение","Allow storage"),lambda:self.set_consent(True))
        def decline():
            self.consent_dismissed=True
            self.refresh()
        self.button(parent,self.tr("Не сейчас","Not now"),decline)

    @_ui_component("history")
    def history(self):
        if self.product_ui():
            self.product_history()
            return
        if not self.state["policy"]["consent"] and not self.consent_dismissed:
            self.shell(self.tr("Хранение уведомлений","Notification storage"),tabs=False)
            self.capture_notice()
            self.consent_panel()
            return
        self.shell(self.tr("Избранное","Favorites") if self.tab==1 else self.tr("История","History"))
        product=self.product_ui()
        if not product:
            self.capture_notice()
        search_parent=self.row(self.body) if product else self.body
        if product:
            search_parent.setGravity(Gravity.CENTER_VERTICAL)
        search=self.field(search_parent,self.tr("Поиск","Search") if product else
                          self.tr("Поиск уведомлений","Search notifications"),self.filters.get("search",""))
        self.rounded(search)
        search.setPadding(self.dp(14),self.dp(10),self.dp(14),self.dp(10))
        self.search_icon(search)
        def action_with_search(action):
            def invoke():
                self.sync_search(str(search.getText()))
                action()
            return invoke
        if product:
            search.setLayoutParams(LinearLayout.LayoutParams(0,-2,1.0))
            count=self.active_filter_count()
            label=self.tr("Фильтры","Filters")+(" · "+str(count) if count else "")
            control=self.button(search_parent,label,action_with_search(self.filter_page))
            control.setLayoutParams(LinearLayout.LayoutParams(-2,-2))
            control.setSelected(bool(count))
            if count:
                self.emphasize(control)
        else:
            items=[]
            categories=(None,"personal","group","channel","service")
            if self.state.get("product_capture"):
                categories+=("unknown",)
            for key in categories:
                name=self.tr("Все","All") if key is None else self.tr(*CATEGORY[key])
                items.append((name,action_with_search(lambda k=key:self.change_filter("category",k)),self.filters.get("category")==key))
            items.append((self.tr("Фильтры","Filters"),action_with_search(self.filter_page),False))
            self.chip_strip(self.body,items)
        self.history_results=self.column()
        self.body.addView(self.history_results,LinearLayout.LayoutParams(-1,-2))
        self.observe_search(search,self.history_results)

    def product_history(self):
        self.shell(PLUGIN_NAME,tabs=False)
        native=self._product_actionbar_menu("history")
        if native:
            search=self._product_search
        else:
            search=self.field(self.body,self.tr("Поиск","Search"),self.filters.get("search",""))
            self._product_search=search
            self.rounded(search)
            self.search_icon(search)
            def open_settings():
                self.sync_search(str(search.getText()))
                self._product_open("settings")
            self.button(self.body,self.tr("Настройки","Settings"),open_settings)
        accounts=self.state.get("eligible",())
        if len(accounts)>1:
            controls=self.row(self.body)
            controls.setGravity(Gravity.CENTER_VERTICAL)
            account=self.filters.get("account")
            label=self.account_display(account).splitlines()[0] if account in accounts else self.tr("Все аккаунты","All accounts")
            def open_accounts():
                self.sync_search(str(search.getText()))
                self._product_open("account_settings")
            self.button(controls,label,open_accounts,True)
        self.capture_notice(self.body)
        self.history_results=self.column()
        self.body.addView(self.history_results,LinearLayout.LayoutParams(-1,-2))
        self.observe_search(search,self.history_results)

    def active_filter_count(self):
        keys=("category","kind","dialog","start_ms","end_ms","viewed","account")
        if self.tab!=1:
            keys+=("favorite",)
        return (sum(self.filters.get(key) is not None and self.filters.get(key)!="" for key in keys)
                + int(self.filters.get("sort","newest")!="newest")
                + int(bool(self.filters.get("all_accounts")) and not self.filters.get("account")))

    def reset_nonsearch_filters(self):
        search=self.filters.get("search","")
        self.filters={"search":search} if search else {}
        self.offset=self.scroll_y=0
        self.subpage=None
        self.selected.clear()
        self.refresh()

    def search_icon(self,field):
        try:
            resources=self.context.getResources()
            resource=resources.getIdentifier("msg_search","drawable",str(self.context.getPackageName()))
            if not resource:
                resource=resources.getIdentifier("ic_menu_search","drawable","android")
            if not resource:
                raise RuntimeError("icon_unavailable")
            drawable=resources.getDrawable(resource,self.context.getTheme()).mutate()
            drawable.setTint(self.color("key_windowBackgroundWhiteGrayText"))
            drawable.setBounds(0,0,self.dp(20),self.dp(20))
            field.setCompoundDrawables(drawable,None,None,None)
            field.setCompoundDrawablePadding(self.dp(8))
        except Exception as exc:
            self.ui_stage("search","skipped",exc)
            field.setHint("⌕  "+(self.tr("Поиск","Search") if self.product_ui() else
                                 self.tr("Поиск уведомлений","Search notifications")))

    def sync_search(self,value):
        if value==self.filters.get("search",""):
            return
        self.offset=self.scroll_y=0
        self.selected.clear()
        if value:
            self.filters["search"]=value
        else:
            self.filters.pop("search",None)

    @_ui_component("search")
    def observe_search(self,field,results):
        # The SDK exposes delayed UI-thread dispatch but no guaranteed
        # TextWatcher bridge. Sample only the visible search field. Unlike
        # rebuilding the shell, this preserves keyboard focus and selection.
        serial,tab=self.serial,self.tab
        screen_ref=weakref.ref(self)
        observed=str(field.getText())
        sent=None
        generation=0
        changed_at=time.monotonic()-0.35
        revision=None
        inflight=False
        native_watcher=False
        actionbar_field=getattr(self,"_product_search",None) is field

        def current(screen):
            return (screen is not None and screen.alive and screen.visible
                    and screen.serial==serial and screen.tab==tab
                    and screen.subpage is None and screen.detail_id is None
                    and screen.history_results is results
                    and (not actionbar_field or screen._product_search is field))

        def advance():
            nonlocal observed,sent,changed_at,generation,inflight
            screen=screen_ref()
            if not current(screen):
                return
            value=str(field.getText())
            now=time.monotonic()
            if value!=observed:
                observed=value
                changed_at=now
                sent=None
                generation+=1
                inflight=False
                # Clear previous decrypted results immediately on observation.
                screen.controller.cancel_queries()
                screen.sync_search(value)
                screen._stop_history_row_motion()
                screen._invalidate_history_avatars()
                screen._history_cache=None
                screen._history_data=None
                screen.stop_motion(results)
                results.removeAllViews()
                screen.text(results,screen.tr("Поиск…","Searching…"),14,True)
            if observed!=sent and now-changed_at>=0.30:
                sent=observed
                issue(screen)
            if not native_watcher:
                run_on_ui_thread(tick,100)
            elif observed!=sent:
                expected_generation=generation
                def debounce():
                    if generation==expected_generation:
                        tick()
                run_on_ui_thread(debounce,max(1,int((0.31-(now-changed_at))*1000)))

        def at_top(screen):
            # Inserting rows above the visible viewport moves every old
            # notification. Defer automatic updates while reading older rows.
            return screen.scroll.getScrollY() <= screen.dp(8)

        def issue(screen,live=False):
            nonlocal revision,inflight
            expected=observed
            expected_generation=generation
            def valid():
                return (current(screen) and generation==expected_generation
                        and observed==expected and str(field.getText())==expected
                        and (not live or (at_top(screen) and not screen.selected)))
            def finished():
                nonlocal inflight,revision
                if generation==expected_generation:
                    inflight=False
                    if valid():
                        revision=requested_revision
            if len(expected.encode("utf-8",errors="replace"))>4096:
                results.removeAllViews()
                screen.text(results,screen.tr("Слишком длинный запрос","Search text is too long"),14,True)
                return
            revision_fn=getattr(screen.controller,"history_revision",None)
            requested_revision=revision_fn(screen.visible_scope) if screen.product_ui() and revision_fn else None
            inflight=True
            def retry():
                nonlocal generation
                # Retry belongs to the same visible search and page. Do not
                # let repeated taps supersede an already pending query.
                if inflight or not valid():
                    return
                generation+=1
                issue(screen)
            screen.query_history(expected,results,valid,finished,retry=retry,live=live)

        def requery(context,force=False):
            nonlocal generation,inflight
            screen=screen_ref()
            if (not current(screen) or observed!=sent
                    or str(field.getText())!=observed or screen.visible_scope!=context):
                return False
            if force:
                generation+=1
                inflight=False
                screen.controller.cancel_queries()
                issue(screen)
                return True
            if (inflight or screen.offset or screen.selected or screen.tab!=0 or not at_top(screen)
                    or len(observed.encode("utf-8",errors="replace"))>4096):
                return False
            revision_fn=getattr(screen.controller,"history_revision",None)
            if revision_fn is not None:
                latest=revision_fn(context)
                if latest is not None and latest!=revision:
                    issue(screen,live=True)

        if self.product_ui():
            self._history_requery=requery

        def tick():
            screen=screen_ref()
            if not current(screen):
                return
            try:
                advance()
            except Exception as exc:
                screen.ui_failure("search",exc)

        if self.product_ui():
            try:
                from android.text import TextWatcher
                from java import dynamic_proxy
                class Watcher(dynamic_proxy(TextWatcher)):
                    def beforeTextChanged(self,text,start,count,after):
                        pass
                    def onTextChanged(self,text,start,before,count):
                        tick()
                    def afterTextChanged(self,text):
                        pass
                field.addTextChangedListener(Watcher())
                native_watcher=True
            except Exception:
                # The exact bridge may reject the interface; use the bounded
                # visible-field sampler without changing search semantics.
                pass
        # The first observation belongs to the synchronous render boundary.
        advance()

    def query_history(self,search,results,valid,finished=lambda:None,*,retry=None,live=False):
        if not valid():
            return
        if self.product_ui():
            params=dict(self.scope(),offset=self.offset,limit=50,search=search)
        else:
            params=dict(self.filters,offset=self.offset,limit=50,search=search)
        if not self.product_ui() and self.tab==1:
            params["favorite"]=True
        started=time.monotonic()
        def rendered(data):
            finished()
            if not valid():
                return
            if self.product_ui() and self.offset and self.offset>=data["total"]:
                # Retention/deletion may have removed the last page while
                # this request was pending. Requery the actual last page.
                requery=getattr(self,"_history_requery",None)
                if requery is not None:
                    self.offset=max(0,(data["total"]-1)//50*50)
                    self.scroll_y=0
                    self._stop_history_row_motion()
                    self._invalidate_history_avatars()
                    self._history_cache=None
                    self._history_data=None
                    self.stop_motion(results)
                    results.removeAllViews()
                    self.text(results,self.tr("Загрузка…","Loading…"),14,True)
                    self.scroll.scrollTo(0,0)
                    if requery(self.visible_scope,True):
                        return
            if not self.product_ui():
                self.stop_motion(results)
                results.removeAllViews()
            self.render_rows(data)
            if QA_BUILD and MANUAL_QA:
                self.controller.qa_measure("query_request_to_widgets_ms",started)
        def failed(code):
            finished()
            if valid():
                if live and code=="queue_full" and getattr(self,"_history_data",None) is not None:
                    # A transient full queue must not clear a confirmed
                    # page. Other errors use the normal fail-closed page.
                    self.say(self.tr("Не удалось обновить историю","Could not refresh history"))
                    return
                self._stop_history_row_motion()
                self._invalidate_history_avatars()
                self._history_cache=None
                self._history_data=None
                self.stop_motion(results)
                results.removeAllViews()
                self.text(results,self.tr("Не удалось загрузить записи","Could not load records"),14,True)
                self.button(results,self.tr("Повторить","Retry"),retry or (lambda:self.query_history(search,results,valid)))
        self.request("query",params,rendered,failed)

    def selection_bar(self,parent):
        if self.selected:
            self.text(parent,self.tr("Выбрано: ","Selected: ")+str(len(self.selected)),14)
            bar=self.row(parent)
            add=self.button(bar,"★ +",lambda:self.mass("favorite",True),True)
            remove=self.button(bar,"★ −",lambda:self.mass("favorite",False),True)
            if self.product_ui():
                add.setContentDescription(self.tr("Добавить в избранное","Add to favorites"))
                remove.setContentDescription(self.tr("Убрать из избранного","Remove from favorites"))
            self.button(bar,self.tr("Удалить","Delete"),lambda:self.confirm(self.tr("Удалить выбранные записи?","Delete selected records?"),lambda:self.mass("delete")),True)

    def change_filter(self,key,value):
        if value is None:
            self.filters.pop(key,None)
        else:
            self.filters[key]=value
        self.offset=self.scroll_y=0
        self.selected.clear()
        self.refresh()

    @_ui_component("history")
    def render_rows(self,data):
        parent=getattr(self,"history_results",None)
        if parent is None:
            parent=self.body
        if self.product_ui():
            self._render_product_rows(parent,data)
        else:
            if getattr(self,"selected",None):
                self.selection_bar(parent)
            self.text(parent,self.tr("Записей: ","Records: ")+str(data["total"]),13,True)
            day=None
            for row in data["rows"]:
                dt=datetime.fromtimestamp(row["published_ms"]/1000)
                if dt.date()!=day:
                    day=dt.date()
                    self.heading(parent,self._day_label(day))
                card=self.surface(parent,gray=True)
                self._history_card(card,row,dt,False)
            self._history_tail(parent,data,False)
        self._restore_history_scroll()

    def _day_label(self,day):
        today=datetime.now().date()
        return (self.tr("Сегодня","Today") if day==today else
                self.tr("Вчера","Yesterday") if day==today-timedelta(days=1) else day.strftime("%d.%m.%Y"))

    def _clear_history_cache(self):
        self._stop_history_row_motion()
        self._history_cache=None
        self._history_data=None
        self._history_requery=None
        self._product_stats_cache=None
        self._cancel_chart_motion()
        self._chart_entries=[]
        self._chart_values={}
        self._chart_from={}
        self._stats_avatar_token=None
        self._invalidate_history_avatars()

    def _stop_history_row_motion(self):
        previous=getattr(self,"_history_cache",None)
        if previous is not None:
            for _,view in previous[1].values():
                self.stop_motion(view)

    def _history_row_height(self,key,view):
        try:
            return max(0,int(view.getHeight()))
        except Exception:
            # Older bridges/test doubles may not expose measured geometry.
            return self.dp(64 if key[0]=="row" else 28)

    def _render_product_rows(self,parent,data):
        """Reconcile at most 50 records; keep unchanged native views attached."""
        old=getattr(self,"_history_cache",None)
        previous=old[1] if old is not None and old[0] is parent else {}
        # Keep requests only for rows that survive this reconciliation.
        # Release obsolete owners before allocating any of the next 50 rows.
        signatures={("row",r["id"]):(r,self.state["options"]["hide_text"]) for r in data["rows"]}
        self._avatar_history_owners={id(entry[1]) for key,entry in previous.items()
                                     if key in signatures and entry[0]==signatures[key]}
        self._prune_avatars()
        if not previous:
            parent.removeAllViews()
        nodes={}
        def node(key,signature,create):
            entry=previous.get(key)
            if entry is None or entry[0]!=signature:
                view=self.column()
                create(view)
                entry=(signature,view)
            nodes[key]=entry
        # Product has no favorite, viewed or selection state.
        day=None
        occurrences={}
        for row in data["rows"]:
            dt=datetime.fromtimestamp(row["published_ms"]/1000)
            if dt.date()!=day:
                day=dt.date()
                occurrences[day]=occurrences.get(day,0)+1
                label=self._day_label(day)
                node(("day",day,occurrences[day]),label,lambda v,label=label:self.heading(v,label))
            def create(v,r=row,stamp=dt):
                card=self.column()
                card.setFocusable(True)
                card.setMinimumHeight(self.dp(64))
                v.addView(card,LinearLayout.LayoutParams(-1,-2))
                self._avatar_history_owners.add(id(v))
                self._history_card(card,r,stamp,True,avatar_owner=v)
                self.row_divider(v,on_white=True)
            signature=(row,self.state["options"]["hide_text"])
            node(("row",row["id"]),signature,create)
        if not data["rows"] or self.offset or self.offset+50<data["total"]:
            signature=(data["total"],not data["rows"],self.offset,dict(self.filters),self.tab)
            node(("tail",),signature,lambda v:self._history_tail(v,data,True))
        # Remove obsolete or changed rows first, then insert only missing views
        # and move only genuinely reordered views. No full layout rebuild.
        order=[]
        removed_height=0
        displacement={}
        for key,entry in previous.items():
            if nodes.get(key) is not entry:
                if key not in nodes and key[0] in ("row","day"):
                    removed_height+=self._history_row_height(key,entry[1])
                self.stop_motion(entry[1])
                parent.removeView(entry[1])
            else:
                if removed_height and key[0]=="row":
                    displacement[key]=min(removed_height,self.dp(160))
                order.append(key)
        moved=0
        inserted_before=False
        for index,(key,entry) in enumerate(nodes.items()):
            if index<len(order) and order[index]==key:
                if not inserted_before and key in displacement and moved<8:
                    self.animate_content(entry[1],duration=240,from_y=displacement[key])
                    moved+=1
                continue
            if key in order:
                parent.removeView(entry[1])
                order.remove(key)
            # Once a new/reordered item enters the prefix, its actual geometry
            # is unknown until layout; do not guess displacement for later rows.
            inserted_before=True
            parent.addView(entry[1],index,LinearLayout.LayoutParams(-1,-2))
            order.insert(index,key)
            if previous and key[0]=="row":
                self.animate_content(entry[1],slide=True,duration=220)
        self._history_cache=(parent,nodes)
        self._history_data=data
        if not previous:
            self.animate_content(parent,slide=True,duration=240)

    def _history_card(self,card,row,dt,product,*,avatar_owner=None):
        fallback=self.tr("Уведомление","Notification") if product else self.tr("Источник","Source")
        title=row["title"] or fallback
        if not product:
            title=("✓ " if row["id"] in self.selected else "")+("★ " if row["favorite"] else "")+("● " if not row["viewed"] else "")+title
        card_row=self.row(card)
        card_row.setPadding(self.dp(8) if product else self.dp(4),self.dp(6) if product else self.dp(4),self.dp(4),self.dp(6) if product else self.dp(4))
        card_row.setGravity(Gravity.TOP if product and hasattr(Gravity,"TOP") else Gravity.CENTER_VERTICAL)
        if product:
            self.product_avatar(card_row,row,40,owner=avatar_owner)
        else:
            avatar=self.label((row["title"].strip()[:1] or "•").upper(),20,accent=True)
            avatar.setGravity(Gravity.CENTER)
            avatar_size=self.dp(48)
            avatar.setMinHeight(avatar_size)
            avatar.setImportantForAccessibility(2)
            avatar_shape=GradientDrawable()
            avatar_shape.setColor(self.color("key_windowBackgroundWhite"))
            avatar_shape.setCornerRadius(self.dp(24))
            avatar.setBackground(avatar_shape)
            card_row.addView(avatar,LinearLayout.LayoutParams(avatar_size,avatar_size))
        names=self.column()
        card_row.addView(names,LinearLayout.LayoutParams(0,-2,1.0))
        header=self.row(names)
        title_view=self.label(title,16)
        self.emphasize(title_view)
        if product:
            title_view.setPadding(self.dp(10),self.dp(2),self.dp(2),self.dp(2))
            title_view.setMaxLines(1)
            try:
                from android.text import TextUtils
                title_view.setEllipsize(TextUtils.TruncateAt.END)
            except Exception:
                pass
        header.addView(title_view,LinearLayout.LayoutParams(0,-2,1.0))
        if row["sender"] and (not product or row["sender"]!=row["title"]):
            sender=self.text(names,row["sender"],13,True)
            if product:
                sender.setPadding(self.dp(10),0,self.dp(4),self.dp(2))
                sender.setMaxLines(1)
                try:
                    from android.text import TextUtils
                    sender.setEllipsize(TextUtils.TruncateAt.END)
                except Exception:
                    pass
        if row["account"]==UNKNOWN_ACCOUNT and not product:
            self.text(names,self.account_label(UNKNOWN_ACCOUNT),12,True)
        stamp=self.label(dt.strftime("%H:%M"),12,muted=True)
        if product:
            stamp.setPadding(self.dp(4),self.dp(3),self.dp(4),0)
        header.addView(stamp,LinearLayout.LayoutParams(-2,-2))
        preview=self.text(names,self.tr("Текст скрыт","Text hidden") if self.state["options"]["hide_text"] else row["text"][:1500] or self.tr("Без текста","No text"),15)
        preview.setMaxLines(2 if product else 5)
        if product:
            preview.setPadding(self.dp(10),self.dp(2),self.dp(4),self.dp(2))
            try:
                from android.text import TextUtils
                preview.setEllipsize(TextUtils.TruncateAt.END)
            except Exception:
                pass
            # Known event types remain useful when there is no body;
            # normal messages need no repetitive category/type badges.
            if (not self.state["options"]["hide_text"] and not row["text"]
                    and row.get("kind") in KIND and row["kind"] not in ("unknown","message")):
                preview.setText(self.tr(*KIND[row["kind"]]))
        else:
            footer=self.row(names)
            type_label=self.label(self.tr(*KIND[row["kind"]])+" · "+self.tr(*CATEGORY[row["category"]]),12,muted=True)
            self.rounded(type_label,False)
            footer.addView(type_label,LinearLayout.LayoutParams(-2,-2))
            arrow=self.label("›",22,muted=True)
            arrow.setPadding(0,0,0,0)
            arrow.setImportantForAccessibility(2)
            card_row.addView(arrow,LinearLayout.LayoutParams(self.dp(18),-2))
        open_card=self.guarded_action(card,lambda r=row:self.select_or_open(r))
        card.setOnClickListener(OnClickListener(lambda _,fn=open_card:fn()))
        if not product:
            select_card=self.guarded_action(card,lambda r=row:self.toggle(r))
            card.setOnLongClickListener(OnLongClickListener(lambda _,fn=select_card:fn()))
        self.ripple(card,0 if product else 16)

    def _avatar_image(self,bitmap,size):
        try:
            from android.widget import ImageView
            image=ImageView(self.context)
            image.setImageBitmap(bitmap)
        except Exception:
            return None
        # A bridge may not expose optional styling APIs. The actual photo
        # must still appear rather than being replaced with initials.
        try:
            image.setImportantForAccessibility(2)
            image.setScaleType(ImageView.ScaleType.CENTER_CROP)
            shape=GradientDrawable()
            shape.setColor(-1)
            shape.setCornerRadius(self.dp(size/2))
            image.setBackground(shape)
            image.setClipToOutline(True)
        except Exception:
            pass
        return image

    def product_avatar(self,parent,row,size,*,owner=None):
        # Only the bounded image of this exact published notification; no
        # name-based photo lookup or network access. Decode off the UI thread.
        title=(row.get("title") or "").strip()
        initials="".join(word[0] for word in title.split()[:2]).upper() or "?"
        import hashlib
        colors=(0xff315f8a,0xff376e5a,0xff785485,0xff9a513d,0xff4c619e,0xff80612c)
        value=colors[hashlib.sha256(title.encode("utf-8",errors="replace")).digest()[0]%len(colors)]-2**32
        params=LinearLayout.LayoutParams(self.dp(size),self.dp(size))
        encoded=row.get("avatar_png")
        key=None
        if isinstance(encoded,str) and 0<len(encoded)<=32768:
            key=hashlib.sha256(encoded.encode("utf-8",errors="replace")).digest()
            cache=getattr(self,"_product_avatar_cache",None)
            if cache is not None and key in cache:
                cache.move_to_end(key)
                image=self._avatar_image(cache[key],size) if cache[key] is not None else None
                if image is not None:
                    parent.addView(image,params)
                    return
                key=None
        avatar=self.label(initials,16)
        avatar.setTextColor(_readable_color(-1,(value,),4.5))
        avatar.setGravity(Gravity.CENTER)
        avatar.setPadding(0,0,0,0)
        avatar.setImportantForAccessibility(2)
        shape=GradientDrawable()
        shape.setColor(value)
        shape.setCornerRadius(self.dp(size/2))
        avatar.setBackground(shape)
        if key is None:
            parent.addView(avatar,params)
            return
        slot=self.column()
        parent.addView(slot,params)
        slot.addView(avatar,LinearLayout.LayoutParams(-1,-1))
        self._queue_avatar(key,encoded,slot,size,owner=owner)

    def _invalidate_history_avatars(self):
        self._avatar_history_owners=set()
        self._prune_avatars()

    def _avatar_request_current(self,request,scope):
        serial,expected,owner,slot,size=request
        return (self.alive and self.visible and self.serial==serial
                and self.visible_scope==expected==scope
                and (owner is None or owner is getattr(self,"_stats_avatar_token",None)
                     or id(owner) in getattr(self,"_avatar_history_owners",())))

    def _prune_avatars(self):
        pending=getattr(self,"_product_avatar_pending",None)
        if not pending:
            return
        try:
            scope=self.controller.account_context()
        except Exception:
            pending.clear()
            return
        for key,job in list(pending.items()):
            job[1][:]=[r for r in job[1] if self._avatar_request_current(r,scope)]
            if not job[1]:
                del pending[key]

    def _queue_avatar(self,key,encoded,slot,size,*,owner=None):
        from concurrent.futures import ThreadPoolExecutor
        if getattr(self,"_product_avatar_executor",None) is None:
            self._product_avatar_executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix="Rewind avatar")
            self._product_avatar_pending={}
            self._product_avatar_active=None
        self._prune_avatars()
        pending=self._product_avatar_pending
        if key not in pending:
            # One rendered page owns at most 50 image slots. Obsolete page
            # owners have already been pruned, including the active decode.
            if len(pending)>=50:
                return
            pending[key]=[encoded,[],0]
        if len(pending[key][1])<50:
            pending[key][1].append((self.serial,self.visible_scope,owner,slot,size))
        self._pump_avatars()

    def _pump_avatars(self):
        """One running decode, no executor backlog; all waiting slots are UI-owned.

        Navigation drops obsolete requests without waiting for the worker. A
        completed stale job cannot evict current images or paint old widgets.
        The existing account watcher also pumps completed futures if posting
        their completion to the UI failed, and retries transient submit errors.
        """
        executor=getattr(self,"_product_avatar_executor",None)
        if executor is None or not self.alive or not self.visible:
            return
        self._prune_avatars()
        pending=self._product_avatar_pending
        active=getattr(self,"_product_avatar_active",None)
        if active is not None:
            key,future=active
            if not future.done():
                return
            self._product_avatar_active=None
            job=pending.get(key)
            if job is not None:
                try:
                    bitmap=future.result()
                except Exception:
                    # An exceptional future is not evidence that the image
                    # itself is invalid. Retry current ownership at most once.
                    if job[2]>=2:
                        pending.pop(key,None)
                else:
                    pending.pop(key,None)
                    from collections import OrderedDict
                    cache=getattr(self,"_product_avatar_cache",None)
                    if cache is None:
                        cache=self._product_avatar_cache=OrderedDict()
                    cache[key]=bitmap
                    cache.move_to_end(key)
                    if len(cache)>48:
                        cache.popitem(last=False)
                    try:
                        scope=self.controller.account_context()
                    except Exception:
                        scope=None
                    if bitmap is not None:
                        for request in job[1]:
                            if not self._avatar_request_current(request,scope):
                                continue
                            try:
                                _,_,_,slot,size=request
                                image=self._avatar_image(bitmap,size)
                                if image is not None:
                                    slot.removeAllViews()
                                    slot.addView(image,LinearLayout.LayoutParams(-1,-1))
                            except Exception:
                                pass
        if not pending:
            return
        key=next(iter(pending))
        job=pending[key]
        job[2]+=1
        try:
            future=executor.submit(self._product_avatar_bitmap,job[0])
        except Exception:
            if job[2]>=2:
                pending.pop(key,None)
            return
        self._product_avatar_active=(key,future)
        ref=weakref.ref(self)
        def done(completed):
            def deliver():
                screen=ref()
                if (screen is not None
                        and getattr(screen,"_product_avatar_executor",None) is executor
                        and getattr(screen,"_product_avatar_active",None)==(key,completed)):
                    screen._pump_avatars()
            try:
                run_on_ui_thread(deliver,16)
            except Exception:
                # The UI's existing watcher will observe the done future.
                pass
        future.add_done_callback(done)

    @staticmethod
    def _product_avatar_bitmap(value):
        if not isinstance(value,str) or not value or len(value)>32768:
            return None
        import base64
        try:
            raw=base64.b64decode(value,validate=True)
            if (len(raw)>=33 and raw[:8]==b"\x89PNG\r\n\x1a\n" and raw[8:16]==b"\x00\x00\x00\rIHDR"
                    and 1<=int.from_bytes(raw[16:20],"big")<=64
                    and 1<=int.from_bytes(raw[20:24],"big")<=64):
                from android.graphics import BitmapFactory
                from java import jarray,jbyte
                encoded=jarray(jbyte)(raw)
                options=BitmapFactory.Options()
                options.inJustDecodeBounds=True
                BitmapFactory.decodeByteArray(encoded,0,len(raw),options)
                if 1<=options.outWidth<=64 and 1<=options.outHeight<=64:
                    options.inJustDecodeBounds=False
                    return BitmapFactory.decodeByteArray(encoded,0,len(raw),options)
        except Exception:
            pass
        return None

    def _history_tail(self,parent,data,product):
        if not data["rows"]:
            keys=("search","category","kind","dialog","start_ms","end_ms","viewed")
            if self.tab!=1:
                keys+=("favorite",)
            filtered=any(self.filters.get(key) is not None and self.filters.get(key)!=""
                         for key in (("search","category","account") if product else keys))
            if data["total"]:
                message=self.tr("На этой странице нет записей","No records on this page")
                detail=self.tr("Вернитесь к предыдущей странице.","Return to the previous page.")
            elif filtered:
                message=self.tr("По выбранным фильтрам ничего не найдено","No matching records")
                detail=self.tr("Попробуйте другой запрос или сбросьте фильтры.","Try a different query or reset the filters.")
            elif self.tab==1:
                message=self.tr("В избранном пока ничего нет","No favorites yet")
                detail=self.tr("Отметьте нужное уведомление звёздочкой в истории.","Mark a notification with a star in History.")
            else:
                message=self.tr("История пока пуста","History is empty")
                detail=self.tr("Здесь появятся разрешённые сохранённые уведомления, когда запись доступна и включена.","Permitted saved notifications appear here when recording is available and enabled.")
            icon="☆" if self.tab==1 else "⌕" if filtered else "◷"
            self.text(parent,icon,36,True).setGravity(getattr(Gravity,"CENTER",17))
            if product:
                title=self.text(parent,message,17)
                title.setGravity(getattr(Gravity,"CENTER",17))
                self.emphasize(title)
                self.text(parent,detail,14,True).setGravity(getattr(Gravity,"CENTER",17))
            else:
                self.text(parent,detail,14,True).setGravity(getattr(Gravity,"CENTER",17))
                self.text(parent,message,17).setGravity(getattr(Gravity,"CENTER",17))
            if filtered:
                self.button(parent,self.tr("Сбросить фильтры","Reset filters"),self.clear_filters)
        if not product or self.offset or self.offset+50<data["total"]:
            bar=self.row(parent)
            if self.offset:
                self.button(bar,self.tr("Назад","Previous"),lambda:self.page(-50),True)
            if self.offset+50<data["total"]:
                self.button(bar,self.tr("Далее","Next"),lambda:self.page(50),True)

    def _restore_history_scroll(self):
        if self.scroll_y:
            scroll=self.scroll
            serial=self.serial
            position=self.scroll_y
            self.scroll_y=0
            def restore_scroll():
                if not self.alive or not self.visible or self.serial!=serial or self.scroll is not scroll:
                    return
                try:
                    scroll.scrollTo(0,position)
                except Exception as exc:
                    # Scroll restoration is optional; the rows remain usable.
                    self.ui_stage("history","skipped",exc)
            run_on_ui_thread(restore_scroll,0)

    def page(self,delta):
        requery=getattr(self,"_history_requery",None)
        if self.product_ui() and requery is not None:
            data=getattr(self,"_history_data",None)
            if data is None:
                return  # A previous page/search request is still in flight.
            last=max(0,(data["total"]-1)//50*50)
            offset=min(last,max(0,self.offset+delta))
            if offset==self.offset:
                return
            self.offset=offset
            self.scroll_y=0
            # The search and navigation stay attached. Obsolete rows and
            # their pagination callbacks must not remain active while loading.
            self._stop_history_row_motion()
            self._invalidate_history_avatars()
            self._history_cache=None
            self._history_data=None
            results=self.history_results
            self.stop_motion(results)
            results.removeAllViews()
            self.text(results,self.tr("Загрузка…","Loading…"),14,True)
            self.scroll.scrollTo(0,0)
            if requery(self.visible_scope,True):
                return
            self.refresh()
            return
        self.offset=max(0,self.offset+delta)
        self.scroll_y=0
        self.refresh()

    def toggle(self,row):
        key=row["id"]
        if key in self.selected:
            self.selected.remove(key)
        elif len(self.selected)<500:
            self.selected.add(key)
        if self.product_ui() and getattr(self,"_history_data",None) is not None:
            self.render_rows(self._history_data)
        else:
            self.scroll_y=self.scroll.getScrollY()
            self.refresh()
        return True

    def select_or_open(self,row):
        if self.product_ui():
            self.scroll_y=self.scroll.getScrollY()
            self.detail_id=row["id"]
            self.refresh()
            return
        if self.selected:
            self.toggle(row)
        else:
            self.scroll_y=self.scroll.getScrollY()
            self.detail_id=row["id"]
            self.refresh()

    def mass(self,op,value=None):
        ids=list(self.selected)
        def done(data):
            requery=getattr(self,"_history_requery",None)
            if self.product_ui() and requery is not None:
                self.selected.clear()
                if op=="delete" and getattr(self,"_history_data",None) is not None:
                    old=self._history_data
                    self.render_rows({"rows":[r for r in old["rows"] if r["id"] not in ids],
                                      "total":max(0,old["total"]-data.get("changed",0))})
                if requery(self.visible_scope,True):
                    return
            self.changed(data)
        self.request(op,dict(self.scope(),ids=ids,value=value,confirmed=True),done)

    def changed(self,data):
        self.say(self.tr("Изменено: ","Changed: ")+str(data.get("changed",data.get("saved",0))))
        self.go_back()

    def _dismiss_confirmation(self):
        pending=getattr(self,"_confirmation",None)
        self._confirmation=None
        if pending is not None and pending[0] is not None:
            try:
                pending[0].dismiss()
            except Exception as exc:
                # The callback has already been invalidated; never execute it
                # merely because an external dialog cannot be dismissed.
                self.ui_stage("confirmation","skipped",exc)

    def _finish_confirmation(self,token,accepted):
        pending=getattr(self,"_confirmation",None)
        if pending is None or pending[1] is not token:
            return
        self._confirmation=None
        _,_,action,serial,context=pending
        if not accepted or not self.alive or not self.visible or serial!=self.serial:
            return
        try:
            if self.controller.account_context()!=context:
                return
            action()
        except Exception as exc:
            self.ui_failure("confirmation",exc)

    def confirm(self,text,action):
        if not self.alive or not self.visible:
            return
        self._dismiss_confirmation()
        context=self.controller.account_context()
        if getattr(self,"visible_scope",None) is not None and self.visible_scope!=context:
            self._discard_external_requests()
            self.reset_private()
            self.refresh()
            return
        serial=self.serial
        token=object()
        ref=weakref.ref(self)
        def finish(accepted,token=token):
            screen=ref()
            if screen is not None:
                screen._finish_confirmation(token,accepted)
        notice=self.tr("Изменяется только локальный журнал Rewind.","Only the local Rewind journal is affected.")
        builder=None
        try:
            from ui.alert import AlertDialogBuilder
            builder=AlertDialogBuilder(self.context)
            self._confirmation=(builder,token,action,serial,context)
            builder.set_title(self.tr("Подтверждение","Confirmation"))
            builder.set_message(text+"\n\n"+notice)
            builder.set_positive_button(self.tr("Подтвердить","Confirm"),lambda *_:finish(True))
            builder.set_negative_button(self.tr("Отмена","Cancel"),lambda *_:finish(False))
            builder.set_on_dismiss_listener(lambda *_:finish(False))
            builder.show()
            return
        except Exception as exc:
            self.ui_stage("confirmation","skipped",exc)
            self._dismiss_confirmation()
        # A local page is the fail-safe for a missing/incompatible dialog API.
        # Give it a fresh token so callbacks from a partially shown dialog
        # cannot confirm this fallback.
        token=object()
        self.serial+=1
        serial=self.serial
        self._confirmation=(None,token,action,serial,context)
        self.subpage="confirm"
        self.shell(self.tr("Подтверждение","Confirmation"),tabs=False)
        self.text(self.body,text)
        self.text(self.body,notice,14,True)
        self.button(self.body,self.tr("Подтвердить","Confirm"),lambda:self._finish_confirmation(token,True))
        def cancel():
            self._dismiss_confirmation()
            self.go_back()
        self.button(self.body,self.tr("Отмена","Cancel"),cancel)

    def details(self,row):
        if self.product_ui():
            self.product_details(row)
            return
        title=row["title"] or self.tr("Источник","Source")
        identity=self.surface(self.body,gray=True)
        header=self.row(identity)
        header.setGravity(Gravity.CENTER_VERTICAL)
        avatar=self.label(title.strip()[:1].upper() or "?",24,accent=True)
        avatar.setGravity(Gravity.CENTER)
        avatar.setImportantForAccessibility(2)
        avatar.setPadding(0,0,0,0)
        shape=GradientDrawable()
        shape.setColor(self.color("key_windowBackgroundWhite"))
        shape.setCornerRadius(self.dp(28))
        avatar.setBackground(shape)
        header.addView(avatar,LinearLayout.LayoutParams(self.dp(56),self.dp(56)))
        names=self.column()
        header.addView(names,LinearLayout.LayoutParams(0,-2,1.0))
        self.emphasize(self.text(names,title,21))
        if row["sender"]:
            self.text(names,row["sender"],14,True)
        self.text(names,self.tr(*KIND[row["kind"]])+" · "+self.tr(*CATEGORY[row["category"]]),13,True)
        received=self.surface(self.body,gray=True)
        self.text(received,self.tr("Получено","Received"),13,True)
        self.emphasize(self.text(received,datetime.fromtimestamp(row["published_ms"]/1000).isoformat(sep=" ",timespec="minutes"),16))
        snapshot=self.surface(self.body,gray=True)
        self.heading(snapshot,self.tr("Сохранённое уведомление","Saved notification"))
        self.text(snapshot,row["text"] or self.tr("Без текста","No text"),16)
        metadata=self.surface(self.body,gray=True)
        self.text(metadata,self.account_label(row["account"]),14)
        revision=str(row["revision"])
        self.text(metadata,self.tr("Ревизия: ","Revision: ")+(revision[:12] if row["account"]==UNKNOWN_ACCOUNT else revision),13,True)
        self.text(metadata,self.tr("Исходное сообщение не проверено","Original message not verified"),13,True)
        if message_route_supported(row):
            self.text(self.body,self.tr(
                "Клиент попытается найти сообщение по ID. Если оно недоступно, клиент может показать ошибку или ближайшие сообщения. Rewind не проверяет существование исходного сообщения.",
                "The client will try to locate the message by ID. If unavailable, it may show an error or nearby messages. Rewind does not verify that the original message exists."),13,True)
            self.detail_action(self.body,"msg_openin",self.tr("Перейти к сообщению","Go to message"),lambda:self.open_chat(row,message=True),primary=True)
        else:
            self.button(self.body,self.tr("Переход к сообщению недоступен","Message navigation unavailable"),lambda:None,enabled=False)
        if row["account"]==UNKNOWN_ACCOUNT:
            self.button(self.body,self.tr("Чат неизвестен","Chat unknown"),lambda:None,enabled=False)
        else:
            self.detail_action(self.body,"msg_discussion",self.tr("Открыть чат","Open chat"),lambda:self.open_chat(row))
        self.detail_action(self.body,"msg_fave",self.tr("Убрать из избранного","Remove favorite") if row["favorite"] else self.tr("В избранное","Favorite"),lambda:self.request("favorite",dict(self.scope(),ids=[row["id"]],value=not row["favorite"]),lambda _:self.refresh()))
        self.detail_action(self.body,"msg_copy",self.tr("Скопировать текст","Copy text"),lambda:self.copy_row(row))
        self.detail_action(self.body,"msg_block",
            self.tr("Исключить заголовок источника","Exclude displayed source title") if row["account"]==UNKNOWN_ACCOUNT else self.tr("Исключить источник","Exclude source"),lambda:self.exclude(row))
        self.detail_action(self.body,"msg_delete",self.tr("Удалить из истории","Delete from history"),lambda:self.confirm(self.tr("Удалить уведомление?","Delete notification?"),lambda:self.request("delete",dict(self.scope(),ids=[row["id"]],confirmed=True),self.changed)),danger=True)

    def product_details(self,row):
        title=row["title"] or self.tr("Уведомление","Notification")
        identity=self.surface(self.body,True)
        header=self.row(identity)
        header.setGravity(Gravity.CENTER_VERTICAL)
        self.product_avatar(header,row,52)
        names=self.column()
        header.addView(names,LinearLayout.LayoutParams(0,-2,1.0))
        self.emphasize(self.text(names,title,21))
        if row.get("sender") and row["sender"]!=title:
            self.text(names,row["sender"],14,True)
        self.text(names,datetime.fromtimestamp(row["published_ms"]/1000).strftime("%d.%m.%Y · %H:%M"),13,True)
        self.text(identity,row.get("text") or self.tr("Без текста","No text"),16)
        if row.get("text"):
            self.setting_row(self.body,self.tr("Скопировать текст","Copy text"),"",lambda:self.copy_row(row))
        self.animate_content(self.body,slide=True)

    def detail_action(self,parent,resource,title,action,primary=False,danger=False):
        card=self.surface(parent,gray=True)
        line=self.row(card)
        line.setGravity(Gravity.CENTER_VERTICAL)
        line.setMinimumHeight(self.dp(48))
        key="key_text_RedRegular" if danger else "key_windowBackgroundWhiteBlueText" if primary else "key_windowBackgroundWhiteBlackText"
        try:
            color=self.color(key)
        except Exception as exc:
            self.ui_stage("action","skipped",exc)
            color=self.color("key_windowBackgroundWhiteBlackText")
        try:
            from android.widget import ImageView
            from org.telegram.messenger import R
            icon=ImageView(self.context)
            icon.setImageResource(getattr(R.drawable,resource))
            icon.setColorFilter(color)
            icon.setImportantForAccessibility(2)
            line.addView(icon,LinearLayout.LayoutParams(self.dp(24),self.dp(24)))
        except Exception as exc:
            # Resource availability varies by client; text remains actionable.
            self.ui_stage("action","skipped",exc)
        label=self.label(title,16)
        label.setTextColor(color)
        self.emphasize(label)
        line.addView(label,LinearLayout.LayoutParams(0,-2,1.0))
        arrow=self.label("›",22,muted=True)
        arrow.setImportantForAccessibility(2)
        line.addView(arrow,LinearLayout.LayoutParams(-2,-2))
        line.setContentDescription(title)
        invoke=self.guarded_action(line,action)
        line.setOnClickListener(OnClickListener(lambda _:invoke()))

    def open_chat(self,row,message=False):
        def opened(data):
            if not navigate(self.java,data,message=message):
                if message:
                    self.say(self.tr("Переход к сообщению недоступен. Можно отдельно открыть чат.","Message navigation unavailable. You can open the chat separately."))
                else:
                    self.say(self.tr("Чат недоступен или аккаунт не совпадает","Chat unavailable or account mismatch"))
        self.request("navigate",dict(self.scope(),id=row["id"]),opened)

    def copy_row(self,row):
        if self.state.get("active")!=self.controller.account():
            self.reset_private()
            self.refresh()
            return
        self.request("detail",dict(self.scope(),id=row["id"]),lambda data:copy_sensitive(data["text"]))

    def exclude(self,row):
        items=self.state["policy"]["exclusions"]
        item=[row["account"],row["dialog"]]
        self.patch({"exclusions":items if item in items else items+[item]})

    def filter_page(self):
        if self.product_ui():
            if len(self.state.get("eligible",()))>1:
                self._product_open("account_settings")
            return
        self.serial+=1
        self.subpage="filters"
        self.shell(self.tr("Фильтры","Filters"),tabs=False)
        self.heading(self.body,self.tr("Аккаунт","Account"))
        group=self.surface(self.body,gray=True)
        product=self.state.get("product_capture")
        self.setting_row(group,self.tr("Текущий и неизвестные","Current and unattributed") if product else self.tr("Текущий","Current"),"✓" if not self.filters.get("all_accounts") else "",lambda:self.set_scope(False))
        self.setting_row(group,self.tr("Все разрешённые и неизвестные","All allowed and unattributed") if product else self.tr("Все разрешённые","All allowed"),"✓" if self.filters.get("all_accounts") and not self.filters.get("account") else "",lambda:self.set_scope(True))
        if product:
            self.setting_row(group,self.account_label(UNKNOWN_ACCOUNT),"✓" if self.filters.get("account")==UNKNOWN_ACCOUNT else "",lambda:self.set_scope(True,UNKNOWN_ACCOUNT))
        for account in self.state["eligible"]:
            if account==self.state["active"] or account in self.state["policy"]["accounts"]:
                self.setting_row(group,self.account_label(account),"✓" if self.filters.get("account")==account else "",lambda a=account:self.set_scope(True,a))
        self.heading(self.body,self.tr("Сортировка","Sort"))
        self.chip_strip(self.body,[(self.tr(*n),lambda k=k:self.apply_filter("sort",k),self.filters.get("sort","newest")==k)
            for k,n in (("newest",("Новые","Newest")),("oldest",("Старые","Oldest")),("source",("Источник","Source")))])
        self.heading(self.body,self.tr("Тип","Event type"))
        self.chip_strip(self.body,[(self.tr("Любой","Any"),lambda:self.apply_filter("kind",None),not self.filters.get("kind"))]+
            [(self.tr(*KIND[k]),lambda k=k:self.apply_filter("kind",k),self.filters.get("kind")==k) for k in sorted(KINDS)])
        group=self.surface(self.body,gray=True)
        dialog=self.field(group,self.tr("ID чата","Chat ID"),self.filters.get("dialog",""))
        self.button(group,self.tr("Применить ID","Apply ID"),lambda:self.apply_filter("dialog",str(dialog.getText()).strip() or None))
        flags=[("viewed",("Просмотренные","Viewed"))]
        # The Favorites tab always restricts the query to favorites. Keep the
        # History-only preference intact, without exposing an inert selector.
        if self.tab!=1:
            flags.append(("favorite",("Избранные","Favorites")))
        for key,names in flags:
            self.heading(self.body,self.tr(*names))
            self.chip_strip(self.body,[(self.tr(*labels),lambda key=key,val=val:self.apply_filter(key,val),self.filters.get(key) is val)
                for val,labels in ((None,("Все","Any")),(True,("Да","Yes")),(False,("Нет","No")))])
        self.date_fields(lambda a,b:self.apply_dates(a,b))
        self.button(self.body,self.tr("Сбросить фильтры","Reset filters"),self.clear_filters)
        self.animate_content(self.body,slide=True)

    def product_filter(self,key,value):
        self.filters.pop("category",None)
        accounts=self.state.get("eligible",())
        if key=="account" and len(accounts)>1 and value in accounts:
            self.filters["account"]=value
        else:
            self.filters.pop("account",None)
        self.subpage=None
        self.tab=0
        self.offset=self.scroll_y=0
        self.refresh()

    def clear_date_filter(self):
        self.filters.pop("start_ms",None)
        self.filters.pop("end_ms",None)
        self.subpage=None
        self.offset=self.scroll_y=0
        self.selected.clear()
        self.refresh()

    def apply_filter(self,key,value):
        self.subpage=None
        self.change_filter(key,value)

    def set_scope(self,all_accounts,account=None):
        self.filters.pop("account",None)
        self.filters["all_accounts"]=all_accounts
        if account:
            self.filters["account"]=account
        self.subpage=None
        self.offset=0
        self.selected.clear()
        self.refresh()

    def clear_filters(self):
        self.filters={}
        self.offset=self.scroll_y=0
        self.subpage=None
        self.selected.clear()
        self.refresh()

    def date_fields(self,action):
        self.date_range_controls(self.body,action,
                                 (self.filters.get("start_ms"),self.filters.get("end_ms")))

    def date_range_controls(self,parent,action,initial=(None,None)):
        today=datetime.now().replace(hour=0,minute=0,second=0,microsecond=0)
        a=datetime.fromtimestamp(initial[0]/1000) if initial[0] is not None else today
        b=datetime.fromtimestamp(initial[1]/1000)-timedelta(days=1) if initial[1] is not None else today
        try:
            from android.widget import DatePicker
            start,end=DatePicker(self.context),DatePicker(self.context)
            for picker,value in ((start,a),(end,b)):
                picker.updateDate(value.year,value.month-1,value.day)
                picker.setSaveEnabled(False)
            def read(picker):
                return datetime(picker.getYear(),picker.getMonth()+1,picker.getDayOfMonth())
        except Exception as exc:
            # A local date field is a functional fallback for SDKs/devices
            # where the native calendar widget cannot be initialized.
            self.ui_stage("action","skipped",exc)
            start=self.field(parent,"YYYY-MM-DD",a.date().isoformat())
            end=self.field(parent,"YYYY-MM-DD",b.date().isoformat())
            def read(picker):
                return datetime.strptime(str(picker.getText()),"%Y-%m-%d")
        else:
            self.heading(parent,self.tr("Начало периода","Start date"))
            parent.addView(start,LinearLayout.LayoutParams(-1,-2))
            self.heading(parent,self.tr("Конец периода","End date"))
            parent.addView(end,LinearLayout.LayoutParams(-1,-2))
        def apply():
            try:
                first,last=read(start),read(end)+timedelta(days=1)
                if last<=first:
                    raise ValueError("range")
                action(int(first.timestamp()*1000),int(last.timestamp()*1000))
            except (ValueError,OverflowError,OSError) as exc:
                self.ui_stage("action","skipped",exc)
                self.say(self.tr("Проверьте даты периода","Check the date range"))
        self.button(parent,self.tr("Применить даты","Apply dates"),apply)

    def apply_dates(self,a,b):
        self.filters.update(start_ms=a,end_ms=b)
        self.subpage=None
        self.offset=0
        self.selected.clear()
        self.refresh()

    @_ui_component("stats")
    def statistics(self):
        self.shell(self.tr("Статистика","Statistics"))
        self.stats_controls=self.column()
        self.body.addView(self.stats_controls,LinearLayout.LayoutParams(-1,-2))
        self.stats_box=self.column()
        self.body.addView(self.stats_box,LinearLayout.LayoutParams(-1,-2))
        self.stats_range(*getattr(self,"stats_period",None) or (None,None))

    def stats_presets(self):
        today=datetime.now().replace(hour=0,minute=0,second=0,microsecond=0)
        tomorrow=today+timedelta(days=1)
        result=[]
        for days,labels in ((1,("Сегодня","Today")),(0,("Вчера","Yesterday")),(7,("7 дней","7 days")),(30,("30 дней","30 days"))):
            a,b=(today-timedelta(days=1),today) if days==0 else (tomorrow-timedelta(days=days),tomorrow)
            result.append((self.tr(*labels),(int(a.timestamp()*1000),int(b.timestamp()*1000))))
        result.append((self.tr("Всё время","All time"),(None,None)))
        return result

    def stats_period_controls(self):
        controls=self.stats_controls
        controls.removeAllViews()
        presets=self.stats_presets()
        period=self.stats_period
        custom=period not in [value for _,value in presets]
        items=[(title,lambda value=value:self.stats_range(*value),period==value) for title,value in presets]
        def custom_range():
            controls.removeAllViews()
            self.date_range_controls(controls,self.stats_range,period)
            self.button(controls,self.tr("Отмена","Cancel"),self.stats_period_controls)
        items.append((self.tr("Календарь","Calendar"),custom_range,custom))
        self.chip_strip(controls,items)
        if period[0] is not None and period[1] is not None:
            a=datetime.fromtimestamp(period[0]/1000)
            b=datetime.fromtimestamp(period[1]/1000)-timedelta(days=1)
            self.text(controls,a.strftime("%d.%m.%Y")+" – "+b.strftime("%d.%m.%Y"),13,True)

    @_ui_component("stats")
    def stats_range(self,start,end):
        self.stats_period=(start,end)
        self.stats_generation=getattr(self,"stats_generation",0)+1
        generation=self.stats_generation
        box=self.stats_box
        self.stats_period_controls()
        self._cancel_chart_motion()
        self.stop_motion(box)
        if not self.product_ui() or box.getChildCount()==0:
            box.removeAllViews()
            self.text(box,self.tr("Загрузка статистики…","Loading statistics…"),14,True)
        else:
            # Keep the previous chart visible, but make its pending refresh explicit.
            self.text(self.stats_controls,self.tr("Обновление…","Updating…"),12,True)
        def current():
            return self.stats_generation==generation and self.stats_box is box
        def rendered(data):
            if current():
                if self.product_ui():
                    self.stats_period_controls()
                self.render_stats(data)
                if not self.product_ui():
                    self.animate_content(box)
        def failed(code):
            if current():
                if self.product_ui():
                    self.stats_period_controls()
                self._product_stats_cache=None
                self._cancel_chart_motion()
                self._chart_entries=[]
                self._chart_values={}
                self._chart_from={}
                self._stats_avatar_token=None
                self._prune_avatars()
                box.removeAllViews()
                self.text(box,self.tr("Статистика недоступна","Statistics unavailable"),14,True)
                self.button(box,self.tr("Повторить","Retry"),lambda:self.stats_range(start,end))
        scope={"all_accounts":True} if self.product_ui() else self.scope()
        self.request("stats",dict(scope,start_ms=start,end_ms=end),rendered,failed)

    def daily_series(self,values,period,limit=30):
        # Include zero-count calendar days rather than spacing only dates
        # containing events. Bound the visible daily chart to the last 30 days.
        if not values and (period[0] is None or period[1] is None):
            return [],False
        end=(datetime.fromtimestamp(period[1]/1000).date()-timedelta(days=1)
             if period[1] is not None else datetime.fromisoformat(max(values)).date())
        start=(datetime.fromtimestamp(period[0]/1000).date() if period[0] is not None
               else datetime.fromisoformat(min(values)).date())
        clipped=(end-start).days+1>limit
        start=max(start,end-timedelta(days=limit-1))
        result=[]
        while start<=end:
            result.append((start.strftime("%d.%m"),values.get(start.isoformat(),0)))
            start+=timedelta(days=1)
        return result,clipped

    def _chart_motion_enabled(self):
        try:
            from android.animation import ValueAnimator
            return bool(self.product_ui() and self.alive and self.visible
                        and ValueAnimator.areAnimatorsEnabled()
                        and self.stats_box.isAttachedToWindow())
        except Exception:
            return False

    def _cancel_chart_motion(self):
        # Scheduled frames own only a weak screen reference and an opaque token.
        self._chart_motion=None

    def _chart_bind(self,key,fill,target,width,secondary=None):
        value=self._chart_from.get(key,0) if self._chart_build_motion else target
        self._chart_values[key]=value
        self._chart_entries.append((key,fill,secondary,width,target))
        return value

    def _set_chart_value(self,entry,value):
        key,fill,secondary,width,target=entry
        if secondary is None:
            value=round(value)
            if value!=self._chart_values.get(key):
                fill.setLayoutParams(LinearLayout.LayoutParams(width,max(0,value)))
        else:
            # Sub-pixel changes need not trigger another pair of native layout
            # parameter writes. Store the exact target at the final frame.
            value=round(value,4)
            if value!=self._chart_values.get(key):
                fill.setLayoutParams(LinearLayout.LayoutParams(0,width,float(value)))
                secondary.setLayoutParams(LinearLayout.LayoutParams(0,width,float(1-value)))
        self._chart_values[key]=value

    def _start_chart_motion(self):
        self._cancel_chart_motion()
        changes=[(entry,self._chart_values[entry[0]]) for entry in self._chart_entries
                 if self._chart_values[entry[0]]!=entry[4]]
        if not changes:
            return
        if not self._chart_motion_enabled():
            for entry,_ in changes:
                self._set_chart_value(entry,entry[4])
            return
        # Bound per-frame work: the daily/hourly charts precede distribution
        # rows, so off-screen low-ranked sources settle immediately.
        for entry,_ in changes[64:]:
            self._set_chart_value(entry,entry[4])
        changes=changes[:64]
        # A single bounded frame callback interpolates all bars. No custom
        # Android subclasses, listener proxies, retained old pages, or per-bar
        # timers. LayoutParams is the same API as the static chart.
        token=object()
        self._chart_motion=(token,self.serial,self.visible_scope,self.stats_box,changes)
        ref=weakref.ref(self)
        started=time.monotonic()
        def tick():
            screen=ref()
            motion=getattr(screen,"_chart_motion",None)
            if motion is None or motion[0] is not token:
                return
            _,serial,scope,box,entries=motion
            if (not screen.alive or not screen.visible or screen.serial!=serial
                    or screen.visible_scope!=scope or screen.stats_box is not box):
                screen._cancel_chart_motion()
                return
            try:
                if screen.controller.account_context()!=scope or not box.isAttachedToWindow():
                    screen._cancel_chart_motion()
                    return
                elapsed=max(0.0,time.monotonic()-started)
                progress=min(1.0,elapsed/.216) if screen._chart_motion_enabled() else 1.0
                ease=1-(1-progress)**3
                for entry,initial in entries:
                    screen._set_chart_value(entry,entry[4] if progress>=1 else initial+(entry[4]-initial)*ease)
                if progress>=1:
                    screen._cancel_chart_motion()
                else:
                    run_on_ui_thread(tick,24)
            except Exception:
                # A bridge without a cosmetic update path still has a usable
                # chart; best-effort settle the remaining bars without retry.
                screen._cancel_chart_motion()
                for entry,_ in entries:
                    try:
                        screen._set_chart_value(entry,entry[4])
                    except Exception:
                        pass
        try:
            run_on_ui_thread(tick,24)
        except Exception:
            self._cancel_chart_motion()
            for entry,_ in changes:
                try:
                    self._set_chart_value(entry,entry[4])
                except Exception:
                    pass

    def bar_chart(self,parent,values,*,section=None):
        from android.widget import HorizontalScrollView
        scroll=HorizontalScrollView(self.context)
        scroll.setHorizontalScrollBarEnabled(True)
        bars=LinearLayout(self.context)
        bars.setOrientation(LinearLayout.HORIZONTAL)
        scroll.addView(bars,HorizontalScrollView.LayoutParams(-2,-2))
        parent.addView(scroll,LinearLayout.LayoutParams(-1,-2))
        maximum=max((v for _,v in values),default=0)
        for name,count in values:
            column=self.column()
            column.setGravity(Gravity.BOTTOM|Gravity.CENTER_HORIZONTAL)
            column.setContentDescription(str(name)+": "+str(count))
            bars.addView(column,LinearLayout.LayoutParams(self.dp(40 if self.product_ui() else 46),-2))
            number=self.label(str(count),11,muted=True)
            number.setPadding(0,0,0,0)
            number.setGravity(Gravity.CENTER)
            column.addView(number,LinearLayout.LayoutParams(-1,-2))
            track=self.column()
            track.setGravity(Gravity.BOTTOM|Gravity.CENTER_HORIZONTAL)
            chart_height=88 if self.product_ui() else 96
            column.addView(track,LinearLayout.LayoutParams(-1,self.dp(chart_height)))
            fill=TextView(self.context)
            if self.product_ui():
                shape=GradientDrawable()
                shape.setColor(self.color("key_windowBackgroundWhiteBlueText"))
                shape.setCornerRadius(self.dp(4))
                fill.setBackground(shape)
            else:
                fill.setBackgroundColor(self.color("key_windowBackgroundWhiteBlueText"))
            height=round(self.dp(chart_height)*count/maximum) if maximum else 0
            width=self.dp(22 if self.product_ui() else 20)
            if section is not None:
                height=self._chart_bind((section,name),fill,height,width)
            track.addView(fill,LinearLayout.LayoutParams(width,max(0,round(height))))
            label=self.label(str(name),11,muted=True)
            label.setPadding(0,self.dp(4),0,0)
            label.setGravity(Gravity.CENTER)
            column.addView(label,LinearLayout.LayoutParams(-1,-2))

    def distribution(self,parent,values,total,*,section=None,identities=None,sources=None):
        for index,(name,count) in enumerate(values):
            percent=count*100/total if total else 0
            label=str(name)+" · "+str(count)+" · %.1f%%"%percent
            if sources is not None:
                source=sources[index]
                header=self.row(parent)
                header.setGravity(Gravity.CENTER_VERTICAL)
                self.product_avatar(header,dict(source,title=name),32,owner=self._stats_avatar_token)
                header.addView(self.label(label,14),LinearLayout.LayoutParams(0,-2,1.0))
            else:
                self.text(parent,label,14)
            line=self.row(parent)
            if section is None:
                for part,key in ((count,"key_windowBackgroundWhiteBlueText"),
                                 (max(0,total-count),"key_windowBackgroundGray")):
                    if part:
                        fill=TextView(self.context)
                        fill.setBackgroundColor(self.color(key))
                        line.addView(fill,LinearLayout.LayoutParams(0,self.dp(7),float(part)))
                continue
            fill=TextView(self.context)
            fill.setBackgroundColor(self.color("key_windowBackgroundWhiteBlueText"))
            remainder=TextView(self.context)
            # Contrast the track against the enclosing gray card.
            remainder.setBackgroundColor(self.color("key_windowBackgroundWhite"))
            key=(section,identities[index] if identities is not None else name)
            ratio=self._chart_bind(key,fill,round(min(1,max(0,percent/100)),4),self.dp(7),remainder)
            line.addView(fill,LinearLayout.LayoutParams(0,self.dp(7),float(ratio)))
            line.addView(remainder,LinearLayout.LayoutParams(0,self.dp(7),float(1-ratio)))

    def stat_tile(self,parent,title,value):
        tile=self.column()
        self.rounded(tile,True)
        lp=LinearLayout.LayoutParams(0,-2,1.0)
        lp.setMargins(self.dp(3),self.dp(3),self.dp(3),self.dp(3))
        parent.addView(tile,lp)
        self.emphasize(self.text(tile,str(value),23))
        self.text(tile,title,13,True)

    @_ui_component("stats")
    def render_stats(self,data):
        if self.product_ui():
            self.product_stats(data)
            return
        self.stats_box.removeAllViews()
        for values in (((self.tr("Всего","Total"),data["total"]),(self.tr("Избранное","Favorites"),data["favorites"])),
                       ((self.tr("Просмотрено","Viewed"),data["viewed"]),(self.tr("Не просмотрено","Unviewed"),data["total"]-data["viewed"]))):
            bar=self.row(self.stats_box)
            for title,value in values:
                self.stat_tile(bar,title,value)
        if "previous_total" in data:
            pct=data.get("change_percent")
            self.text(self.stats_box,self.tr("Предыдущий период: ","Previous period: ")+str(data["previous_total"])+(" · %.1f%%"%pct if pct is not None else ""))
        if not data["total"]:
            self.text(self.stats_box,self.tr("За выбранный период уведомлений нет","No notifications in this period"),16,True)
            return
        daily,clipped=self.daily_series(data["days"],self.stats_period)
        for names,values in ((("По дням","By day"),daily),
                             (("По часам","By hour"),[(f"{h:02d}",data["hours"].get(str(h),0)) for h in range(24)])):
            card=self.surface(self.stats_box,True)
            self.heading(card,self.tr(*names))
            if values is daily and clipped:
                self.text(card,self.tr("Последние 30 дней периода","Last 30 days of the period"),12,True)
            self.bar_chart(card,values)
        for key,names in (("categories",("Категории","Categories")),("kinds",("Типы","Types")),("accounts",("Аккаунты","Accounts"))):
            card=self.surface(self.stats_box,True)
            self.heading(card,self.tr(*names))
            values=[]
            for name,count in sorted(data[key].items(),key=lambda item:(-item[1],item[0])):
                if self.product_ui() and name=="unknown":
                    title=self.tr("Без категории","No category") if key=="categories" else self.tr("Без типа","No type")
                else:
                    title=self.tr(*CATEGORY[name]) if name in CATEGORY else self.tr(*KIND[name]) if name in KIND else self.account_label(name) if key=="accounts" else name
                values.append((title,count))
            self.distribution(card,values,data["total"])
        card=self.surface(self.stats_box,True)
        self.heading(card,self.tr("Источники","Sources"))
        for source in data["sources"]:
            title=source["title"] or self.tr("Источник","Source")
            if self.filters.get("all_accounts") or source["account"]==UNKNOWN_ACCOUNT:
                title+=" · "+self.account_label(source["account"])
            self.setting_row(card,title,source["count"],lambda s=source:self.source_filter(s))

    def product_stats(self,data):
        box=self.stats_box
        signature=(self.stats_period,data)
        previous=getattr(self,"_product_stats_cache",None)
        if previous is not None and previous[0] is box and previous[1]==signature:
            self._start_chart_motion()
            return
        self._cancel_chart_motion()
        self._chart_from=self._chart_values if previous is not None and previous[0] is box else {}
        self._chart_values={}
        self._chart_entries=[]
        self._chart_build_motion=self._chart_motion_enabled()
        self._stats_avatar_token=object()
        self._prune_avatars()
        self._product_stats_cache=(box,signature)
        box.removeAllViews()
        summary=self.row(box)
        summary.setGravity(Gravity.CENTER_VERTICAL)
        summary.addView(self.label(self.tr("Всего","Total"),15,True),LinearLayout.LayoutParams(0,-2,1.0))
        total_view=self.label(str(data["total"]),20)
        self.emphasize(total_view)
        summary.addView(total_view,LinearLayout.LayoutParams(-2,-2))
        if not data["total"]:
            self.text(box,self.tr("За выбранный период уведомлений нет","No notifications in this period"),16,True)
            self._chart_from={}
            return
        daily,clipped=self.daily_series(data.get("days",{}),self.stats_period)
        for section,labels,values in (("days",("По дням","By day"),daily),
                              ("hours",("По часам","By hour"),[(f"{h:02d}",data.get("hours",{}).get(str(h),0)) for h in range(24)])):
            if not any(count for _,count in values):
                continue
            card=self.surface(box,True)
            self.heading(card,self.tr(*labels))
            if values is daily and clipped:
                self.text(card,self.tr("Последние 30 дней периода","Last 30 days of the period"),12,True)
            self.bar_chart(card,values,section=section)
        for key,labels in (("kinds",("Типы","Types")),("accounts",("Аккаунты","Accounts"))):
            values=[(name,count) for name,count in data.get(key,{}).items() if count>0]
            if not values or (len(values)==1 and values[0][1]==data["total"]):
                continue
            card=self.surface(box,True)
            self.heading(card,self.tr(*labels))
            values.sort(key=lambda item:(-item[1],item[0]))
            labels_and_counts=[]
            for name,count in values:
                label=(self.tr(*KIND.get(name,KIND["unknown"])) if key=="kinds"
                       else self.tr("Прочее","Other") if name==UNKNOWN_ACCOUNT else self.account_display(name))
                labels_and_counts.append((label,count))
            self.distribution(card,labels_and_counts,data["total"],section=key,
                              identities=[name for name,_ in values])
        sources=[source for source in data.get("sources",()) if source.get("count",0)>0]
        if sources and not (len(sources)==1 and sources[0]["count"]==data["total"]):
            card=self.surface(box,True)
            self.heading(card,self.tr("Источники","Sources"))
            self.distribution(card,[(source.get("title") or self.tr("Уведомление","Notification"),source["count"])
                                    for source in sources],data["total"],section="sources",
                              identities=[(source.get("account"),source.get("dialog")) for source in sources],
                              sources=sources)
        self._chart_from={}
        self._start_chart_motion()
        if previous is None or previous[0] is not box:
            self.animate_content(box)

    def source_filter(self,source):
        self.tab=0
        self.filters={"all_accounts":True,"account":source["account"],"dialog":source["dialog"]}
        self.offset=self.scroll_y=0
        self.selected.clear()
        self.refresh()

    def patch(self,patch):
        if not self.product_ui() or self.tab!=3 or self.detail_id:
            self.request("settings",{"patch":patch},lambda _:self.go_back())
            return
        # settings returns a complete, committed state. Reuse it instead of
        # clearing the page for a second state round trip. _request and render
        # still enforce the account/session guard; invalidate old widgets.
        serial=self.serial
        if getattr(self,"_settings_pending",None)==serial:
            self.say(self.tr("Настройки сохраняются. Повторите после завершения.",
                             "Settings are being saved. Try again when finished."))
            return
        self.settings_pending(True)
        def confirmed(state):
            self.settings_pending(False)
            if not isinstance(state,dict) or "account_revision" not in state:
                self.go_back()
                return
            if self._apply_bound_settings(patch,state):
                return
            if self.product_ui() and self.subpage=="confirm":
                self.subpage="settings"
            if self.subpage=="settings_choices":
                self.subpage=getattr(self,"_choice_parent",None)
                self._choice_parent=None
            elif self.subpage=="exclusions":
                self.subpage=None
            self.serial+=1
            self.render(state)
        def failed(code):
            self.settings_pending(False)
            self.error(code)
        self.request("settings",{"patch":patch},confirmed,failed)

    def _bound_switch(self,title,section,key,action,member=None):
        """One independently replaceable native switch in a settings page."""
        parent=self.settings_group
        self.row_divider(parent)
        box=self.column()
        parent.addView(box,LinearLayout.LayoutParams(-1,-2))
        binding={"key":key,"section":section,"member":member,"box":box,
                 "title":title,"action":action,"value":None,"controls":set()}
        self._bound_settings.append(binding)
        self._update_bound_switch(binding)

    def _update_bound_switch(self,binding):
        value=self.state[binding["section"]][binding["key"]]
        value=bool(value if binding["member"] is None else binding["member"] in value)
        if binding["value"] is value:
            return
        previous=self.settings_group
        self._settings_controls=[entry for entry in self._settings_controls
                                 if id(entry[1]) not in binding["controls"]]
        start=len(self._settings_controls)
        box=binding["box"]
        box.removeAllViews()
        self.settings_group=box
        try:
            self.switch(binding["title"],value,binding["action"])
        finally:
            self.settings_group=previous
        binding["controls"]={id(view) for _,view in self._settings_controls[start:]}
        binding["value"]=value
        if box.isAttachedToWindow():
            self.animate_content(box,duration=120)

    def _apply_bound_settings(self,patch,state):
        bindings=getattr(self,"_bound_settings",[])
        if (not bindings or not set(patch)<={b["key"] for b in bindings}
                or not state.get("account_available") or state.get("locked")
                or state.get("storage_error") or not state.get("product_capture")
                or self.visible_scope!=self.controller.account_context()
                or state.get("account_revision")!=self.visible_scope[3]
                or state.get("account_state_known") is not self.visible_scope[2]
                or (state.get("active"),tuple(state.get("eligible",())))!=self.visible_scope[:2]):
            return False
        self.state=state
        for binding in bindings:
            self._update_bound_switch(binding)
        return True

    def settings_pending(self,pending):
        self._settings_pending=self.serial if pending else None
        for serial,view in getattr(self,"_settings_controls",[]):
            if serial==self.serial:
                try:
                    if view.isAttachedToWindow():
                        view.setEnabled(not pending)
                except Exception:
                    pass
        status=getattr(self,"_settings_status",None)
        if status is not None:
            try:
                status.setVisibility(0 if pending else 8)
                return
            except Exception:
                pass
        if pending:
            self.say(self.tr("Сохранение настроек…","Saving settings…"))

    def settings_progress_label(self):
        if not self.product_ui():
            return
        status=self.text(self.body,self.tr("Сохранение настроек…","Saving settings…"),13,True)
        try:
            status.setVisibility(8)
            self._settings_status=status
        except Exception:
            # Cosmetic status label unavailable: do not show a false pending
            # state. A toast provides explicit feedback on actual writes.
            status.setText("")
            self._settings_status=None

    def switch(self,title,value,action,enabled=True,*,account_independent=False):
        parent=getattr(self,"settings_group",None)
        if parent is None:
            parent=self.body
        status=self.tr("Вкл.","On") if value else self.tr("Выкл.","Off")
        if not enabled:
            status+=" · "+self.tr("Недоступно","Unavailable")
        visible_title=title if self.product_ui() else title+"\n"+status
        try:
            from android.widget import Switch
            toggle=Switch(self.context)
            toggle.setSaveEnabled(False)
            toggle.setChecked(bool(value))
            toggle.setEnabled(enabled)
            toggle.setContentDescription(title)
        except Exception as exc:
            self.ui_stage("settings","skipped",exc)
            self.button(parent,("● " if value else "○ ")+visible_title,lambda:action(not value),enabled=enabled,
                        account_independent=account_independent)
            return
        try:
            from android.content.res import ColorStateList
            if self.product_ui():
                surfaces=(int(self.color("key_windowBackgroundWhite")),int(self.color("key_windowBackgroundGray")))
                raw=self._product_theme_raw
                tracks=[_readable_color(raw["key_windowBackgroundWhiteBlueText"],surfaces,3),
                        _readable_color(raw["key_windowBackgroundWhiteGrayText"],surfaces,3)]
                thumbs=[_readable_color(surfaces[0],(track,),3) for track in tracks]
                index=0 if value else 1
                toggle.setThumbTintList(ColorStateList.valueOf(thumbs[index]))
                toggle.setTrackTintList(ColorStateList.valueOf(tracks[index]))
                try:
                    from android import R as AndroidR
                    states=[[AndroidR.attr.state_checked],[]]
                    toggle.setTrackTintList(ColorStateList(states,tracks))
                    toggle.setThumbTintList(ColorStateList(states,thumbs))
                except Exception:
                    pass
            else:
                toggle.setThumbTintList(ColorStateList.valueOf(self.color("key_windowBackgroundWhite")))
                toggle.setTrackTintList(ColorStateList.valueOf(self.color(
                    "key_windowBackgroundWhiteBlueText" if value else "key_windowBackgroundWhiteGrayText")))
        except Exception as exc:
            self.ui_stage("settings","skipped",exc)
        self.row_divider(parent)
        line=self.row(parent)
        line.setGravity(Gravity.CENTER_VERTICAL)
        line.setMinimumHeight(self.dp(48))
        name=self.label(visible_title,16,muted=not enabled)
        line.addView(name,LinearLayout.LayoutParams(0,-2,1.0))
        line.addView(toggle,LinearLayout.LayoutParams(-2,-2))
        def change():
            # The displayed value is controller state, not an optimistic
            # toggle. Authentication and policy validation may reject it.
            toggle.setChecked(bool(value))
            if enabled:
                action(not value)
        if enabled:
            invoke=self.guarded_action(line,change,account_independent=account_independent)
            invoke_toggle=self.guarded_action(toggle,change,account_independent=account_independent)
            line.setOnClickListener(OnClickListener(lambda _:invoke()))
            try:
                # CompoundButton checked changes include thumb drags as
                # well as clicks. The SDK's Chaquopy bridge exposes
                # dynamic_proxy for Java interfaces.
                from java import dynamic_proxy
                from android.widget import CompoundButton
                class Checked(dynamic_proxy(CompoundButton.OnCheckedChangeListener)):
                    def onCheckedChanged(self,button,checked):
                        if bool(checked)!=bool(value):
                            if not invoke_toggle():
                                button.setChecked(bool(value))
                toggle.setOnCheckedChangeListener(Checked())
            except Exception as exc:
                self.ui_stage("settings","skipped",exc)
                toggle.setOnClickListener(OnClickListener(lambda _:invoke_toggle()))
            self.ripple(line)

    def settings_section(self,title):
        self.heading(self.body,title)
        self.settings_group=self.surface(self.body,True)
        return self.settings_group

    def settings_choices(self,title,choices,current,key):
        self._choice_parent="advanced_settings" if self.subpage=="advanced_settings" else None
        self.serial+=1
        self.subpage="settings_choices"
        self.shell(title,tabs=False)
        self.settings_progress_label()
        for value,label in choices:
            self.chip(self.body,label,lambda v=value:self.patch({key:v}),value==current)
        self.animate_content(self.body,slide=True)

    def account_display(self,account):
        # Local SDK cache only, no remote lookup, phone number or username.
        # A local name is supplemental to the non-identifying ordinal.
        # Raw IDs remain exclusively in the action arguments/state.
        fallback=self.account_label(account)
        try:
            before=self.controller.account_context()
            if not before[2] or before!=self.visible_scope or account not in before[1]:
                return fallback
            from org.telegram.messenger import UserConfig
            count=int(UserConfig.MAX_ACCOUNT_COUNT)
            if not 1<=count<=64:
                return fallback
            for slot in range(count):
                cfg=UserConfig.getInstance(slot)
                if not cfg.isClientActivated() or str(int(cfg.getClientUserId()))!=account:
                    continue
                user=cfg.getCurrentUser()
                if user is None or str(int(user.id))!=account:
                    return fallback
                name=" ".join(str(part).strip() for part in (user.first_name,user.last_name) if part)
                name=" ".join("".join(ch for ch in name if ch.isprintable()).split())
                if before!=self.controller.account_context():
                    return fallback
                return name[:120]+"\n"+fallback if name else fallback
        except Exception:
            pass
        return fallback

    def _screen_privacy_notice(self,parent):
        self.text(parent,self.tr(
            "Rewind не блокирует скриншоты и снимки в списке недавних приложений. Защита входа и шифрование не заменяют эту защиту.",
            "Rewind does not block screenshots or recent-app previews. Protected entry and encryption do not provide this protection."),13,True)

    def lock_now(self):
        # The controller closes admission to private UI results synchronously.
        # Conceal the existing tree before any queued state response; an error
        # or delayed response must not leave the old account settings visible.
        self.controller.suspend()
        self._discard_external_requests()
        self.reset_private()
        self.refresh()

    @_ui_component("settings")
    def settings(self):
        if self.product_ui():
            self.product_settings()
            return
        self.shell(self.tr("Настройки","Settings"))
        self.capture_notice()
        policy=self.state["policy"]
        options=self.state["options"]
        group=self.settings_section(self.tr("Запись и хранение","Recording and retention"))
        if self.state.get("product_capture"):
            self.text(group,self.tr("Только активные уведомления клиента, стандартные поля заголовка и текста. Без чтения скрытых сообщений и содержимого при блокировке.",
                                   "Only active client notifications, standard title and text fields. No hidden message extraction or content reads while locked."),13,True)
        else:
            self.text(group,self.tr("Только разрешённые локальные снимки. Секретные и скрытые уведомления исключены.","Only permitted local snapshots. Secret and hidden notifications excluded."),13,True)
        self.switch(self.tr("Согласие на сохранение","Consent to storage"),policy["consent"],self.set_consent,
                    account_independent=bool(self.state.get("product_capture") and policy["consent"]))
        if QA_BUILD or self.state.get("product_capture"):
            self.row_divider(group)
            recording_row=self.column()
            group.addView(recording_row,LinearLayout.LayoutParams(-1,-2))
            self._render_recording_control(recording_row)
        else:
            value,enabled=self._recording_control()
            self.switch(self.tr("Запись","Recording"),value,self.set_recording,enabled=enabled)
        group=self.settings_section(self.tr("Аккаунты","Accounts"))
        if self.state.get("product_capture"):
            self.text(group,self.tr("Уведомления без достоверного аккаунта сохраняются отдельно. Выбор конкретного аккаунта не ограничивает этот общий поток.",
                                   "Unattributed notifications are stored separately. Selecting a specific account does not filter this shared stream."),13,True)
            self.switch(self.account_label(UNKNOWN_ACCOUNT),UNKNOWN_ACCOUNT in policy["accounts"],
                        lambda v:self.members("accounts",UNKNOWN_ACCOUNT,v))
        for account in self.state["eligible"]:
            self.switch(self.account_display(account),account in policy["accounts"],lambda v,a=account:self.members("accounts",a,v))
        group=self.settings_section(self.tr("Категории и исключения","Categories and exclusions"))
        for k in sorted(CATEGORIES):
            self.switch(self.tr(*CATEGORY[k]),k in policy["categories"],lambda v,k=k:self.members("categories",k,v))
        self.switch(self.tr("Исключать архивные чаты","Exclude archived chats"),policy["exclude_archived"],lambda v:self.patch({"exclude_archived":v}))
        if self.state.get("product_capture"):
            self.text(group,self.tr("Архив и чат могут быть неизвестны. Для таких записей доступны исключения по отображаемому заголовку.",
                                   "Archive status and chat may be unknown. Unattributed records can be excluded by their displayed title."),13,True)
        self.setting_row(group,self.tr("Исключения","Exclusions"),len(policy["exclusions"]),self.exclusions)
        group=self.settings_section(self.tr("Срок и объём хранения","Retention and capacity"))
        retention_title=self.tr("Срок хранения","Retention")
        retention_choices=[(d,str(d)+self.tr(" дн."," days") if d is not None else self.tr("Бессрочно","Forever")) for d in (7,30,90,365,None)]
        retention_value=dict(retention_choices).get(policy["retention_days"],str(policy["retention_days"]))
        self.setting_row(group,retention_title,retention_value,
                         lambda:self.settings_choices(retention_title,retention_choices,policy["retention_days"],"retention_days"))
        limit_title=self.tr("Лимит записей","Record limit")
        limit_choices=[(n,str(n)) for n in (5000,10000,20000,50000,100000)]
        self.setting_row(group,limit_title,str(policy["limit"]),
                         lambda:self.settings_choices(limit_title,limit_choices,policy["limit"],"limit"))
        self.switch(self.tr("Защита избранного","Protect favorites"),policy["protect_favorites"],lambda v:self.patch({"protect_favorites":v}))
        group=self.settings_section(self.tr("Конфиденциальность","Privacy"))
        self.text(group,self.tr("Обязательное шифрование","Mandatory encryption")+" · AES-GCM / Android Keystore",14,True)
        self._screen_privacy_notice(group)
        self.switch(self.tr("Скрывать текст в списках","Hide list text"),options["hide_text"],lambda v:self.patch({"hide_text":v}))
        self.switch(self.tr("Защищённый вход","Protected entry"),options["lock_enabled"],lambda v:self.authenticate(True) if v else self.patch({"lock_enabled":False}))
        if options["lock_enabled"]:
            self.setting_row(group,self.tr("Заблокировать","Lock"),"",self.lock_now)
        group=self.settings_section(self.tr("Данные и резервные копии","Data and backups"))
        self.text(group,self.tr("Записей: ","Records: ")+str(self.state["count"])+" · "+str(self.state["size_bytes"])+" B",14,True)
        self.setting_row(group,self.tr("Очистка истории","Clear history"),"",self.clear_page)
        for account in self.state.get("inactive_accounts",[]):
            self.setting_row(group,self.tr("Удалить локальные данные: ","Clear logged-out data: ")+self.account_label(account),"",
                             lambda a=account:self.clear_inactive_account(a))
        self.setting_row(group,self.tr("Экспорт с паролем","Encrypted export"),"",lambda:self.pick(True))
        self.setting_row(group,self.tr("Импорт с паролем","Encrypted import"),"",lambda:self.pick(False))
        self.setting_row(group,self.tr("Сброс настроек","Reset settings"),"",self.reset_settings)
        self.settings_group=None
        if QA_BUILD and MANUAL_QA:
            return
        group=self.settings_section(self.tr("Диагностика","Diagnostics"))
        diagnostic=product_diagnostics(self.state)
        content=json.dumps(diagnostic,ensure_ascii=False,indent=2)
        self.text(group,content,12,True)
        self.button(group,self.tr("Скопировать диагностику","Copy diagnostics"),lambda:copy_sensitive(content))
        self.settings_group=None

    def product_settings(self):
        self.shell(self.tr("Настройки","Settings"),tabs=False)
        self.settings_progress_label()
        self.settings_section(self.tr("Уведомления","Notifications"))
        self._bound_switch(self.tr("Скрывать текст","Hide text"),"options","hide_text",lambda v:self.patch({"hide_text":v}))
        group=self.settings_section(self.tr("История","History"))
        self.setting_row(group,self.tr("Статистика","Statistics"),"",lambda:self._product_open("statistics"))
        self.setting_row(group,self.tr("Очистить историю","Clear history"),str(self.state.get("local_count",self.state["count"])),self.product_clear)
        self.settings_group=None
        self.text(self.body,"Rewind 1.0.0",13,True)
        self.animate_content(self.body,slide=True)

    def product_clear(self):
        def preview(data):
            message=self.tr("Удалить всю локальную историю, включая записи вышедших аккаунтов? Это действие необратимо.","Delete all local history, including records from logged-out accounts? This cannot be undone.")
            message+="\n"+self.tr("Количество: ","Count: ")+str(data["total"])
            def clear():
                def done(_):
                    self.subpage="settings"
                    self.refresh()
                def failed(code):
                    if code=="history_changed":
                        self.say(self.tr("История изменилась. Подтвердите новое количество.","History changed. Confirm the new count."))
                        self.subpage="settings"
                        self.refresh()
                    else:
                        self.error(code)
                self.request("clear",{"all_accounts":True,"all_local":True,"confirmed":True,"expected_count":data["total"]},done,failed)
            self.confirm(message,clear)
        self.request("clear_preview",{},preview)

    def _product_account_filters(self,group):
        self.setting_row(group,self.tr("Все аккаунты","All accounts"),"✓" if not self.filters.get("account") else "",
                         lambda:self.product_filter("account",None))
        for account in self.state.get("eligible",()):
            title=self.account_display(account)
            self.setting_row(group,title,"✓" if self.filters.get("account")==account else "",
                             lambda a=account:self.product_filter("account",a),avatar_title=title.splitlines()[0])

    def product_account_settings(self):
        self.shell(self.tr("Аккаунты","Accounts"),tabs=False)
        group=self.surface(self.body,True)
        if len(self.state.get("eligible",()))>1:
            self._product_account_filters(group)
        self.text(group,self.tr("Записи без определённого аккаунта остаются в общей истории.",
            "Unattributed notifications remain in the shared history."),13,True)
        self.animate_content(self.body,slide=True)

    def show_consent(self):
        self.consent_dismissed=False
        self.refresh()

    def category_settings(self):
        if self.product_ui():
            self._product_open("settings")
            return
        self.serial+=1
        self.subpage="category_settings"
        self.shell(self.tr("Категории","Categories"),tabs=False)
        self.settings_progress_label()
        policy=self.state["policy"]
        group=self.settings_section(self.tr("Сохранять уведомления","Save notifications"))
        for key in ("personal","group","channel","service","unknown"):
            name=self.tr(*CATEGORY[key]) if key!="unknown" else self.tr("Без категории","No category")
            self._bound_switch(name,"policy","categories",lambda v,k=key:self.members("categories",k,v),member=key)
        self.text(group,self.tr("Новые уведомления определяются как служебные или без категории. Личные, группы и каналы применяются к ранее сохранённым или импортированным записям.",
                                 "New notifications are classified as service or uncategorized. Personal, groups and channels apply to previously saved or imported records."),13,True)
        self.settings_group=None
        self.animate_content(self.body,slide=True)

    def account_label(self, account):
        if account==UNKNOWN_ACCOUNT:
            if self.product_ui():
                return self.tr("Без привязки к аккаунту","Not linked to an account")
            return self.tr("Неизвестный аккаунт","Unattributed account")
        # Keep distinct ordinals within the visible session; do not persist a
        # new identity mapping or expose a raw account ID in widget text.
        labels=getattr(self,"_account_labels",None)
        if labels is None:
            labels=self._account_labels={}
        for group in (self.state.get("eligible",()),self.state.get("inactive_accounts",()),
                      self.state.get("policy",{}).get("accounts",()),
                      [item[0] for item in self.state.get("policy",{}).get("exclusions",())],
                      (account,)):
            for identity in sorted(set(group)):
                if identity not in labels:
                    labels[identity]=len(labels)+1
        label=self.tr("Аккаунт ","Account ")+str(labels[account])
        if account==self.state.get("active"):
            label+=self.tr(" (текущий)"," (current)")
        elif account in self.state.get("inactive_accounts",()):
            label+=self.tr(" (неактивный)"," (logged out)")
        return label

    def clear_inactive_account(self,account):
        def inactive():
            return (account in self.state.get("inactive_accounts",())
                    and account not in self.state.get("eligible",()))
        if not inactive():
            return
        label=self.account_label(account)
        def remove():
            if inactive():
                self.request("clear_inactive",{"inactive":account,"confirmed":True},self.changed)
        self.confirm(self.tr("Удалить локальные записи: ","Delete local records for: ")+label+"?",remove)

    def qa_diagnostics_link(self):
        if QA_BUILD and MANUAL_QA:
            self.button(self.body,self.tr("QA-диагностика","QA diagnostics"),self.qa_diagnostics_page)

    def qa_diagnostics_page(self):
        if not (QA_BUILD and MANUAL_QA):
            return
        self.history_results=None
        self.stats_box=None
        self.stats_controls=None
        self.subpage="qa_diagnostics"
        self.shell(self.tr("QA-диагностика","QA diagnostics"),self.tr("Экспериментальная сборка · не релиз","Experimental build · not a release"),False)
        content=self.controller.qa_report()
        if content is None:
            self.text(self.body,self.tr("Диагностика недоступна","Diagnostics unavailable"))
            return
        self.text(self.body,self.tr("Только агрегаты текущего запуска. Кандидаты до проверки маркера не являются сохранёнными уведомлениями. Нулевые выборки не подтверждают производительность.","Current-session aggregates only. Pre-marker candidates are not stored notifications. Empty samples are not performance evidence."),14,True)
        self.button(self.body,self.tr("Обновить отчёт","Refresh report"),self.qa_diagnostics_page)
        def copy():
            try:
                copy_sensitive(content)
                self.say(self.tr("Отчёт скопирован","Report copied"))
            except Exception as exc:
                self.ui_failure("diagnostics",exc)
        self.button(self.body,self.tr("Скопировать отчёт","Copy report"),copy)
        report=json.loads(content)
        runtime=report["runtime"]
        states=report["states"]
        counters=report["counters"]
        self.text(self.body,self.tr("Среда и запуск","Environment and startup"),19)
        self.text(self.body,"exteraGram: "+runtime["client"]+" / "+str(runtime["client_code"])+"\nPlugin SDK: "+runtime["sdk"]+"\nAndroid: "+runtime["android"]+" / API "+str(runtime["api"])+"\nABI: "+runtime["abi"]+" · 64-bit: "+str(runtime["process_64bit"]),14)
        self.text(self.body,self.tr("Совместимость и подпись: ","Environment and signature: ")+(self.tr("соответствуют","match") if report["environment_matches"] else self.tr("не подтверждены","not confirmed")),14)
        for key,names in (("initialization",("Инициализация","Initialization")),("drawer",("Боковое меню","Drawer")),("capture",("Захват","Capture")),("account_scope",("Область аккаунтов","Account scope")),("recording",("Запись","Recording")),("keystore",("Keystore","Keystore")),("storage",("Хранилище","Storage"))):
            self.text(self.body,self.tr(*names)+": "+states[key],14)
        self.text(self.body,self.tr("Разрешённых пар: ","Configured pairs: ")+str(report["configured_pair_count"]),14)
        self.text(self.body,self.tr("Регистрация хуков","Hook registration"),19)
        for name in ("scope","formatter","holder","post"):
            self.text(self.body,name+": "+self.tr("успешно ","registered ")+str(counters["hook_"+name+"_registered"])+" · "+self.tr("ошибки ","failed ")+str(counters["hook_"+name+"_failed"])+"\n"+self.tr("Вызовы до/после: ","Callbacks before/after: ")+str(counters["hook_"+name+"_before"])+"/"+str(counters["hook_"+name+"_after"]),14)
        self.text(self.body,self.tr("События текущего запуска","Current-session events"),19)
        for key,names in (("candidate_detected",("Кандидаты","Candidates")),("publication_confirmed",("Подтверждённая публикация до проверки маркера","Publication confirmed before marker check")),("marker_verified",("Маркер подтверждён","Marker verified")),("candidate_submitted",("Принято в очередь","Queued")),("saved",("Сохранено","Saved")),("candidate_rejected",("Отклонено до сохранения","Rejected before persistence")),("duplicate",("Дубликаты","Duplicates")),("excluded",("Отменено/исключено при записи","Cancelled/excluded at write")),("capacity",("Лимит","Capacity"))):
            self.text(self.body,self.tr(*names)+": "+str(counters[key]),14)
        self.text(self.body,self.tr("Проверка системной публикации","System publication verification"),19)
        for key in ("verification_queued","verification_started","active_not_found","active_invalid","active_time_mismatch","active_identity_mismatch","active_match","active_clock_rollback"):
            self.text(self.body,key+": "+str(counters[key]),13,True)
        self.text(self.body,self.tr("Жизненный цикл записи","Recording lifecycle"),19)
        for key in ("binding_started","binding_stopped","recording_stop_requested","recording_stop_committed"):
            self.text(self.body,key+": "+str(counters[key]),13,True)
        self.text(self.body,self.tr("Причины отказов и ошибки","Rejection reasons and errors"),19)
        reasons=[key+": "+str(value) for key,value in counters.items() if value and (key.startswith("rejected_") or key.endswith(("_error","_exception","_failed","_full")) or key=="binding_incompatible")]
        self.text(self.body,"\n".join(reasons) if reasons else self.tr("Нет зарегистрированных причин","No recorded reasons"),14,True)
        self.text(self.body,self.tr("Измерения последних 128 операций","Measurements of last 128 operations"),19)
        for key,metric in report["performance_last_128"].items():
            details=("n="+str(metric["samples"])+" · P95 "+str(metric["p95_ms"])+" ms · max "+str(metric["max_ms"])+" ms") if metric["samples"] else self.tr("нет измерений","not measured")
            self.text(self.body,key+": "+details,13,True)

    def members(self,key,item,value):
        items=set(self.state["policy"][key])
        items.add(item) if value else items.discard(item)
        self.patch({key:sorted(items)})

    def exclusions(self):
        self.serial+=1
        self.subpage="exclusions"
        self.shell(self.tr("Исключения","Exclusions"),tabs=False)
        self.settings_progress_label()
        current=self.state["active"]
        items=self.state["policy"]["exclusions"]
        if self.product_ui():
            self.text(self.body,self.tr("Чтобы исключить источник, откройте его уведомление в истории и выберите исключение в дополнительных действиях.",
                                        "To exclude a source, open its notification in History and select exclusion in more actions."),14,True)
            for index,item in enumerate(items,1):
                self.setting_row(self.body,self.tr("Исключение ","Exclusion ")+str(index),
                                 self.tr("Удалить","Remove"),
                                 lambda i=item:self.patch({"exclusions":[x for x in items if x!=i]}))
            self.animate_content(self.body,slide=True)
            return
        for item in items:
            label=item[1]
            if item[0]==UNKNOWN_ACCOUNT:
                label=self.tr("Без заголовка","No title") if label==UNKNOWN_SOURCE else self.tr("Источник ","Source ")+label[-12:]
            self.button(self.body,self.account_label(item[0])+" / "+label+" ×",lambda i=item:self.patch({"exclusions":[x for x in items if x!=i]}))
        dialog=self.field(self.body,self.tr("ID чата текущего аккаунта","Current account chat ID"))
        def add():
            value=str(dialog.getText()).strip()
            if not value:
                return
            item=[current,value]
            self.patch({"exclusions":items if item in items else items+[item]})
        self.button(self.body,self.tr("Добавить","Add"),add)

    def reset_settings(self):
        self.confirm(self.tr(
            "Вернуть настройки записи и хранения к значениям по умолчанию? Срок хранения и лимит могут удалить часть старых записей. Защищённый вход не изменится.",
            "Reset recording and storage settings to defaults? The retention period and record limit may remove some old records. Protected entry will not change."),
            lambda:self.patch(dict(Policy().to_dict(),hide_text=False)))

    def clear_page(self,scope=None):
        self.serial+=1
        self.subpage="clear"
        scope={} if scope is None else dict(scope)
        self.shell(self.tr("Очистка истории","Clear history"),tabs=False)
        self.text(self.body,self.tr("Аккаунты","Accounts"),18)
        product=self.state.get("product_capture")
        choices=[({},self.tr("Текущий и неизвестные","Current and unattributed") if product else self.tr("Текущий аккаунт","Current account")),
                 ({"all_accounts":True},self.tr("Все разрешённые и неизвестные","All allowed and unattributed") if product else self.tr("Все разрешённые активные аккаунты","All allowed active accounts"))]
        if product:
            choices.append(({"all_accounts":True,"account":UNKNOWN_ACCOUNT},self.account_label(UNKNOWN_ACCOUNT)))
        for account in self.state["eligible"]:
            if account!=self.state["active"] and account in self.state["policy"]["accounts"]:
                choices.append(({"all_accounts":True,"account":account},self.account_label(account)))
        for value,name in choices:
            self.button(self.body,("● " if value==scope else "")+name,lambda v=value:self.clear_page(v))
        selected=next(name for value,name in choices if value==scope)
        self.text(self.body,self.tr(
            "Данные вышедших аккаунтов не входят в эту область. Для них используйте отдельную очистку в настройках.",
            "Logged-out accounts are not included in this scope. Use their separate cleanup in Settings."),14,True)
        for params,labels in (({},("Вся история в выбранной области","All history in selected scope")),
                              ({"category":"service"},("Служебные","Service")),
                              ({"viewed":False},("Непросмотренные","Unviewed"))):
            self.button(self.body,self.tr(*labels),lambda p=params:self.clear_action(dict(scope,**p),selected))
        self.text(self.body,self.tr("Старше выбранной даты","Older than selected date"),18)
        cutoff=self.field(self.body,"YYYY-MM-DD",(datetime.now()-timedelta(days=30)).date().isoformat())
        def before():
            day=datetime.strptime(str(cutoff.getText()).strip(),"%Y-%m-%d")
            self.clear_action(dict(scope,before_ms=int(day.timestamp()*1000)),selected)
        self.button(self.body,self.tr("Проверить и очистить","Preview and clear"),before)

    def clear_action(self,params,scope_label):
        query=dict(params,limit=1)
        if "before_ms" in query:
            query["end_ms"]=query.pop("before_ms")
        def preview(data):
            message=(self.tr("Область: ","Scope: ")+scope_label+"\n"
                     +self.tr("Найдено на момент проверки: ","Matching records at preview: ")+str(data["total"])+"\n"
                     +self.tr("Удалить записи по этому условию, включая избранные?","Delete records matching this condition, including favorites?"))
            self.confirm(message,lambda:self.request("clear",dict(params,confirmed=True),self.changed))
        self.request("query",query,preview)

    def _action_context(self):
        context=self.controller.account_context()
        if not self.alive or not self.visible:
            return None
        if (self.visible_scope!=context or self.state.get("account_revision")!=context[3]
                or not context[2]):
            self._discard_external_requests()
            self.reset_private()
            self.refresh()
            return None
        return context

    def _activity_code(self):
        # Never reuse a request code in this fragment. A late result must
        # not consume a replacement credential or document request.
        code=self.next_activity_code
        if code>32767:
            raise RuntimeError("activity_request_limit")
        self.next_activity_code+=1
        return code

    def authenticate(self,enable,*,cleanup=False):
        if self.auth_token is not None or self.pending_picker is not None:
            return
        context=self._action_context()
        if context is None:
            return
        token=None
        try:
            intent=credential_intent()
            code=self._activity_code()
            token=self.controller.begin_auth(enable,cleanup=cleanup,expected_context=context)
            self.auth_token=token
            self.auth_request_code=code
            self.java.startActivityForResult(intent,code)
        except Exception as exc:
            self.auth_token=None
            self.auth_request_code=None
            if token is not None:
                self.controller.cancel_auth(token)
            self.ui_failure("auth",exc)

    def pick(self,export):
        if self.pending_picker is not None or self.auth_token is not None:
            return
        context=self._action_context()
        if context is None or context[0] is None:
            return
        intent=Intent(Intent.ACTION_CREATE_DOCUMENT if export else Intent.ACTION_OPEN_DOCUMENT)
        intent.addCategory(Intent.CATEGORY_OPENABLE)
        intent.setType("application/octet-stream" if export else "*/*")
        if export:
            intent.putExtra(Intent.EXTRA_TITLE,"Rewind-QA.rewind" if QA_BUILD else "Rewind.rewind")
        code=self._activity_code()
        self.pending_picker=(code,EXPORT if export else IMPORT,context)
        try:
            self.java.startActivityForResult(intent,code)
        except Exception:
            self.pending_picker=None
            raise

    @joverload("onActivityResultFragment",["int","int","android.content.Intent"])
    def onActivityResultFragment(self,requestCode,resultCode,data):
        try:
            self._activity_result(requestCode,resultCode,data)
        except Exception as exc:
            self.ui_failure("lifecycle",exc)

    def _activity_result(self,requestCode,resultCode,data):
        if requestCode==self.auth_request_code:
            token,self.auth_token=self.auth_token,None
            self.auth_request_code=None
            if token:
                def auth_result(reply):
                    try:
                        if reply.get("ok") and self.visible:
                            self.render(reply["data"])
                        else:
                            self.refresh()
                    except Exception as exc:
                        self.ui_failure("auth",exc)
                self.controller.complete_auth(token,resultCode==Activity.RESULT_OK,auth_result)
            return
        if self.pending_picker is not None and requestCode==self.pending_picker[0]:
            pending,self.pending_picker=self.pending_picker,None
            if pending[2]==self.controller.account_context() and resultCode==Activity.RESULT_OK and data is not None and data.getData() is not None:
                uri=str(data.getData().toString())
                if uri.startswith("content://"):
                    self.pending_document=(pending[1],uri,pending[2])
                    self.refresh()
            return
        if AUTH<=requestCode<self.next_activity_code:
            return
        super().onActivityResultFragment(requestCode,resultCode,data)

    def password_page(self):
        document=self.pending_document
        code,uri,context=document
        if context!=self.controller.account_context():
            self.pending_document=None
            self.go_back()
            return
        self.shell(self.tr("Резервная копия","Backup"),tabs=False)
        self.subpage="backup"
        if self.backup_inflight:
            self.text(self.body,self.tr("Обработка…","Processing…"),14,True)
            self.button(self.body,self.tr("Подтвердить","Confirm"),lambda:None,enabled=False)
            self.button(self.body,self.tr("Отмена","Cancel"),self.cancel_backup)
            return
        password=self.field(self.body,self.tr("Пароль, минимум 8 байт","Password, at least 8 bytes"),password=True)
        if self.state.get("product_capture"):
            self.text(self.body,self.tr("Текущий аккаунт и записи без достоверного аккаунта. При импорте действуют выбранные категории и исключения. Файловый провайдер выбран вами.",
                                       "Current account and unattributed records. Import respects selected categories and exclusions. The file provider is your choice."),14,True)
        else:
            self.text(self.body,self.tr("Только выбранный аккаунт. Файловый провайдер выбран вами.","Current account only. The file provider is your choice."),14,True)
        if code==EXPORT:
            self.text(self.body,self.tr("При отмене или сбое может остаться неполный зашифрованный файл. Удалите его вручную.","Cancellation or failure may leave an incomplete encrypted file. Delete it manually."),14,True)
        def apply():
            if self.backup_inflight or self.pending_document is not document:
                return
            if context!=self.controller.account_context():
                password.setText("")
                self.cancel_backup()
                return
            secret=str(password.getText())
            password.setText("")
            self.backup_inflight=True
            attempt=self.backup_attempt=object()
            self.password_page()
            def completed(_):
                if self.backup_attempt is attempt:
                    self.backup_inflight=False
                    self.backup_attempt=None
                    self.say(self.tr("Резервная копия обработана","Backup processed"))
                    self.go_back()
            def failed(error):
                if self.backup_attempt is attempt:
                    self.backup_inflight=False
                    self.backup_attempt=None
                    self.password_page()
                    self.error(error)
            self.request("backup_export" if code==EXPORT else "backup_import",
                {"uri":uri,"password":secret,"confirmed":True},completed,failed)
        self.button(self.body,self.tr("Подтвердить","Confirm"),apply)
        self.button(self.body,self.tr("Отмена","Cancel"),self.cancel_backup)

    def cancel_backup(self):
        self.pending_document=None
        self.go_back()
