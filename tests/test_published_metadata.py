"""Optional, published-only metadata tests with strict Android API doubles."""
import base64
import struct
import sys
import unittest
import zlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from plugin.src import published_metadata as metadata
from plugin.src.capture_adapter import ActivePublicationProof, observed_snapshot
from plugin.src.active_notifications import ActiveNotificationCapture
from test_active_notifications import FakeAndroid, Posted


def png(width, height):
    def chunk(name, data):
        return (struct.pack(">I", len(data)) + name + data
                + struct.pack(">I", zlib.crc32(name + data)))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    pixels = (b"\x00" + b"\x11\x22\x33\xff" * width) * height
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(
        b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


class AvatarTests(unittest.TestCase):
    def setUp(self):
        class Bitmap:
            CompressFormat = SimpleNamespace(PNG=1)
            Config = SimpleNamespace(ARGB_8888=1)
            @staticmethod
            def createBitmap(w,h,_config): return Bitmap(w,h)
            def __init__(self, width, height):
                self.width, self.height = width, height
            def getWidth(self): return self.width
            def getHeight(self): return self.height
            def getByteCount(self): return self.width * self.height * 4
            @staticmethod
            def createScaledBitmap(_bitmap, width, height, _filter):
                return Bitmap(width, height)
            def compress(self, _format, _quality, stream):
                stream.data = png(self.width, self.height)
                return True

        class BitmapDrawable:
            def __init__(self, bitmap): self.bitmap = bitmap
            def getBitmap(self): return self.bitmap
            def setBounds(self,*args): pass
            def draw(self,canvas): pass

        class Stream:
            def size(self): return len(self.data)
            def toByteArray(self):
                return [byte if byte < 128 else byte - 256 for byte in self.data]

        self.bitmap = Bitmap
        self.drawable = BitmapDrawable
        self.stream = Stream
        def cast(cls, obj):
            if not isinstance(obj, cls):
                raise TypeError("not_bitmap")
            return obj
        scope = patch.dict(sys.modules, {
            "android.graphics": SimpleNamespace(Bitmap=Bitmap,Canvas=lambda bitmap:bitmap),
            "android.graphics.drawable": SimpleNamespace(BitmapDrawable=BitmapDrawable),
            "java": SimpleNamespace(cast=cast),
            "java.io": SimpleNamespace(ByteArrayOutputStream=Stream),
        })
        scope.start()
        self.addCleanup(scope.stop)

    def icon(self, width=128, height=64, kind=1):
        return SimpleNamespace(getType=lambda: kind, loadDrawable=Mock(
            return_value=self.drawable(self.bitmap(width, height))))

    def test_downscaled_published_bitmap_preserves_aspect(self):
        icon = self.icon()
        notification = SimpleNamespace(getLargeIcon=lambda: icon)
        encoded = metadata.published_avatar(notification, object(), lambda: True)
        self.assertEqual(base64.b64decode(encoded), png(64, 32))
        self.assertLessEqual(len(encoded), 32768)
        icon.loadDrawable.assert_called_once()

    def test_only_bitmap_icons_no_uri_or_resource_resolution(self):
        for kind in (2, 3, 4, 6):
            icon = self.icon(kind=kind)
            notification = SimpleNamespace(getLargeIcon=lambda: icon)
            self.assertEqual(metadata.published_avatar(notification, None, lambda: True), "")
            icon.loadDrawable.assert_not_called()

    def test_public_bubble_bitmap_fallback(self):
        icon=self.icon(kind=5)
        bubble=SimpleNamespace(getIcon=lambda:icon,isNotificationSuppressed=lambda:False)
        notification=SimpleNamespace(getLargeIcon=lambda:None,getBubbleMetadata=lambda:bubble)
        self.assertEqual(base64.b64decode(metadata.published_avatar(notification,None,lambda:True)),png(64,64))
        icon.loadDrawable.assert_called_once()
        bubble.isNotificationSuppressed=lambda:True
        self.assertEqual(metadata.published_avatar(notification,None,lambda:True),"")
        icon.loadDrawable.assert_called_once()

    def test_cancellation_prevents_icon_access_and_decode(self):
        icon = self.icon()
        getter = Mock(return_value=icon)
        notification = SimpleNamespace(getLargeIcon=getter)
        self.assertEqual(metadata.published_avatar(notification, None, lambda: False), "")
        getter.assert_not_called()
        decisions = iter((True, False))
        self.assertEqual(metadata.published_avatar(notification, None, lambda: next(decisions)), "")
        icon.loadDrawable.assert_not_called()

    def test_large_and_failed_bitmaps_fall_back(self):
        icon = self.icon(width=2049)
        notification = SimpleNamespace(getLargeIcon=lambda: icon)
        self.assertEqual(metadata.published_avatar(notification, None, lambda: True), "")
        icon = self.icon()
        notification = SimpleNamespace(getLargeIcon=lambda: icon)
        icon.loadDrawable.side_effect = RuntimeError("unavailable")
        self.assertEqual(metadata.published_avatar(notification, None, lambda: True), "")


class CaptureMetadataTests(unittest.TestCase):
    def setUp(self):
        self.android = FakeAndroid()
        self.saved = []
        self.allowed = True
        self.seen = {}
        self.avatar = Mock(return_value="")
        self.android.boundary.avatar = self.avatar
        def submit(snapshot, proof, ticket, *, receipt):
            self.saved.append((snapshot, proof))
            receipt.set_result("saved")
            return True
        self.capture = ActiveNotificationCapture(None, submit,
            lambda *args: args if self.allowed else None,
            lambda ticket, *args: self.allowed and ticket == args,
            lambda _: None, lambda: self.allowed)

    def scan(self):
        self.seen = self.capture.scan(self.android.boundary, 1000, self.seen, lambda: True)

    def test_no_avatar_for_refused_or_already_saved_observation(self):
        self.android.entries = [Posted(visibility=-1), Posted(key="ok")]
        self.scan()
        self.scan()
        self.assertEqual(len(self.saved), 1)
        self.avatar.assert_called_once()
        self.allowed = False
        self.android.entries = [Posted(key="new")]
        self.scan()
        self.avatar.assert_called_once()

    def test_revocation_during_avatar_prevents_submission(self):
        self.android.entries = [Posted()]
        def revoke(_candidate, allowed):
            self.assertTrue(allowed())
            self.allowed = False
            self.assertFalse(allowed())
            return ""
        self.avatar.side_effect = revoke
        self.scan()
        self.assertFalse(self.saved)

    def test_failed_avatar_does_not_drop_text(self):
        self.android.entries = [Posted()]
        self.avatar.side_effect = RuntimeError("unavailable")
        self.scan()
        self.assertEqual(len(self.saved), 1)

    def test_optional_category_changes_do_not_duplicate_same_content(self):
        self.android.entries = [Posted()]
        original = self.android.boundary.candidate
        classification = ["group"]
        def candidate(*args):
            return replace(original(*args), category=classification[0])
        self.android.boundary.candidate = candidate
        self.scan()
        classification[0] = "unknown"
        self.scan()
        classification[0] = "channel"
        self.scan()
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(self.saved[0][0].category, "group")


class AvatarProofTests(unittest.TestCase):
    def test_image_bound_to_proof_but_not_revision(self):
        args = ("a"*64, 1000, "title", "body", "group", "message", 900, 1)
        plain = ActivePublicationProof.create(*args)
        image = base64.b64encode(png(16, 16)).decode("ascii")
        enriched = ActivePublicationProof.create(*args, avatar_png=image)
        self.assertEqual(plain.captured.revision, enriched.captured.revision)
        self.assertEqual(plain.captured.event, enriched.captured.event)
        self.assertEqual(enriched.captured.avatar_png, image)
        self.assertIs(observed_snapshot(enriched.captured, enriched), enriched.captured)
        tampered = replace(enriched.captured, avatar_png="")
        self.assertIsNone(observed_snapshot(tampered, replace(enriched, captured=tampered)))
        tampered=replace(enriched.captured,category="bot")
        self.assertIsNone(observed_snapshot(tampered,replace(enriched,captured=tampered)))


if __name__ == "__main__":
    unittest.main()
