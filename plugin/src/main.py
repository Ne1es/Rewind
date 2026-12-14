"""Rewind plugin entry point for legacy and historical Elyx packages."""
import json
import threading

from base_plugin import BasePlugin, MenuItemData, MenuItemType, AppEvent
from ui.settings import Text

from .rewind_build import QA_BUILD, QA_ALLOWED_PAIRS, PLUGIN_NAME, MANUAL_QA


class RewindPlugin(BasePlugin):
    def on_plugin_load(self):
        self._menu_generation=object()
        self._screen=None
        self._menu=None
        self._drawer=None
        self._controller=None
        self._capture=None
        self._capture_deferred=False
        self._diagnostics=None
        self._dispatch=None
        self._selftest_lock=threading.RLock()
        self._selftest_token=None
        self._selftest_active=True
        manual_compatible=True
        extra={}
        if QA_BUILD and MANUAL_QA:
            from .qa_diagnostics import Diagnostics, runtime_environment, compatible_environment
            env=runtime_environment()
            self._diagnostics=Diagnostics(env,len(QA_ALLOWED_PAIRS))
            # Empty-pair QA archives contain no live capture module. This
            # invariant is known even before the controller starts.
            if not QA_ALLOWED_PAIRS:
                self._diagnostics.state("recording","off")
            manual_compatible=compatible_environment(env)
            extra=dict(qa_diagnostics=self._diagnostics)
        try:
            from android_utils import run_on_ui_thread
            self._dispatch=run_on_ui_thread
            from .android_security import open_storage
            from .android_integration import accounts,locale
            from .rewind_controller import JournalController
            if QA_BUILD:
                from .android_integration import read_uri,write_uri
                from .rewind_backup import AndroidBackupCrypto
                from .capture_adapter import CaptureAdapter
                extra.update(backup_backend=AndroidBackupCrypto(),file_reader=read_uri,file_writer=write_uri)
            else:
                from .active_notifications import ActiveNotificationCapture
        except Exception:
            if self._diagnostics is None:
                raise
            self._diagnostics.state("initialization","failed")
            self._diagnostics.state("recording","off")
            self._diagnostics.state("storage","not_started")
            self._diagnostics.count("startup_import_error")
            return
        try:
            self._controller=JournalController(open_storage,accounts,run_on_ui_thread,locale,
                                            allow_experimental_capture=QA_BUILD,qa_pairs=QA_ALLOWED_PAIRS,
                                            product_capture=not QA_BUILD,**extra)
        except Exception:
            if self._diagnostics is None:
                raise
            self._diagnostics.state("initialization","failed")
            self._diagnostics.state("recording","off")
            self._diagnostics.state("storage","not_started")
            self._diagnostics.count("startup_controller_error")
            return
        controller=self._controller
        try:
            capture_extra=dict(measure=self._diagnostics.measure) if self._diagnostics is not None else {}
            manual_accounts=True
            if self._diagnostics is not None and QA_ALLOWED_PAIRS and manual_compatible:
                try:
                    active,eligible=accounts()
                    participants={x for pair in QA_ALLOWED_PAIRS for x in pair}
                    manual_accounts=active in eligible and bool(eligible) and set(eligible)<=participants
                except Exception:
                    manual_accounts=False
            if not QA_BUILD:
                self._capture=ActiveNotificationCapture(self,controller.submit,controller.capture_ticket,
                    controller.capture_ticket_valid,controller.capture_diagnostic,controller.active_capture_allowed)
                controller.defer_product_capture(self._capture)
                self._capture_deferred=True
                status="active_capture_ready"
            else:
                self._capture=CaptureAdapter(self,controller.submit,controller.capture_ticket,controller.capture_ticket_valid,controller.capture_diagnostic,**capture_extra)
            if QA_BUILD and QA_ALLOWED_PAIRS and manual_compatible and manual_accounts:
                controller.defer_experimental_capture(self._capture)
                self._capture_deferred=True
                status="experimental_capture_ready"
            elif QA_BUILD:
                status=self._capture.start(runtime_evidence=False)
            if self._diagnostics is not None:
                if not QA_ALLOWED_PAIRS:
                    status="manual_unbound"
                elif not manual_compatible:
                    status="manual_environment_blocked"
                elif not manual_accounts:
                    status="manual_account_blocked"
            # Registration sets the product's initial status. Do not overwrite
            # a worker that has already resumed a persisted recording policy.
            if QA_BUILD:
                controller.set_capture_status(status)
        except Exception:
            controller.set_capture_status("blocked_capture_binding")
            if self._diagnostics is not None:
                self._diagnostics.count("binding_exception")
            if self._capture is not None:
                self._capture.stop()
        self._register_open_menu()
        if self._diagnostics is not None:
            self._diagnostics.state("drawer","registered" if self._drawer is not None or self._menu is not None else "failed")
            self._diagnostics.state("initialization","loaded")

    def _open_from_menu(self,generation):
        if generation is getattr(self,"_menu_generation",None):
            self.open_screen()

    def _register_open_menu(self):
        generation=self._menu_generation
        item_id="rewind.qa.open" if QA_BUILD else "rewind.open"
        drawer=None
        try:
            from .rewind_drawer import NativeDrawer
            drawer=NativeDrawer(self,self._dispatch,PLUGIN_NAME,item_id,
                                lambda g=generation:self._open_from_menu(g))
            if drawer.start():
                self._drawer=drawer
                return
        except Exception:
            pass
        controller=getattr(self,"_controller",None)
        if controller is not None:
            controller.capture_diagnostic("drawer_native_binding_error")
        if drawer is not None:
            drawer.stop()
        # SDK 1.4.6.5 defines MAIN_MENU; DRAWER_MENU is the legacy
        # location which this client merges into MAIN_MENU. Register only
        # one stable ID. The host owns the visibility of its Plugins block.
        legacy=getattr(MenuItemType,"DRAWER_MENU",None)
        canonical=getattr(MenuItemType,"MAIN_MENU",None)
        locations=[location for location in (canonical,legacy) if location is not None]
        if len(locations)==2 and locations[0]==locations[1]:
            locations.pop()
        for location in locations:
            try:
                self._menu=self.add_menu_item(MenuItemData(menu_type=location,
                    text=PLUGIN_NAME,on_click=lambda _,g=generation:self._open_from_menu(g),
                    item_id=item_id,
                    icon="msg_recent",priority=0))
            except Exception:
                # Registration may have been partially applied by the host.
                # Don't risk adding a duplicate; the manager entry is intact.
                self._menu=None
                break
            if self._menu is not None:
                break

    def create_settings(self):
        generation=getattr(self,"_menu_generation",None)
        subtext="Открыть журнал / Open journal"
        if getattr(self,"_drawer",None) is None:
            subtext="Открыть журнал. Для пункта в боковом меню включите блок «Плагины» в настройках меню exteraGram. / Open journal. Enable the Plugins block in exteraGram menu settings."
        items=[Text(text=PLUGIN_NAME,icon="msg_recent",
            subtext=subtext,
            on_click=lambda _,g=generation:self._open_from_menu(g))]
        if QA_BUILD and MANUAL_QA:
            items.append(Text(text="Скопировать QA-диагностику / Copy QA diagnostics",on_click=lambda _:self.copy_qa_report()))
            if not QA_ALLOWED_PAIRS:
                items.append(Text(text="Самопроверка и отчёт / Self-test and report",
                    subtext="Синтетические события, без чтения уведомлений / Synthetic fixtures, no notification access",
                    on_click=lambda _:self.run_qa_selftest()))
        return items

    def run_qa_selftest(self):
        """One explicit, bounded synthetic job. Never use the journal controller for fixtures."""
        if not (QA_BUILD and MANUAL_QA and not QA_ALLOWED_PAIRS):
            return
        lock=getattr(self,"_selftest_lock",None)
        dispatch=getattr(self,"_dispatch",None)
        if lock is None:
            return
        with lock:
            if not self._selftest_active or self._selftest_token is not None:
                return
            if dispatch is None:
                self.copy_qa_report(synthetic={"schema":1,"evidence":"synthetic_route_policy_repository_not_native_capture",
                        "live_capture":False,"result":"not_run","checks":{}})
                return
            token=object()
            self._selftest_token=token
        from .qa_diagnostics import show_notice

        def current():
            return (getattr(self,"_selftest_lock",None) is lock and self._selftest_active
                    and self._selftest_token is token)

        def release():
            with lock:
                if current():
                    self._selftest_token=None

        def work():
            with lock:
                if not current():
                    return
            try:
                from .qa_selftest import run_selftest
                result=run_selftest()
            except Exception:
                result={"schema":1,"evidence":"synthetic_route_policy_repository_not_native_capture",
                        "live_capture":False,"result":"fail","checks":{}}
            def finish():
                with lock:
                    if not current():
                        return
                    try:
                        self.copy_qa_report(synthetic=result)
                    except Exception:
                        try:
                            show_notice("Rewind QA: отчёт самопроверки недоступен / self-test report unavailable")
                        except Exception:
                            pass
                    finally:
                        self._selftest_token=None
            try:
                with lock:
                    if not current():
                        return
                dispatch(finish)
            except Exception:
                release()

        try:
            threading.Thread(target=work,name="Rewind synthetic self-test",daemon=True).start()
        except Exception:
            release()
            show_notice("Rewind QA: самопроверка не запущена / self-test failed to start")

    def copy_qa_report(self, *, synthetic=None):
        diagnostics=getattr(self,"_diagnostics",None)
        if diagnostics is None:
            return
        from .qa_diagnostics import copy_report,show_notice
        if synthetic is not None:
            # The self-test action must not call qa_report(): it refreshes
            # actual account metadata. Keep the existing session snapshot
            # explicitly marked as cached, without upgrading any evidence.
            combined=json.loads(diagnostics.report())
            if QA_BUILD and MANUAL_QA and not QA_ALLOWED_PAIRS:
                combined["states"]["recording"]="off"
            combined["diagnostic_snapshot"]="cached_session_no_account_refresh"
            combined["synthetic_selftest"]=synthetic
            content=json.dumps(combined,sort_keys=True,indent=2)
        else:
            controller=getattr(self,"_controller",None)
            try:
                content=controller.qa_report() if controller is not None else diagnostics.report()
                if type(content) is not str or not content:
                    raise RuntimeError("report_unavailable")
            except Exception as exc:
                diagnostics.count("report_snapshot_error")
                diagnostics.ui_stage("manager","skipped",exc)
                # Do not display stale account/recording state as verified.
                diagnostics.state("account_scope","unknown")
                diagnostics.state("recording","off" if QA_BUILD and MANUAL_QA and not QA_ALLOWED_PAIRS else "unknown")
                content=diagnostics.report()
        try:
            copy_report(content)
        except Exception as exc:
            diagnostics.count("report_copy_error")
            diagnostics.ui_failure("diagnostics",exc)
            message="Rewind QA: копирование не удалось / copy failed"
        else:
            message="Rewind QA: отчёт скопирован / report copied"
        try:
            show_notice(message)
        except Exception as exc:
            diagnostics.ui_stage("manager","skipped",exc)

    def open_screen(self):
        if getattr(self,"_controller",None) is None:
            if getattr(self,"_diagnostics",None) is not None:
                try:
                    from .qa_diagnostics import show_notice
                    show_notice("Rewind QA: инициализация не завершена. Скопируйте QA-диагностику в настройках плагина.")
                except Exception as exc:
                    self._diagnostics.ui_failure("manager",exc)
            return
        expected_controller=self._controller
        generation=getattr(self,"_menu_generation",None)
        def launch():
            controller=getattr(self,"_controller",None)
            if (controller is not expected_controller or controller is None
                    or generation is not getattr(self,"_menu_generation",None)):
                return
            screen=getattr(self,"_screen",None)
            if screen is not None and screen.alive:
                return
            try:
                from client_utils import get_last_fragment
                from .rewind_ui import RewindScreen
                parent=get_last_fragment()
                if parent is None:
                    raise RuntimeError("no_parent")
                screen=RewindScreen.new_instance(init_args=[controller])
                self._screen=screen
                if not parent.presentFragment(screen.java):
                    screen.alive=False
                    controller.close_session()
                    self._screen=None
                    raise RuntimeError("present_failed")
            except Exception as exc:
                self._screen=None
                if getattr(self,"_diagnostics",None) is not None:
                    self._diagnostics.ui_failure("manager",exc)
                try:
                    controller.close_session()
                except Exception as cleanup_error:
                    controller.qa_ui_stage("manager","skipped",cleanup_error)
                try:
                    from .android_security import app_context
                    from android.widget import Toast
                    Toast.makeText(app_context(),"Rewind: UI / SDK unavailable",Toast.LENGTH_LONG).show()
                except Exception as notice_error:
                    controller.qa_ui_stage("manager","skipped",notice_error)
        try:
            self._dispatch(launch)
        except Exception as exc:
            if getattr(self,"_diagnostics",None) is not None:
                self._diagnostics.ui_failure("manager",exc)

    def on_app_event(self,event):
        controller=getattr(self,"_controller",None)
        if controller is not None and event in (AppEvent.PAUSE,AppEvent.STOP):
            controller.suspend()
            screen=getattr(self,"_screen",None)
            if screen is not None and screen.alive:
                self._dispatch(screen.background)

    def on_plugin_unload(self):
        self._menu_generation=None
        drawer=getattr(self,"_drawer",None)
        self._drawer=None
        if drawer is not None:
            drawer.stop()
        lock=getattr(self,"_selftest_lock",None)
        if lock is not None:
            with lock:
                self._selftest_active=False
                self._selftest_token=None
        if getattr(self,"_diagnostics",None) is not None:
            self._diagnostics.state("initialization","unloaded")
        controller=getattr(self,"_controller",None)
        if controller:
            controller.set_capture_status("stopped")
        capture=getattr(self,"_capture",None)
        deferred=getattr(self,"_capture_deferred",False)
        if capture and not deferred:
            capture.stop()
        self._capture=None
        self._controller=None
        if controller:
            controller.stop()
        menu=getattr(self,"_menu",None)
        self._menu=None
        if menu:
            try:
                self.remove_menu_item(menu)
            except Exception:
                pass
        screen=getattr(self,"_screen",None)
        self._screen=None
        if screen is not None and screen.alive:
            # Invalidate callbacks immediately, then finish the native screen
            # before the SDK releases managed Java peers wherever possible.
            screen.alive=False
            screen.visible=False
            root=getattr(screen,"root",None)
            try:
                fragment=screen.java
            except Exception:
                fragment=None
            completed=threading.Event()
            def close():
                try:
                    if root is not None:
                        root.setVisibility(8)
                        root.removeAllViews()
                except Exception:
                    pass
                try:
                    screen.background()
                except Exception:
                    pass
                try:
                    if fragment is not None:
                        fragment.finishFragment()
                except Exception:
                    pass
                finally:
                    completed.set()
            try:
                from android.os import Looper
                if Looper.myLooper()==Looper.getMainLooper():
                    close()
                else:
                    # Exact SDK cleanup_context allows this task after stop.
                    # Bound the wait in case the main looper is busy.
                    self._dispatch(close)
                    completed.wait(0.25)
            except Exception:
                # The captured root/fragment are scoped to this old screen.
                # Never close a newly loaded instance.
                try:
                    self._dispatch(close)
                except Exception:
                    pass
