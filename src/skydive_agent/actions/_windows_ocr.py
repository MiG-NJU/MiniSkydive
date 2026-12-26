"""Isolated Windows.Media.Ocr worker. Input is a single bounded JPEG, never a screen source.

The stdlib WinRT bindings below follow the Windows SDK interfaces
IOcrEngineStatics / IOcrResult and ISoftwareBitmapStatics. This worker runs
only on demand so the server does not need a specific COM apartment or a
WinRT Python extension. It never receives text commands or application keys.
"""
from __future__ import annotations

import ctypes as c
import io
import json
import struct
import sys
import time
import uuid
from contextlib import ExitStack

from PIL import Image

_P = c.c_void_p
_U = c.c_uint32
_I = c.c_int32


def _check(code: int) -> None:
    if code < 0:
        raise OSError(f"WinRT call failed (0x{code & 0xffffffff:08x})")


def _iid(value: str):
    return c.pointer((c.c_byte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


def _call(obj, slot: int, *args) -> None:
    if not obj:
        raise OSError("WinRT interface unavailable")
    table = c.cast(obj, c.POINTER(c.POINTER(_P)))[0]
    method = c.WINFUNCTYPE(_I, _P, *(type(v) for v in args))(table[slot])
    _check(method(obj, *args))


def _recognize(gray: bytes, width: int, height: int, language: str) -> list:
    rt = c.WinDLL("combase")
    rt.WindowsGetStringRawBuffer.argtypes = [_P, c.POINTER(_U)]
    rt.WindowsGetStringRawBuffer.restype = c.c_wchar_p
    rt.WindowsCreateString.argtypes = [c.c_wchar_p, _U, c.POINTER(_P)]
    rt.RoUninitialize.restype = None

    with ExitStack() as stack:
        _check(rt.RoInitialize(1))  # RO_INIT_MULTITHREADED
        stack.callback(rt.RoUninitialize)

        def string(text: str):
            out = _P()
            _check(rt.WindowsCreateString(text, len(text), c.byref(out)))
            stack.callback(rt.WindowsDeleteString, out)
            return out

        def factory(name: str, ident: str):
            out = _P()
            _check(rt.RoGetActivationFactory(string(name), _iid(ident), c.byref(out)))
            if not out:
                raise OSError("WinRT factory unavailable")
            stack.callback(_call, out, 2)
            return out

        def get(obj, slot: int, *args):
            out = _P()
            _call(obj, slot, *args, c.pointer(out))
            if not out:
                raise OSError("OCR interface or language unavailable")
            stack.callback(_call, out, 2)  # IUnknown::Release
            return out

        def items(vector):
            count = _U()
            _call(vector, 7, c.pointer(count))  # IVectorView::Size
            if count.value > 2048:
                raise ValueError("Too many OCR results")
            for i in range(count.value):
                yield get(vector, 6, _U(i))  # IVectorView::GetAt

        locale = factory("Windows.Globalization.Language", "9b0252ac-0c27-44f8-b792-9793fb66c63e")
        lang = get(locale, 6, string(language))
        ocr = factory("Windows.Media.Ocr.OcrEngine", "5bffa85a-3384-3540-9940-699120d428a8")
        engine = get(ocr, 9, lang)  # TryCreateFromLanguage
        buffers = factory("Windows.Storage.Streams.Buffer", "71af914d-c10f-484b-bc50-14bc623b3a27")
        buf = get(buffers, 6, _U(len(gray)))
        _call(buf, 8, _U(len(gray)))  # IBuffer::put_Length
        access = get(buf, 0, _iid("905a0fef-bc53-11df-8c49-001e4fc686da"))  # IBufferByteAccess
        address = _P()
        _call(access, 3, c.pointer(address))
        if not address:
            raise OSError("No writable bitmap buffer")
        c.memmove(address, gray, len(gray))
        bitmaps = factory("Windows.Graphics.Imaging.SoftwareBitmap", "df0385db-672f-4a9d-806e-c2442f343e86")
        bitmap = get(bitmaps, 9, buf, _I(62), _I(width), _I(height))  # CreateCopyFromBuffer, Gray8
        op = get(engine, 6, bitmap)  # IOcrEngine::RecognizeAsync
        info = get(op, 0, _iid("00000036-0000-0000-c000-000000000046"))  # IAsyncInfo
        end = time.monotonic() + 1.5
        status = _I()
        while True:
            _call(info, 7, c.pointer(status))
            if status.value == 1:  # Completed
                break
            if status.value != 0 or time.monotonic() >= end:
                raise TimeoutError("OCR did not complete")
            time.sleep(.005)
        result = get(op, 8)  # IAsyncOperation::GetResults
        lines = []
        total = 0
        for line in items(get(result, 6)):
            words = []
            for word in items(get(line, 6)):
                total += 1
                if total > 4096:
                    raise ValueError("OCR result is too large")
                rect = (c.c_float * 4)()
                _call(word, 6, c.pointer(rect))  # IOcrWord::BoundingRect
                hstr = _P()
                _call(word, 7, c.pointer(hstr))
                try:
                    text = rt.WindowsGetStringRawBuffer(hstr, None) or ""
                    words.append([text, *rect])
                finally:
                    rt.WindowsDeleteString(hstr)
            lines.append(words)
        return lines


def _read_frame() -> list:
    width, height, cjk = struct.unpack("<IIB", sys.stdin.buffer.read(9))
    payload = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
    if not 0 < width <= 4096 or not 0 < height <= 4096 or len(payload) > 8 * 1024 * 1024:
        raise ValueError("Frame exceeds OCR limits")
    with Image.open(io.BytesIO(payload), formats=("JPEG",)) as image:
        if image.size != (width, height):
            raise ValueError("Frame dimensions changed")
        gray = image.convert("L")
    longest = max(width, height)
    # The Windows client can supply a locally retained 1920-pixel image.
    # Preserve strokes on small Chinese labels without enlarging the API image.
    target = (2560 if longest <= 1920 else 3840) if cjk and longest >= 1600 else 1920
    scale = max(1, min(2, target / longest))
    if scale > 1:
        gray = gray.resize((round(width * scale), round(height * scale)), Image.Resampling.BICUBIC)
    lines = _recognize(gray.tobytes(), *gray.size, "zh-Hans-CN" if cjk else "en-US")
    return [gray.width, gray.height, lines]


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(json.dumps(_read_frame(), ensure_ascii=False).encode("utf-8"))
    except Exception:
        # No OCR, input or image text in stderr/logs on failure.
        raise SystemExit(1)
