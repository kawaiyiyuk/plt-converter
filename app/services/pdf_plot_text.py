"""Recover visible, native PDF text as original glyph outlines when possible."""

import copy
import math
from xml.etree import ElementTree

SVG = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
ElementTree.register_namespace("", SVG)
ElementTree.register_namespace("xlink", XLINK)

# Keep three RGB/RGBA renderings bounded even for unusually large pages.
_MAX_RENDER_PIXELS = 4_000_000
_MAX_RASTER_RUNS = 60_000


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


def _visible_overlap_text(original_root, text_root, fitz, width, height, force_raster=False):
    """Return None for intact vector text or a document of visible pixel runs."""
    no_text = copy.deepcopy(original_root)
    _prune(no_text, False)
    scale = min(4.0, math.sqrt(_MAX_RENDER_PIXELS / max(1, width * height)))
    if scale < 0.5:
        raise ValueError("PDF 文字遮挡区域过大，无法安全提取可见文字")
    full = _render_svg(original_root, fitz, scale)
    background = _render_svg(no_text, fitz, scale)
    letters = _render_svg(text_root, fitz, scale, alpha=True)
    if (full.width, full.height) != (background.width, background.height) or (
        full.width,
        full.height,
    ) != (letters.width, letters.height):
        raise ValueError("PDF 文字渲染尺寸不一致，无法安全提取可见文字")

    original, other, ink = full.samples, background.samples, letters.samples
    if original == other:
        return False
    runs = []
    visible_ink = missing_ink = False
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
                    visible_ink |= painted
                    missing_ink |= not painted
            if painted and start is None:
                start = x
            elif not painted and start is not None:
                runs.append((start, x, y))
                if len(runs) > _MAX_RASTER_RUNS:
                    raise ValueError("PDF 文字遮挡区域过于复杂，无法安全提取可见文字")
                start = None
    if not runs:
        return False
    # Keep vector outlines only if the underlying print genuinely changes wherever
    # they paint. Otherwise preserve just the visible parts.
    if not force_raster and visible_ink and not missing_ink:
        return None

    out = fitz.open()
    target = out.new_page(width=width, height=height)
    shape = target.new_shape()
    for start, end, y in runs:
        shape.draw_rect(fitz.Rect(start / scale, y / scale, end / scale, (y + 1) / scale))
    shape.finish(fill=(0, 0, 0), color=None)
    shape.commit()
    return out


def text_outline_page(page, fitz, selections=None, removed=None):
    """Return an owning document and text-only page in display coordinates."""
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
        raise ValueError("PDF 文字轮廓无法提取，请使用普通转换或原始 PDF")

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
