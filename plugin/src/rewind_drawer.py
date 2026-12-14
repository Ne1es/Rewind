"""Native exteraGram 13.2.2 drawer row, independent of the Plugins block."""
import threading


class NativeDrawer:
    """Own only our inserted views and the exact drawer rebuild hook."""

    def __init__(self, plugin, dispatch, title, item_id, on_open):
        self.plugin = plugin
        self.dispatch = dispatch
        self.title = title
        self.tag = "rewind.native.drawer:" + item_id
        self.on_open = on_open
        self._lock = threading.RLock()
        self._active = False
        self._handle = None
        self._rows = []

    def start(self):
        from base_plugin import MethodHook
        from hook_utils import java_class
        from java import cast, dynamic_proxy, jclass
        from java.lang import Integer, Runnable
        from java.lang.ref import WeakReference
        from android.os import Handler, Looper
        from android_utils import OnClickListener
        from android.widget import LinearLayout

        prefix = "com.exteragram.messenger.drawer."
        owner = java_class(prefix + "DrawerMenuView")
        row_owner = java_class(prefix + "DrawerMenuItemView")
        drawer_owner = java_class(prefix + "DrawerContainer")
        fragment = java_class("org.telegram.ui.ActionBar.BaseFragment")
        if owner is None or row_owner is None or drawer_owner is None or fragment is None:
            return False
        method = owner.getDeclaredMethod("rebuildMenu", Integer.TYPE, fragment)
        method.setAccessible(True)
        self._container_field = owner.getDeclaredField("container")
        self._close_field = owner.getDeclaredField("onItemClick")
        self._id_field = row_owner.getDeclaredField("layoutButtonId")
        self._menu_field = drawer_owner.getDeclaredField("menuView")
        for field in (self._container_field, self._close_field, self._id_field, self._menu_field):
            field.setAccessible(True)
        self._menu_class = jclass(prefix + "DrawerMenuView")
        self._row_class = jclass(prefix + "DrawerMenuItemView")
        self._row_owner = row_owner
        self._settings_id = int(jclass(prefix + "MainMenuItem").SETTINGS.getId())
        self._icon = int(jclass("org.telegram.messenger.R$drawable").msg_recent)
        if not self._icon:
            return False
        self._cast = cast
        self._linear = LinearLayout
        self._runnable = Runnable
        self._weak = WeakReference
        self._listener = OnClickListener
        self._on_ui = lambda: Looper.myLooper() == Looper.getMainLooper()
        # SDK run_on_ui_thread binds its tasks to plugin lifetime and can
        # cancel them on unload. Removal must survive that cancellation.
        class Cleanup(dynamic_proxy(Runnable)):
            def __init__(self, callback):
                super().__init__()
                self.callback = callback

            def run(self):
                callback, self.callback = self.callback, None
                if callback is not None:
                    callback()

        def cleanup_dispatch(callback):
            if not Handler(Looper.getMainLooper()).post(Cleanup(callback)):
                raise RuntimeError("drawer_cleanup_queue_unavailable")

        self._cleanup_dispatch = cleanup_dispatch
        drawer = self

        class RebuildHook(MethodHook):
            def after_hooked_method(self, param):
                try:
                    if not param.hasThrowable() and drawer._on_ui():
                        drawer._insert(cast(drawer._menu_class, param.thisObject), int(param.args[0]))
                except Exception:
                    # Drawer operations must never break the host's UI.
                    drawer._record_failure()

        with self._lock:
            self._active = True
            try:
                self._handle = self.plugin.hook_method(method, RebuildHook())
            except Exception:
                self._active = False
                raise
            if self._handle is None:
                self._active = False
                return False
        try:
            self.dispatch(self._refresh_open_drawer)
        except Exception:
            # Every subsequent drawer opening rebuilds the menu.
            self._record_failure()
        return True

    def _record(self, code):
        controller=getattr(self.plugin,"_controller",None)
        if controller is not None:
            try:
                controller.capture_diagnostic(code)
            except Exception:
                pass

    def _record_failure(self):
        self._record("drawer_native_error")

    def _refresh_open_drawer(self):
        """Also cover activation while the existing drawer is already open."""
        try:
            if not self._active or not self._on_ui():
                return
            from org.telegram.messenger import UserConfig
            from org.telegram.ui import LaunchActivity
            activity = LaunchActivity.instance
            if activity is None or activity.drawerLayoutContainer is None:
                return
            drawer = activity.drawerLayoutContainer.getDrawerContainer()
            if drawer is None or not drawer.isDrawerOpen():
                return
            menu = self._cast(self._menu_class, self._menu_field.get(drawer))
            self._insert(menu, int(UserConfig.selectedAccount))
        except Exception:
            self._record_failure()

    def _insert(self, menu, account):
        with self._lock:
            if not self._active:
                return
            container = self._cast(self._linear, self._container_field.get(menu))
            if container is None:
                return
            # A rebuild replaces the old children. Keep only live attached
            # rows, and remove any stale row with our own stable marker.
            self._rows = [ref for ref in self._rows if self._attached(ref)]
            position = None
            for index in range(container.getChildCount() - 1, -1, -1):
                child = container.getChildAt(index)
                if str(child.getTag()) == self.tag:
                    child.setOnClickListener(None)
                    container.removeViewAt(index)
            for index in range(container.getChildCount()):
                child = container.getChildAt(index)
                if self._row_owner.isInstance(child) and int(self._id_field.getInt(child)) == self._settings_id:
                    position = index + 1
                    break
            if position is None:
                position = container.getChildCount()
            row = self._row_class(menu.getContext())
            # Integer.MIN_VALUE is the native class's default ID; only
            # ARCHIVE and FEED IDs receive host unread counters.
            row.setMenuItem(-2147483648, account, self._icon, self.title)
            row.setTag(self.tag)
            close = self._close_field.get(menu)
            if close is not None:
                close = self._cast(self._runnable, close)

            ref = self._weak(row)
            def clicked(_):
                with self._lock:
                    if not self._active or not self._attached(ref):
                        return
                    try:
                        if close is not None:
                            close.run()
                        self.on_open()
                    except Exception:
                        self._record_failure()

            row.setOnClickListener(self._listener(clicked))
            # Record ownership before insertion, so unload can clean up even
            # if a native add operation raises after attaching the row.
            self._rows.append(ref)
            container.addView(row, position)
            self._record("drawer_native_inserted")

    def _attached(self, ref):
        row = ref.get()
        return row is not None and self._cast(self._row_class, row).getParent() is not None

    def stop(self):
        with self._lock:
            self._active = False
            handle, self._handle = self._handle, None
            rows, self._rows = self._rows, []
        if handle is not None:
            try:
                self.plugin.unhook_method(handle)
            except Exception:
                self._record_failure()
        if not rows:
            return

        def remove():
            for ref in rows:
                try:
                    row = ref.get()
                    if row is not None:
                        row = self._cast(self._row_class, row)
                        row.setOnClickListener(None)
                        parent = row.getParent()
                        if parent is not None:
                            self._cast(self._linear, parent).removeView(row)
                except Exception:
                    self._record_failure()

        try:
            if self._on_ui():
                remove()
            else:
                self._cleanup_dispatch(remove)
        except Exception:
            self._record_failure()
