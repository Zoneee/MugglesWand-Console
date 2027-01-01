"""Capture and mask one Tk client area entirely in memory."""
import ctypes as C
import struct
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from io import BytesIO

from PIL import Image

MASK = (49, 57, 70)


@dataclass(frozen=True)
class WindowCapture:
    window_id: int
    width: int
    height: int
    display: str
    regions: tuple


def prepare_capture(window, regions):
    """Read Tk only on its owning thread. The worker gets plain values."""
    width, height = window.winfo_width(), window.winfo_height()
    if not window.winfo_viewable() or not regions or not (1 < width <= 4096 and 1 < height <= 4096):
        return None
    if sys.platform != "win32" and not (
        sys.platform.startswith("linux") and window.tk.call("tk", "windowingsystem") == "x11"
    ):
        return None
    return WindowCapture(window.winfo_id(), width, height, window.winfo_screen(), tuple(regions))


def screenshot(plan, *, trace=None):
    """Grab native client pixels and mask them before returning from the worker."""
    width, height = plan.width, plan.height
    try:
        with trace.span("f8.capture") if trace else nullcontext():
            source = _grab_client(plan, width, height)
        with source, trace.span("f8.encode") if trace else nullcontext():
            if source.size != (width, height):
                return None
            with Image.new("RGB", source.size, MASK) as safe:
                seen = False
                for box in plan.regions:
                    with source.crop(box) as pixels:
                        safe.paste(pixels, box[:2])
                        seen = seen or bool(pixels.getbbox())
                if not seen:
                    return None
                output = BytesIO()
                safe.save(output, format="PNG")
                return output.getvalue()
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _grab_client(plan, width, height):
    if sys.platform == "win32":
        return _windows_client(plan.window_id, width, height)
    if sys.platform.startswith("linux"):
        return _x11_client(plan.display, plan.window_id, width, height)
    raise OSError("No trusted window capture backend")


def signature(library, name, result, *args):
    function = getattr(library, name)
    function.restype, function.argtypes = result, args
    return function

def _windows_client(window, width, height):
    """Ask the Tk HWND to render its client area into a private bitmap."""
    from ctypes import wintypes as W

    user, gdi = C.windll.user32, C.windll.gdi32
    ptr = C.c_void_p
    client_rect = signature(user, "GetClientRect", W.BOOL, ptr, C.POINTER(W.RECT))
    window_rect = signature(user, "GetWindowRect", W.BOOL, ptr, C.POINTER(W.RECT))
    client_origin = signature(user, "ClientToScreen", W.BOOL, ptr, C.POINTER(W.POINT))
    ancestor = signature(user, "GetAncestor", ptr, ptr, W.UINT)
    print_window = signature(user, "PrintWindow", W.BOOL, ptr, ptr, W.UINT)
    make_context = signature(gdi, "CreateCompatibleDC", ptr, ptr)
    make_bitmap = signature(gdi, "CreateDIBSection", ptr, ptr, ptr, W.UINT, C.POINTER(ptr), ptr, W.DWORD)
    select = signature(gdi, "SelectObject", ptr, ptr, ptr)
    delete = signature(gdi, "DeleteObject", W.BOOL, ptr)
    release = signature(gdi, "DeleteDC", W.BOOL, ptr)

    client, frame, origin = W.RECT(), W.RECT(), W.POINT()
    top = ancestor(window, 2)  # GA_ROOT follows parents, without following an owned popup's owner.
    if (not top or not client_rect(window, C.byref(client))
            or (client.right, client.bottom) != (width, height)
            or not window_rect(top, C.byref(frame)) or not client_origin(window, C.byref(origin))):
        raise OSError("Unverified Tk client bounds")
    frame_width, frame_height = frame.right - frame.left, frame.bottom - frame.top
    x, y = origin.x - frame.left, origin.y - frame.top
    if not (0 <= x <= frame_width - width <= 4096 and 0 <= y <= frame_height - height <= 4096
            and frame_width <= 8192 and frame_height <= 8192):
        raise OSError("Unverified Tk frame bounds")
    context = make_context(None)
    if not context:
        raise OSError("Cannot create a window bitmap context")
    pixels = ptr()
    header = C.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, frame_width, -frame_height, 1, 32, 0, 0, 0, 0, 0, 0))
    bitmap = previous = None
    try:
        bitmap = make_bitmap(context, header, 0, C.byref(pixels), None, 0)
        if not bitmap or not pixels:
            raise OSError("Cannot create a window bitmap")
        previous = select(context, bitmap)
        size = frame_width * frame_height * 4
        C.memset(pixels, 0, size)
        if not previous or not print_window(top, context, 0x02):  # PW_RENDERFULLCONTENT
            raise OSError("Window rendering unavailable")
        with Image.frombytes("RGB", (frame_width, frame_height), C.string_at(pixels, size), "raw", "BGRX") as image:
            return image.crop((x, y, x + width, y + height))
    finally:
        if previous:
            select(context, previous)
        if bitmap:
            delete(bitmap)
        release(context)



class _Extension(C.Structure):
    _fields_ = [("name", C.c_char_p), ("global_id", C.c_int)]


class _ProtocolRequest(C.Structure):
    _fields_ = [("count", C.c_size_t), ("extension", C.POINTER(_Extension)),
                ("opcode", C.c_uint8), ("is_void", C.c_uint8)]


class _IOVector(C.Structure):
    _fields_ = [("base", C.c_void_p), ("length", C.c_size_t)]


_COMPOSITE = _Extension(b"Composite", 0)


def _composite_request(send, connection, opcode, payload):
    """Send one fixed-size Composite request using the base XCB library."""
    data = C.create_string_buffer(payload)
    request = _ProtocolRequest(1, C.pointer(_COMPOSITE), opcode, 1)
    # XCB may use the two vectors immediately preceding the payload.
    vectors = (_IOVector * 3)()
    vectors[2] = _IOVector(C.addressof(data), len(payload))
    return send(connection, 1, C.byref(vectors, 2 * C.sizeof(_IOVector)), C.byref(request))



def _x11_client(display, window, width, height):
    """Read a window-backed Composite pixmap, never X11 screen pixels."""
    if sys.byteorder != "little":
        raise OSError("Unsupported X11 pixel layout")
    xcb = C.CDLL("libxcb.so.1")
    libc = C.CDLL("libc.so.6")

    ptr, u32, u8 = C.c_void_p, C.c_uint32, C.c_uint8
    connect = signature(xcb, "xcb_connect", ptr, C.c_char_p, ptr)
    disconnect = signature(xcb, "xcb_disconnect", None, ptr)
    check = signature(xcb, "xcb_request_check", ptr, ptr, u32)
    connection_error = signature(xcb, "xcb_connection_has_error", C.c_int, ptr)
    generate = signature(xcb, "xcb_generate_id", u32, ptr)
    free = signature(libc, "free", None, ptr)
    extension_data = signature(xcb, "xcb_get_extension_data", ptr, ptr, C.POINTER(_Extension))
    send = signature(xcb, "xcb_send_request", u32, ptr, C.c_int, ptr, C.POINTER(_ProtocolRequest))
    request = signature(xcb, "xcb_get_image", u32, ptr, u8, u32,
                        C.c_int16, C.c_int16, C.c_uint16, C.c_uint16, u32)
    reply = signature(xcb, "xcb_get_image_reply", ptr, ptr, u32, ptr)

    connection = connect(display.encode(), None)
    if not connection:
        raise OSError("X11 connection unavailable")
    try:
        if connection_error(connection):
            raise OSError("X11 connection unavailable")
        extension = extension_data(connection, C.byref(_COMPOSITE))
        if not extension or not C.string_at(extension + 8, 1)[0]:
            raise OSError("X11 Composite extension unavailable")
        pixmap = generate(connection)
        name_window = struct.pack("=4xII", window, pixmap)
        error = check(connection, _composite_request(send, connection, 6, name_window))
        if error:
            free(error)
            # Use a temporary automatic redirect only when a compositor has
            # not already created a backing pixmap. Disconnect releases it.
            automatic_redirect = struct.pack("=4xIB3x", window, 0)
            error = check(connection, _composite_request(send, connection, 1, automatic_redirect))
            if not error:
                error = check(connection, _composite_request(send, connection, 6, name_window))
            if error:
                free(error)
                raise OSError("X11 window backing pixmap unavailable")
        result = reply(connection, request(connection, 2, pixmap, 0, 0, width, height, 0xFFFFFFFF), None)
        if not result:
            raise OSError("X11 image unavailable")
        try:
            _, depth, _, length = struct.unpack("=BBHI", C.string_at(result, 8))
            if depth != 24 or length != width * height:
                raise OSError("Unsupported X11 pixel layout")
            return Image.frombytes("RGB", (width, height), C.string_at(result + 32, length * 4), "raw", "BGRX")
        finally:
            free(result)
    finally:
        disconnect(connection)
