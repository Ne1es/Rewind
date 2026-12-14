"""Read only bitmap icons of confirmed published notifications."""
import base64

MESSAGING_STYLE = "android.app.Notification$MessagingStyle"
MAX_AVATAR_SIDE = 64
MAX_AVATAR_BASE64 = 32768
_MAX_BITMAP_SIDE = 2048
_MAX_BITMAP_BYTES = 16 * 1024 * 1024


def published_avatar(notification, context, allowed):
    """Bitmap icon of this exact published notification, not a name lookup.

    On API 28+ exteraGram normally supplies conversation icons through
    MessagingStyle/shortcuts instead of the legacy large bitmap. A published
    bubble's non-suppressed bitmap icon is another public, source-bound
    projection. Never read message bundles, intents, URIs or private files.
    """
    try:
        if not allowed():
            return ""
        large=notification.getLargeIcon()
    except Exception:
        large=None
    if large is not None:
        result=_encode_icon(large,context,allowed)
        if result:
            return result
    try:
        if not allowed():
            return ""
        bubble=notification.getBubbleMetadata()
        if bubble is not None and not bubble.isNotificationSuppressed() and allowed():
            return _encode_icon(bubble.getIcon(),context,allowed)
    except Exception:
        pass
    return ""


def _encode_icon(icon,context,allowed):
    """Only embedded bitmap/adaptive bitmap icons; no external resolution."""
    owned=None
    stream=None
    try:
        if icon is None or not allowed():
            return ""
        icon_type=int(icon.getType())
        if icon_type not in (1,5):  # TYPE_BITMAP / TYPE_ADAPTIVE_BITMAP
            return ""
        if not allowed():
            return ""
        from android.graphics import Bitmap
        from android.graphics.drawable import BitmapDrawable
        from java import cast
        from java.io import ByteArrayOutputStream

        drawable = icon.loadDrawable(context)
        if drawable is None or not allowed():
            return ""
        if icon_type==5:
            # Draw only the bitmap-backed public adaptive icon into a small
            # private bitmap. Do not retain or recycle the framework image.
            from android.graphics import Canvas
            owned=Bitmap.createBitmap(MAX_AVATAR_SIDE,MAX_AVATAR_SIDE,Bitmap.Config.ARGB_8888)
            drawable.setBounds(0,0,MAX_AVATAR_SIDE,MAX_AVATAR_SIDE)
            drawable.draw(Canvas(owned))
            bitmap=owned
        else:
            bitmap=cast(BitmapDrawable, drawable).getBitmap()
        if bitmap is None:
            return ""
        width, height = int(bitmap.getWidth()), int(bitmap.getHeight())
        byte_count = int(bitmap.getByteCount())
        if not (0 < width <= _MAX_BITMAP_SIDE and 0 < height <= _MAX_BITMAP_SIDE
                and 0 < byte_count <= _MAX_BITMAP_BYTES and allowed()):
            return ""
        if max(width, height) > MAX_AVATAR_SIDE:
            side = max(width, height)
            owned=Bitmap.createScaledBitmap(bitmap,
                max(1, width * MAX_AVATAR_SIDE // side),
                max(1, height * MAX_AVATAR_SIDE // side), True)
            bitmap=owned
        if not allowed():
            return ""
        stream = ByteArrayOutputStream()
        if not bitmap.compress(Bitmap.CompressFormat.PNG, 100, stream):
            return ""
        size = int(stream.size())
        if not 0 < size <= MAX_AVATAR_BASE64 * 3 // 4 or not allowed():
            return ""
        data = bytes(int(value) & 255 for value in stream.toByteArray())
        if len(data) != size or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return ""
        result = base64.b64encode(data).decode("ascii")
        return result if len(result) <= MAX_AVATAR_BASE64 and allowed() else ""
    except Exception:
        return ""
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        if owned is not None:
            try:
                owned.recycle()
            except Exception:
                pass
