"""Rasterize caption overlays with macOS text layout and system fonts."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes as c
from functools import lru_cache
from pathlib import Path
import sys

from yt2zh.errors import JobCanceledError, StageError


class _Range(c.Structure):
    _fields_ = [("location", c.c_long), ("length", c.c_long)]


class _Rect(c.Structure):
    _fields_ = [("x", c.c_double), ("y", c.c_double),
                ("width", c.c_double), ("height", c.c_double)]


class _Native:
    def __init__(self):
        pointer, size, index, real = c.c_void_p, c.c_size_t, c.c_long, c.c_double
        pointers = c.POINTER(pointer)

        def framework(name):
            return c.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")

        def bind(library, name, takes, returns=pointer):
            function = getattr(library, name)
            function.argtypes, function.restype = takes, returns
            return function

        cf, cg, ct, io = map(framework, ("CoreFoundation", "CoreGraphics", "CoreText", "ImageIO"))
        self.release = bind(cf, "CFRelease", [pointer], None)
        self.string = bind(cf, "CFStringCreateWithBytes", [pointer, c.c_char_p, index, c.c_uint32, c.c_bool])
        self.length = bind(cf, "CFStringGetLength", [pointer], index)
        self.dict = bind(cf, "CFDictionaryCreate", [pointer, pointers, pointers, index, pointer, pointer])
        self.attributed = bind(cf, "CFAttributedStringCreate", [pointer, pointer, pointer])
        self.number = bind(cf, "CFNumberCreate", [pointer, index, pointer])
        self.data = bind(cf, "CFDataCreateMutable", [pointer, index])
        self.data_bytes = bind(cf, "CFDataGetBytePtr", [pointer])
        self.data_length = bind(cf, "CFDataGetLength", [pointer], index)
        self.color_space = bind(cg, "CGColorSpaceCreateDeviceRGB", [])
        self.bitmap = bind(cg, "CGBitmapContextCreate", [pointer, size, size, size, size, pointer, c.c_uint32])
        self.image = bind(cg, "CGBitmapContextCreateImage", [pointer])
        self.color = bind(cg, "CGColorCreateGenericRGB", [real, real, real, real])
        self.set_fill = bind(cg, "CGContextSetRGBFillColor", [pointer, real, real, real, real], None)
        self.fill = bind(cg, "CGContextFillRect", [pointer, _Rect], None)
        self.position = bind(cg, "CGContextSetTextPosition", [pointer, real, real], None)
        self.font = bind(ct, "CTFontCreateWithName", [pointer, real, pointer])
        self.typesetter = bind(ct, "CTTypesetterCreateWithAttributedString", [pointer])
        self.line_length = bind(ct, "CTTypesetterSuggestLineBreak", [pointer, index, real], index)
        self.line = bind(ct, "CTTypesetterCreateLine", [pointer, _Range])
        self.line_width = bind(ct, "CTLineGetTypographicBounds", [pointer, pointer, pointer, pointer], real)
        self.draw = bind(ct, "CTLineDraw", [pointer, pointer], None)
        self.destination = bind(io, "CGImageDestinationCreateWithData", [pointer, pointer, size, pointer])
        self.add_image = bind(io, "CGImageDestinationAddImage", [pointer, pointer, pointer], None)
        self.finalize = bind(io, "CGImageDestinationFinalize", [pointer], c.c_bool)
        self.font_key = pointer.in_dll(ct, "kCTFontAttributeName").value
        self.color_key = pointer.in_dll(ct, "kCTForegroundColorAttributeName").value
        self.tiff_key = pointer.in_dll(io, "kCGImagePropertyTIFFDictionary").value
        self.compression_key = pointer.in_dll(io, "kCGImagePropertyTIFFCompression").value

    def owned(self, stack, value):
        if not value:
            raise ValueError("native caption image creation failed")
        stack.callback(self.release, value)
        return value

    def utf8(self, stack, value):
        encoded = value.encode("utf-8")
        return self.owned(stack, self.string(None, encoded, len(encoded), 0x08000100, False))

    def dictionary(self, stack, *pairs):
        pointers = c.c_void_p * len(pairs)
        keys, values = zip(*pairs)
        return self.owned(stack, self.dict(None, pointers(*keys), pointers(*values), len(pairs), None, None))


@lru_cache(maxsize=1)
def _native():
    if sys.platform != "darwin":
        raise StageError("SUBTITLE_BURN_UNAVAILABLE", "字幕烧录需要 macOS 的系统文字渲染能力", "mux")
    try:
        return _Native()
    except (OSError, AttributeError, ValueError):
        raise StageError("SUBTITLE_BURN_UNAVAILABLE", "无法初始化 macOS 字幕渲染", "mux") from None


def _draw_caption(api, image, width, height, text):
    margin = max(2, round(width * 0.05))
    safe_bottom = max(2, round(width * 0.025))
    usable_width = width - 2 * margin
    natural = min(round(height * 0.26), max(9, round(width * 0.038)))
    minimum = max(8, natural // 2)
    with ExitStack() as roots:
        string = api.utf8(roots, text)
        white = api.owned(roots, api.color(1, 1, 1, 1))
        font_name = api.utf8(roots, "PingFangSC-Regular")
        length = api.length(string)
        for font_size in range(natural, minimum - 1, -2):
            padding = max(2, round(font_size * 0.35))
            line_step = round(font_size * 1.32)
            with ExitStack() as fonts:
                font = api.owned(fonts, api.font(font_name, font_size, None))
                attributes = api.dictionary(fonts, (api.font_key, font), (api.color_key, white))
                attributed = api.owned(fonts, api.attributed(None, string, attributes))
                typesetter = api.owned(fonts, api.typesetter(attributed))
                lines = []
                index = 0
                while index < length and safe_bottom + 2 * padding + (len(lines) + 1) * line_step <= height:
                    count = api.line_length(typesetter, index, usable_width - 2 * padding)
                    if count <= 0:
                        break
                    line = api.owned(fonts, api.line(typesetter, _Range(index, count)))
                    line_width = api.line_width(line, None, None, None)
                    if line_width > usable_width - 2 * padding:
                        break
                    lines.append((line, line_width))
                    index += count
                if index < length or not lines:
                    continue
                box_width = max(value for _, value in lines) + 2 * padding
                api.set_fill(image, 0, 0, 0, .76)
                api.fill(image, _Rect((width-box_width)/2, safe_bottom, box_width,
                                      len(lines)*line_step + 2*padding))
                for (line, length_px), line_index in zip(reversed(lines), range(len(lines))):
                    api.position(image, (width-length_px)/2,
                                 safe_bottom + padding + line_index*line_step + round(font_size*.23))
                    api.draw(line, image)
                return
    raise ValueError("中文字幕过长，无法完整放入画面")


def render_tiff(text: str, width: int, height: int, destination: Path) -> None:
    """Render one transparent, compressed overlay. CJK fallback is system-managed."""
    api = _native()
    if not 32 <= width <= 1920 or not 24 <= height <= 960:
        raise ValueError("字幕区域尺寸无效")
    with ExitStack() as resources:
        colors = api.owned(resources, api.color_space())
        # 32-bit big endian order with alpha last gives a normal RGBA bitmap.
        canvas = api.owned(resources, api.bitmap(None, width, height, 8, 0, colors, 0x4001))
        if text:
            _draw_caption(api, canvas, width, height, text)
        image = api.owned(resources, api.image(canvas))
        data = api.owned(resources, api.data(None, 0))
        ut_type = api.utf8(resources, "public.tiff")
        encoded = api.owned(resources, api.destination(data, ut_type, 1, None))
        compression = c.c_int32(5)  # TIFF LZW
        number = api.owned(resources, api.number(None, 3, c.byref(compression)))
        inner = api.dictionary(resources, (api.compression_key, number))
        properties = api.dictionary(resources, (api.tiff_key, inner))
        api.add_image(encoded, image, properties)
        if not api.finalize(encoded):
            raise ValueError("无法编码字幕图像")
        destination.write_bytes(c.string_at(api.data_bytes(data), api.data_length(data)))


def write_overlay(cues, folder: Path, width: int, height: int, duration: float,
                  is_canceled=None) -> Path:
    """Write sparse TIFF frames with the exact SRT millisecond change times."""
    if not cues:
        raise StageError("SUBTITLE_BURN_FAILED", "没有可烧录的中文字幕", "mux")
    render_tiff("", width, height, folder / "gap.tiff")
    entries = ["ffconcat version 1.0"]

    def add(name, milliseconds):
        entries.extend((f"file {name}", "option framerate 1000", f"duration {milliseconds/1000:.3f}"))

    previous_end = 0
    cue_files = {}
    for cue in cues:
        if is_canceled is not None and is_canceled():
            raise JobCanceledError()
        if cue.start_ms > previous_end:
            add("gap.tiff", cue.start_ms - previous_end)
        image = cue_files.get(cue.translated)
        if image is None:
            image = f"cue-{len(cue_files):06d}.tiff"
            try:
                render_tiff(cue.translated, width, height, folder / image)
            except (OSError, ValueError, UnicodeError) as exc:
                raise StageError("SUBTITLE_BURN_FAILED", f"第 {cue.segment_id} 条中文字幕无法完整渲染：{exc}", "mux") from None
            cue_files[cue.translated] = image
        add(image, cue.end_ms - cue.start_ms)
        previous_end = cue.end_ms
    add("gap.tiff", max(1, round(duration * 1000) - previous_end + 1))
    playlist = folder / "captions.ffconcat"
    playlist.write_text("\n".join(entries) + "\n", encoding="ascii")
    return playlist
