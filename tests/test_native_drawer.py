"""Host view model of the exact 13.2.2 drawer row integration."""
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import Mock

from plugin.src.rewind_drawer import NativeDrawer


class Row:
    def __init__(self, _context=None, button_id=0, tag=None):
        self.tag = tag
        self.button_id = button_id
        self.parent = None
        self.listener = None
        self.item = None

    def getParent(self):
        return self.parent

    def getTag(self):
        return self.tag

    def setTag(self, tag):
        self.tag = tag

    def setMenuItem(self, button_id, account, icon, title):
        self.button_id = button_id
        self.item = (account, icon, title)

    def setOnClickListener(self, listener):
        self.listener = listener


class Container:
    def __init__(self, *rows):
        self.rows = []
        for row in rows:
            self.addView(row, len(self.rows))

    def getChildCount(self):
        return len(self.rows)

    def getChildAt(self, index):
        return self.rows[index]

    def addView(self, row, index):
        self.rows.insert(index, row)
        row.parent = self

    def removeViewAt(self, index):
        self.rows.pop(index).parent = None

    def removeView(self, row):
        self.removeViewAt(self.rows.index(row))


class Ref:
    def __init__(self, row):
        self.get = weakref.ref(row)


class NativeDrawerTests(unittest.TestCase):
    def make_drawer(self, dispatch=None):
        self.events = []
        plugin = Mock()
        drawer = NativeDrawer(plugin, dispatch or (lambda callback: callback()),
                              "Rewind", "rewind.open", lambda: self.events.append("open"))
        drawer._container_field = SimpleNamespace(get=lambda menu: menu.container)
        drawer._close_field = SimpleNamespace(get=lambda menu: menu.close)
        drawer._id_field = SimpleNamespace(getInt=lambda row: row.button_id)
        drawer._row_owner = SimpleNamespace(isInstance=lambda child: isinstance(child, Row))
        drawer._settings_id = 10
        drawer._icon = 111
        drawer._row_class = Row
        drawer._cast = lambda _cls, obj: obj
        drawer._linear = Container
        drawer._runnable = object
        drawer._weak = Ref
        drawer._listener = lambda fn: fn
        drawer._on_ui = lambda: True
        drawer._cleanup_dispatch = drawer.dispatch
        drawer._active = True
        drawer._handle = object()
        return drawer

    def menu(self, *rows):
        return SimpleNamespace(container=Container(*rows), getContext=lambda: None,
                               close=SimpleNamespace(run=lambda: self.events.append("close")))

    def test_insert_after_settings_and_preserve_host_order(self):
        drawer = self.make_drawer()
        before, settings, ghost, after = [Row(button_id=n) for n in (1, 10, 2, 3)]
        menu = self.menu(before, settings, ghost, after)
        drawer._insert(menu, 4)
        row = menu.container.rows[2]
        self.assertEqual(menu.container.rows, [before, settings, row, ghost, after])
        self.assertEqual(row.item, (4, 111, "Rewind"))
        self.assertEqual(row.button_id, -2147483648)
        old_click=row.listener
        row.listener(None)
        self.assertEqual(self.events, ["close", "open"])
        drawer._insert(menu, 5)
        replacement = menu.container.rows[2]
        self.assertIsNot(replacement, row)
        self.assertEqual(menu.container.rows, [before, settings, replacement, ghost, after])
        self.assertEqual(replacement.item[0], 5)
        self.assertIsNone(row.getParent())
        self.assertIsNone(row.listener)
        old_click(None)
        self.assertEqual(self.events, ["close", "open"])

    def test_hidden_settings_adds_only_own_row(self):
        drawer = self.make_drawer()
        unrelated = Row(button_id=6)
        menu = self.menu(unrelated)
        drawer._insert(menu, 0)
        self.assertEqual(len(menu.container.rows), 2)
        self.assertIs(menu.container.rows[0], unrelated)

    def test_unload_removes_only_owned_rows_and_disables_old_click(self):
        queue = []
        drawer = self.make_drawer(queue.append)
        drawer._on_ui = lambda: False
        settings, other = Row(button_id=10), Row(button_id=8)
        menu = self.menu(settings, other)
        drawer._insert(menu, 0)
        old_row = menu.container.rows[1]
        old_click = old_row.listener
        handle = drawer._handle
        drawer.stop()
        drawer.plugin.unhook_method.assert_called_once_with(handle)
        old_click(None)
        self.assertFalse(self.events)
        drawer._insert(menu, 0)
        self.assertIs(menu.container.rows[1], old_row)
        # A new generation can insert before the old async cleanup runs.
        replacement = self.make_drawer()
        replacement._insert(menu, 1)
        new_row = menu.container.rows[1]
        self.assertIsNot(new_row, old_row)
        queue.pop()()
        self.assertEqual(menu.container.rows, [settings, new_row, other])
        self.assertIsNone(old_row.listener)
        new_row.listener(None)
        self.assertEqual(self.events, ["close", "open"])

    def test_rebuild_and_multiple_containers_are_cleaned(self):
        drawer = self.make_drawer()
        first = self.menu(Row(button_id=10))
        second = self.menu(Row(button_id=10))
        drawer._insert(first, 0)
        first.container.removeViewAt(1)
        drawer._insert(first, 0)
        drawer._insert(second, 1)
        self.assertEqual(len(drawer._rows), 2)
        drawer.stop()
        self.assertEqual(first.container.getChildCount(), 1)
        self.assertEqual(second.container.getChildCount(), 1)


if __name__ == "__main__":
    unittest.main()
