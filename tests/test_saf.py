"""Host mock of Android SAF chunk boundaries; no external file access."""
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import plugin.src.android_integration as integration
from plugin.src.rewind_core import QueryCancelled


class SafTests(unittest.TestCase):
    def setUp(self):
        self.cancelled=False
        self.stream=Mock()
        resolver=Mock()
        resolver.openInputStream.return_value=self.stream
        resolver.openOutputStream.return_value=self.stream
        self.resolver=resolver
        self.context=Mock()
        self.context.getContentResolver.return_value=resolver
        java=ModuleType("java")
        java.jbyte=object()
        java.jarray=lambda _:bytearray
        net=ModuleType("android.net")
        net.Uri=SimpleNamespace(parse=lambda x:x)
        modules=patch.dict(sys.modules,{"java":java,"android.net":net})
        modules.start()
        self.addCleanup(modules.stop)
        context=patch.object(integration,"app_context",return_value=self.context)
        context.start()
        self.addCleanup(context.stop)

    def test_cancel_before_open_does_not_touch_provider(self):
        for action in (lambda:integration.read_uri("content://test",cancelled=lambda:True),
                       lambda:integration.write_uri("content://test",b"x",cancelled=lambda:True)):
            with self.assertRaises(QueryCancelled):
                action()
        self.resolver.openInputStream.assert_not_called()
        self.resolver.openOutputStream.assert_not_called()

    def test_cancel_during_write_stops_before_next_chunk_and_closes(self):
        def write(_):
            self.cancelled=True
        self.stream.write.side_effect=write
        with self.assertRaises(QueryCancelled):
            integration.write_uri("content://test",b"x"*150000,cancelled=lambda:self.cancelled)
        self.assertEqual(self.stream.write.call_count,1)
        self.stream.flush.assert_not_called()
        self.stream.close.assert_called_once()

    def test_cancel_during_read_stops_before_next_chunk_and_closes(self):
        def read(_):
            self.cancelled=True
            return 65536
        self.stream.read.side_effect=read
        with self.assertRaises(QueryCancelled):
            integration.read_uri("content://test",cancelled=lambda:self.cancelled)
        self.assertEqual(self.stream.read.call_count,1)
        self.stream.close.assert_called_once()
