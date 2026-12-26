"""Recover visible, native PDF text as original glyph outlines when possible."""

import copy
import math
import re
from collections import Counter
from xml.etree import ElementTree

SVG = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
ElementTree.register_namespace("", SVG)
ElementTree.register_namespace("xlink", XLINK)

# Keep three RGB/RGBA renderings bounded even for unusually large pages.
_MAX_RENDER_PIXELS = 4_000_000
_MAX_RASTER_RUNS = 60_000


class TextOutlineLimit(ValueError):
    """The visible text layer cannot be traced within the safe rendering budget."""


def _prune(element, keep_text, opacity=1.0, fill_opacity=1.0, stroke_opacity=1.0):
    name = element.tag.rsplit("}", 1)[-1]
    if name == "defs":
        return True
    attrs = dict(element.attrib)
    for declaration in attrs.get("style", "").split(";"):
        if ":" in declaration:
            key, value = declaration.split(":", 1)
            attrs[key.strip()] = value.strip()
    opacity *= float(attrs.get("opacity", 1))
    fill_opacity *= float(attrs.get("fill-opacity", 1))
    stroke_opacity *= float(attrs.get("stroke-opacity", 1))
    if name == "use" and "data-text" in attrs:
        if not keep_text:
            return False
        return opacity > 0 and (
            (attrs.get("fill") != "none" and fill_opacity > 0)
            or (attrs.get("stroke", "none") != "none" and stroke_opacity > 0)
        )
    if name in ("svg", "g", "a"):
        for child in list(element):
            if not _prune(child, keep_text, opacity, fill_opacity, stroke_opacity):
                element.remove(child)
        return name == "svg" or bool(len(element))
    # Text-only output excludes illustrations; the other version keeps them.
    return not keep_text


def _potential_overlap(page, spans, fitz):
    """Index paint bounds before and after each text span by horizontal bands to avoid quadratic scans."""
    bins = {}
    log = page.get_bboxlog()
    for index, entry in enumerate(log):
        kind, raw_rect, *_ = entry
        if kind not in (
            "fill-path",
            "stroke-path",
            "fill-image",
            "fill-shade",
            "fill-text",
            "stroke-text",
        ):
            continue
        rect = fitz.Rect(raw_rect)
        if rect.is_empty or rect.is_infinite:
            continue
        low = max(0, int(rect.y0 // 128))
        high = min(int(page.cropbox.height // 128), int(rect.y1 // 128))
        for band in range(low, high + 1):
            bins.setdefault(band, []).append((index, rect))
    for span in spans:
        bounds = fitz.Rect(span["bbox"])
        low = max(0, int(bounds.y0 // 128))
        high = min(int(page.cropbox.height // 128), int(bounds.y1 // 128))
        for band in range(low, high + 1):
            if any(
                index != span["seqno"] and bounds.intersects(rect)
                for index, rect in bins.get(band, ())
            ):
                return True
    return False


def _render_svg(root, fitz, scale, alpha=False):
    with fitz.open("svg", ElementTree.tostring(root, encoding="utf-8")) as doc:
        return doc[0].get_pixmap(
            matrix=fitz.Matrix(scale, scale), alpha=alpha, colorspace=fitz.csRGB
        )


def _pixel_runs_python(full, background, letters):
    """从传统样本字节提取可见的水平区间，并报告是否有字形像素被遮挡。"""
    original, other, ink = full.samples, background.samples, letters.samples
    if original == other:
        return [], False
    runs = []
    missing_ink = False
    for y in range(full.height):
        start = None
        row_alpha = ink[(y * full.width * 4) + 3 : ((y + 1) * full.width * 4) : 4]
        stop = len(row_alpha.rstrip(b"\0"))
        if not stop:
            continue
        first = len(row_alpha) - len(row_alpha.lstrip(b"\0"))
        for x in range(first, stop + 1):
            painted = False
            if x < stop:
                pos = y * full.width + x
                rgb = pos * 3
                alpha = ink[pos * 4 + 3]
                delta = max(abs(original[rgb + c] - other[rgb + c]) for c in range(3))
                painted = alpha > 0 and delta > 0
                if alpha:
                    missing_ink |= not painted
            if painted and start is None:
                start = x
            elif not painted and start is not None:
                runs.append((start, x, y))
                if len(runs) > _MAX_RASTER_RUNS:
                    raise TextOutlineLimit("PDF 文字遮挡区域过于复杂，无法安全提取可见文字")
                start = None
    return runs, missing_ink


def _pixel_runs_numpy(full, background, letters):
    """按行分块提取相同的水平区间。缓冲不兼容时返回 None 供原路径处理。"""
    try:
        import numpy as np
    except ImportError:
        return None

    width, height = full.width, full.height
    layers = ((full, 3), (background, 3), (letters, 4))
    if any(
        getattr(layer, "n", None) != channels or getattr(layer, "stride", None) != width * channels
        for layer, channels in layers
    ):
        return None
    try:
        foreground, other, ink = (
            np.frombuffer(layer.samples_mv, dtype=np.uint8).reshape(height, width, channels)
            for layer, channels in layers
        )
    except (AttributeError, BufferError, NotImplementedError, TypeError, ValueError):
        return None

    # 优先比较完整 RGB 缓冲。以 8 字节为单位降低等值检查的布尔数组开销。
    original_rgb, other_rgb = foreground.ravel(), other.ravel()
    aligned = original_rgb.size - original_rgb.size % np.dtype(np.uint64).itemsize
    if np.array_equal(original_rgb[:aligned].view(np.uint64), other_rgb[:aligned].view(np.uint64)) and (
        np.array_equal(original_rgb[aligned:], other_rgb[aligned:])
    ):
        return [], False

    runs = []
    missing_ink = False
    # 大多数页按 64 行扫描。对宽页缩小分块，限制中间数组的峰值。
    block_height = max(1, min(64, 262_144 // width))
    for top in range(0, height, block_height):
        rows = slice(top, top + block_height)
        alpha = ink[rows, :, 3] != 0
        if not alpha.any():
            continue
        delta = foreground[rows] != other[rows]
        # 有字形覆盖却没有色差的整块不产生任何可见区间。
        if not delta.any():
            missing_ink = True
            continue
        changed = delta.any(axis=2)
        missing_ink = missing_ink or bool((alpha & ~changed).any())

        # 行两端补零，使首尾像素也产生匹配的开闭边。
        padded = np.zeros((len(alpha), width + 2), dtype=np.bool_)
        padded[:, 1:-1] = alpha & changed
        edges = padded[:, 1:] != padded[:, :-1]
        # 先检查余量，超限时无需为整块分配整数索引。
        if np.count_nonzero(edges) > 2 * (_MAX_RASTER_RUNS - len(runs)):
            raise TextOutlineLimit("PDF 文字遮挡区域过于复杂，无法安全提取可见文字")
        for first, last in np.flatnonzero(edges).reshape(-1, 2).tolist():
            row, left = divmod(first, width + 1)
            runs.append((left, last % (width + 1), top + row))
    return runs, missing_ink


def _draw_pixel_runs(shape, fitz, scale, runs):
    """依原顺序写入同一填充路径，可用时分批拼接底层矩形命令。"""
    # 在已核对的实现中，标准矩形只向 draw_cont 追加文本；其他版本走公开 API。
    batch_size = 256
    can_buffer = (
        len(runs) > batch_size
        and getattr(fitz, "VersionBind", None) == "1.28.2"
        and type(shape) is getattr(fitz, "Shape", None)
        and getattr(shape, "__dict__", {}).get("draw_cont") == ""
    )
    chunks = []
    for count, (start, end, y) in enumerate(runs, 1):
        shape.draw_rect(fitz.Rect(start / scale, y / scale, end / scale, (y + 1) / scale))
        if can_buffer and count % batch_size == 0:
            chunks.append(shape.draw_cont)
            shape.draw_cont = ""
    if chunks:
        chunks.append(shape.draw_cont)
        shape.draw_cont = "".join(chunks)


def _visible_overlap_text(original_root, text_root, fitz, width, height, force_raster=False):
    """Return None for intact vector text or a document of visible pixel runs."""
    no_text = copy.deepcopy(original_root)
    _prune(no_text, False)
    scale = min(4.0, math.sqrt(_MAX_RENDER_PIXELS / max(1, width * height)))
    if scale < 0.5:
        raise TextOutlineLimit("PDF 文字遮挡区域过大，无法安全提取可见文字")
    full = _render_svg(original_root, fitz, scale)
    background = _render_svg(no_text, fitz, scale)
    letters = _render_svg(text_root, fitz, scale, alpha=True)
    if (full.width, full.height) != (background.width, background.height) or (
        full.width,
        full.height,
    ) != (letters.width, letters.height):
        raise ValueError("PDF 文字渲染尺寸不一致，无法安全提取可见文字")

    if not full.width or not full.height:
        return False

    raster = _pixel_runs_numpy(full, background, letters)
    if raster is None:
        raster = _pixel_runs_python(full, background, letters)
    runs, missing_ink = raster
    if not runs:
        return False
    # Keep vector outlines only if the underlying print genuinely changes wherever
    # they paint. Otherwise preserve just the visible parts.
    if not force_raster and not missing_ink:
        return None

    out = fitz.open()
    target = out.new_page(width=width, height=height)
    shape = target.new_shape()
    _draw_pixel_runs(shape, fitz, scale, runs)
    shape.finish(fill=(0, 0, 0), color=None)
    shape.commit()
    return out


# 仅匹配自带 q ... Q 的独立文字块。按 PDF 分词解释空白、注释与字符串，
# 让编辑器对 Tm、Tj 及文字编码的等价改写不改变匹配结果。
_PDF_SPACE = b"\x00\t\n\f\r "
_PDF_DELIMITERS = rb"\x00\t\n\f\r /\[\]()<>{}%"
_PDF_TRIVIA = re.compile(rb"[\x00\t\n\f\r ]+|%[^\r\n]*")
_REGULAR_TOKEN = re.compile(rb"[^" + _PDF_DELIMITERS + rb"]+")
_NUMBER = re.compile(rb"[+-]?(?:\d{1,8}(?:\.\d{0,12})?|\.\d{1,12})")
_STREAM_TOKEN = re.compile(rb"[%<(]|(?<![^\x00\t\n\f\r ])(?:q|BI)(?=$|[" + _PDF_DELIMITERS + rb"])")
_STRING_TOKEN = re.compile(rb"\\[\s\S]|[()]")
_STRING_ESCAPE = re.compile(rb"\\(?:[0-7]{1,3}|\r\n|[\s\S])|\r\n?")
_STRING_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f",
                   b"\n": b"", b"\r": b"", b"\r\n": b""}
_LINE_END = re.compile(rb"[\r\n]")
_POSITION_PT = 0.004
_SCALE_LABEL = "5 cm / 50 mm"
_LEGACY_SCALE_LABEL = "50 mm x 50 mm"
_LEGACY_SCALE_COLOR = (1, 0, 0)
_LEGACY_SCALE_FONT_SIZE = 11


def _literal_string_end(data, start):
    depth = 1
    for match in _STRING_TOKEN.finditer(data, start):
        depth += (match[0] == b"(") - (match[0] == b")")
        if not depth:
            return match.end()
    return None


def _pdf_token(data, start):
    while (trivia := _PDF_TRIVIA.match(data, start)) is not None:
        start = trivia.end()
    char = data[start : start + 1]
    if char == b"(":
        end = _literal_string_end(data, start + 1)
    elif char == b"<" and data[start + 1 : start + 2] != b"<":
        end = data.find(b">", start + 1) + 1
    elif char in (b"<", b">") and data[start + 1 : start + 2] == char:
        end = start + 2
    else:
        name = _REGULAR_TOKEN.match(data, start + (char == b"/"))
        end = name.end() if name else start + len(char)
    return (data[start:end], end) if end else (b"", len(data))


def _decode_print_string(token):
    if len(token) > 1024:
        return None
    if token.startswith(b"<") and not token.startswith(b"<<"):
        digits = token[1:-1].translate(None, _PDF_SPACE)
        if len(digits) % 2:
            digits += b"0"
        try:
            return bytes.fromhex(digits.decode("ascii"))
        except ValueError:
            return None
    if token.startswith(b"("):
        def unescape(match):
            raw = match[0]
            if raw.startswith(b"\r"):
                return b"\n"
            escape = raw[1:]
            if escape[:1] in b"01234567":
                return bytes([int(escape, 8) & 0xff])
            return _STRING_ESCAPES.get(escape, escape)

        return _STRING_ESCAPE.sub(unescape, token[1:-1])
    return None


def _shown_print_text(data, cursor):
    token, end = _pdf_token(data, cursor)
    if token != b"[":
        op, end = _pdf_token(data, end)
        return (_decode_print_string(token) if op == b"Tj" else None), end
    label = bytearray()
    # 原生标记远短于此上限。只接受保持原字距的零位移。
    for _ in range(256):
        token, end = _pdf_token(data, end)
        if token == b"]":
            op, end = _pdf_token(data, end)
            return (bytes(label) if op == b"TJ" else None), end
        if _NUMBER.fullmatch(token) and float(token) == 0:
            continue
        part = _decode_print_string(token)
        if part is None or len(label) + len(part) > 100:
            break
        label.extend(part)
    return None, end


def _pdf_tokens(data, cursor, count):
    tokens = []
    for _ in range(count):
        token, cursor = _pdf_token(data, cursor)
        tokens.append(token)
    return tokens, cursor


def _print_text_position(data, cursor):
    operands = []
    for _ in range(7):
        operation, cursor = _pdf_token(data, cursor)
        if not _NUMBER.fullmatch(operation):
            break
        operands.append(float(operation))
    if operation == b"Tm" and len(operands) == 6 and operands[:4] == [1, 0, 0, 1]:
        return operands[4:], cursor
    if operation in (b"Td", b"TD") and len(operands) == 2:
        return operands, cursor
    return None, cursor


def _print_text_end(data, cursor, font_size, color, position, expected):
    if position is None:
        return None
    label, cursor = _shown_print_text(data, cursor)
    if not label or not label.isascii():
        return None
    label = label.decode("ascii")
    if label not in expected:
        return None
    end_text, cursor = _pdf_token(data, cursor)
    restore, end = _pdf_token(data, cursor)
    expected_size, expected_color, expected_x, expected_y = expected[label]
    x, y = position
    if (end_text == b"ET" and restore == b"Q" and font_size == expected_size
            and color == expected_color
            and abs(x - expected_x) < _POSITION_PT and abs(y - expected_y) < _POSITION_PT):
        return label, end
    return None


def _match_print_text(data, cursor, fonts, expected):
    prefix, cursor = _pdf_tokens(data, cursor, 8)
    r, g, b, fill, begin, font, size, select_font = prefix
    if (fill != b"rg" or begin != b"BT" or select_font != b"Tf" or not font.startswith(b"/")
            or font[1:] not in fonts or not all(_NUMBER.fullmatch(token) for token in (r, g, b, size))):
        return None
    position, cursor = _print_text_position(data, cursor)
    return _print_text_end(data, cursor, float(size), (float(r), float(g), float(b)), position, expected)


def _legacy_red_operator(tokens, operation):
    *rgb, operator = tokens
    return (operator == operation and all(_NUMBER.fullmatch(token) for token in rgb)
            and tuple(map(float, rgb)) == _LEGACY_SCALE_COLOR)


def _match_legacy_print_text(data, cursor, fonts, expected):
    # 旧版由 PyMuPDF 生成。另存清理可将红色运算符移到 BT 之前，将 Tm 改写成 TD。
    first, after_first = _pdf_token(data, cursor)
    if first == b"BT":
        position, cursor = _print_text_position(data, after_first)
        font_tokens, cursor = _pdf_tokens(data, cursor, 3)
        colors, cursor = _pdf_tokens(data, cursor, 8)
        stroke, fill = colors[:4], colors[4:]
    else:
        colors, cursor = _pdf_tokens(data, cursor, 9)
        fill, stroke, begin = colors[:4], colors[4:8], colors[8]
        if begin != b"BT":
            return None
        font_tokens, cursor = _pdf_tokens(data, cursor, 3)
        position, cursor = _print_text_position(data, cursor)
    font, size, select_font = font_tokens
    if (select_font != b"Tf" or not font.startswith(b"/") or font[1:] not in fonts
            or not _NUMBER.fullmatch(size) or not _legacy_red_operator(stroke, b"RG")
            or not _legacy_red_operator(fill, b"rg")):
        return None
    return _print_text_end(data, cursor, float(size), _LEGACY_SCALE_COLOR, position, expected)


def _print_text_blocks(data, fonts, expected, legacy_marks):
    """Find candidate operators without interpreting strings, comments or image bytes as code."""
    found = []
    cursor = 0
    while (token := _STREAM_TOKEN.search(data, cursor)) is not None:
        cursor = token.end()
        kind = token[0]
        if kind == b"BI":
            return []
        if kind == b"q":
            match = _match_print_text(data, cursor, fonts, expected)
            if match is None and legacy_marks:
                match = _match_legacy_print_text(data, cursor, fonts, legacy_marks)
            if match:
                label, cursor = match
                found.append((label, token.start(), cursor))
        elif kind == b"%":
            end = _LINE_END.search(data, cursor)
            if not end:
                break
            cursor = end.end()
        elif kind == b"<":
            if data[cursor : cursor + 1] == b"<":
                cursor += 1
                continue
            end = data.find(b">", cursor)
            if end < 0:
                return []
            cursor = end + 1
        else:
            cursor = _literal_string_end(data, cursor)
            if cursor is None:
                return []
    return found


def _print_text_expected(page, layout):
    from .pdf_renderer import MM_TO_PT, PAPER_SIZES_MM

    slot = layout["page_slots"].index(page.number)
    row, column = divmod(slot, layout["columns"])
    if layout["order"] == "column":
        column, row = divmod(slot, layout["rows"])
    page_label = f"{row + 1}-{column + 1}"
    sheet = page.mediabox
    ink = (0.16, 0.24, 0.27)
    marks = {page_label: (48, ink, 18, sheet.height - 78)}
    paper = sorted((sheet.width, sheet.height))
    for label, dimensions in PAPER_SIZES_MM.items():
        if all(abs(pt - mm * MM_TO_PT) < _POSITION_PT for pt, mm in zip(paper, dimensions)):
            footer = f"{label} 100% | {page_label} | {page.number + 1}/{page.parent.page_count} | plt-guide-v1"
            marks[footer] = (8, ink, 28, 12)
    if layout["rows"] == layout["columns"] == 1:
        marks[f"SINGLE 100% | {page_label} | 1/1 | plt-guide-v1"] = (8, ink, 28, 12)
    scale_frame = None
    if page.number == 0:
        # 与 pdf_renderer.append_scale_marker 使用同一标尺及定位公式。
        margin = layout["crop_margins_mm"]["left"] * MM_TO_PT
        side = 50 * MM_TO_PT
        x = max(12, sheet.width - max(margin, 12) - side - 12)
        y = max(side + 36, sheet.height - max(margin * 0.55, 18)) - side
        marks[_SCALE_LABEL] = (10, (1, 0, 0), x + side / 2 - 31, y - 18)
        scale_frame = (x, y, x + side, y + side)
    return marks, page_label, scale_frame


def _has_scale_frame(page, frame, fitz):
    expected = fitz.Rect(frame) * page.transformation_matrix
    return any(drawing["type"] == "s" and drawing["color"] == (1, 0, 0)
               and abs(drawing["width"] - 1) < _POSITION_PT
               and len(drawing["items"]) == 1 and drawing["items"][0][0] == "re"
               and all(abs(a - b) < _POSITION_PT for a, b in zip(drawing["rect"], expected))
               for drawing in page.get_drawings())


def _legacy_scale_mark(page, fitz):
    from .pdf_renderer import MM_TO_PT

    # 仅接受首页连续绘制的旧版标尺。正文里的同名标注须保留。
    labels = {
        span["seqno"] - 1: span["chars"][0][2]
        for span in page.get_texttrace()
        if span["font"] == "Helvetica" and span["size"] == _LEGACY_SCALE_FONT_SIZE
        and span["color"] == _LEGACY_SCALE_COLOR and span["dir"] == (1, 0)
        and span["type"] == 0 and span["opacity"] == 1 and span["chars"]
        and "".join(chr(char[0]) for char in span["chars"] if char[0] >= 0) == _LEGACY_SCALE_LABEL
    }
    if not labels:
        return None
    matches = []
    for drawing in page.get_drawings():
        if (drawing["seqno"] not in labels or drawing["type"] != "s"
                or drawing["color"] != _LEGACY_SCALE_COLOR or drawing["stroke_opacity"] != 1
                or abs(drawing["width"] - 0.7) >= _POSITION_PT or drawing["dashes"] != "[] 0"
                or len(drawing["items"]) != 1 or drawing["items"][0][0] != "re"):
            continue
        rect = drawing["rect"]
        if any(abs(side - 50 * MM_TO_PT) >= _POSITION_PT for side in (rect.width, rect.height)):
            continue
        origin = fitz.Point(rect.x0 + 8 * MM_TO_PT, rect.y1 + 5 * MM_TO_PT)
        if any(abs(a - b) >= _POSITION_PT for a, b in zip(origin, labels[drawing["seqno"]])):
            continue
        x, y = origin * ~page.transformation_matrix
        matches.append((_LEGACY_SCALE_FONT_SIZE, _LEGACY_SCALE_COLOR, x, y))
    if len(matches) == 1:
        return matches[0]
    return None


def _text_signature(page):
    return Counter((span["font"], span["size"], span["color"], span["dir"], span["type"],
                    span["opacity"], span["chars"]) for span in page.get_texttrace())


def _only_expected_text_removed(page, copied, labels, expected, fitz):
    before, after = _text_signature(page), _text_signature(copied)
    if after - before:
        return False
    removed = Counter()
    for (font, size, color, direction, mode, opacity, chars), count in (before - after).items():
        label = "".join(chr(char[0]) for char in chars if char[0] >= 0)
        if label not in labels or font != "Helvetica" or direction != (1, 0) or mode != 0 or opacity != 1:
            return False
        expected_size, expected_color, x, y = expected[label]
        point = fitz.Point(x, y) * page.transformation_matrix
        if (abs(size - expected_size) >= _POSITION_PT or len(color) != len(expected_color)
                or any(abs(a - b) >= 1e-6 for a, b in zip(color, expected_color))
                or any(abs(a - b) >= _POSITION_PT for a, b in zip(chars[0][2], point))):
            return False
        removed[label] += count
    return removed == Counter(labels)


def without_internal_print_text(page, fitz):
    """Return an owned one-page copy after confirming only service text was removed."""
    from .pdf_to_plt import read_pdf_layout_metadata_from_document

    layout = read_pdf_layout_metadata_from_document(page.parent)
    if not layout:
        return None
    expected, page_label, scale_frame = _print_text_expected(page, layout)
    fonts = {name.encode("ascii") for _, _, kind, font, name, encoding, parent in page.get_fonts(full=True)
             if kind == "Type1" and font == "Helvetica" and encoding == "WinAnsiEncoding"
             and parent == 0 and name.isascii()}
    if not fonts:
        return None
    legacy_marks = {}
    if page.number == 0 and (legacy_scale := _legacy_scale_mark(page, fitz)) is not None:
        legacy_marks[_LEGACY_SCALE_LABEL] = legacy_scale
    streams = {}
    blocks = {}
    for index, xref in enumerate(page.get_contents()):
        data = page.parent.xref_stream(xref)
        if data and (b"Tj" in data or b"TJ" in data):
            for label, start, end in _print_text_blocks(data, fonts, expected, legacy_marks):
                blocks.setdefault(label, []).append((index, start, end))
                streams[index] = data
    confirmed = {label: locations[0] for label, locations in blocks.items() if len(locations) == 1}
    # 页码可能和裁片编号相同，只有同页还有匹配的系统页脚才剔除。
    if not any(label.endswith(" | plt-guide-v1") for label in confirmed):
        confirmed.pop(page_label, None)
    if _SCALE_LABEL in confirmed and not _has_scale_frame(page, scale_frame, fitz):
        confirmed.pop(_SCALE_LABEL)
    if not confirmed:
        return None
    expected.update(legacy_marks)
    copy_doc = fitz.open()
    try:
        copy_doc.insert_pdf(page.parent, from_page=page.number, to_page=page.number, links=False)
        copied = copy_doc[0]
        references = copied.get_contents()
        edits = {}
        for index, start, end in confirmed.values():
            edits.setdefault(index, []).append((start, end))
        for index, locations in edits.items():
            content = streams[index]
            for start, end in sorted(locations, reverse=True):
                content = content[:start] + b"\n" + content[end:]
            # 不改写副本里也可能被 Form 等其他对象共享的流。
            xref = copy_doc.get_new_xref()
            copy_doc.update_object(xref, "<<>>")
            copy_doc.update_stream(xref, content)
            references[index] = xref
        copy_doc.xref_set_key(copied.xref, "Contents", "[" + " ".join(f"{xref} 0 R" for xref in references) + "]")
        if not _only_expected_text_removed(page, copied, confirmed.keys(), expected, fitz):
            copy_doc.close()
            return None
        return copy_doc
    except Exception:
        copy_doc.close()
        raise


def text_outline_page(page, fitz, selections=None, removed=None, *, strip_internal=False):
    """Return an owning document and text-only page in display coordinates."""
    if strip_internal:
        cleaned = without_internal_print_text(page, fitz)
        if cleaned is not None:
            with cleaned:
                return text_outline_page(cleaned[0], fitz, selections, removed)
    if selections:
        from .pdf_print_text import page_without_print_text

        copied = page_without_print_text(page, selections, fitz)
        if copied:
            copy_doc, copy_page = copied
            try:
                outlines = text_outline_page(copy_page, fitz)
                if removed is not None:
                    removed.extend(item["kind"] for item in selections)
                return outlines
            finally:
                copy_doc.close()
    visible = [
        span
        for span in page.get_texttrace()
        if span.get("type") in (0, 1, 2)
        and span.get("opacity", 1) > 0
        and any(not chr(char[0]).isspace() for char in span.get("chars", ()) if char[0] >= 0)
    ]
    if not visible:
        return None

    original_root = ElementTree.fromstring(page.get_svg_image(text_as_path=True))
    root = copy.deepcopy(original_root)
    _prune(root, True)
    glyphs = [
        item
        for item in root.iter()
        if item.tag == f"{{{SVG}}}use" and not item.attrib.get("data-text", "").isspace()
    ]
    if not glyphs:
        raise ValueError("PDF 文字轮廓无法提取，请核对原始 PDF 或换用其他文件")

    document = fitz.open("svg", ElementTree.tostring(root, encoding="utf-8"))
    try:
        result = document[0]
        complex_clip = any(
            drawing.get("type") == "clip"
            and (len(drawing.get("items", ())) != 1 or drawing["items"][0][0] != "re")
            for drawing in result.get_drawings(extended=True)
        )
        white_ink = any(
            span.get("color") and all(channel >= 1 for channel in span["color"]) for span in visible
        )
        if complex_clip or white_ink or _potential_overlap(page, visible, fitz):
            rendered = _visible_overlap_text(
                original_root,
                root,
                fitz,
                result.rect.width,
                result.rect.height,
                force_raster=complex_clip,
            )
            if rendered is False:
                document.close()
                return None
            if rendered is not None:
                document.close()
                return rendered, rendered[0]
        if white_ink:
            # Visible white text needs dark plotting ink after its contrast was
            # checked against the background. Hidden white-on-white was dropped.
            for glyph in glyphs:
                style = glyph.get("style", "")
                if style:
                    raise ValueError("PDF 文字颜色格式无法安全转换")
                if glyph.get("fill") != "none":
                    glyph.set("fill", "#000000")
                if glyph.get("stroke", "none") != "none":
                    glyph.set("stroke", "#000000")
            document.close()
            document = fitz.open("svg", ElementTree.tostring(root, encoding="utf-8"))
            result = document[0]
        return document, result
    except Exception:
        document.close()
        raise
