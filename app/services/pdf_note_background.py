"""识别说明页上带双行正文的重复印刷底色。"""
from collections import defaultdict
import re


_INSTRUCTIONS = re.compile(r'说明|\b(?:sewing|printing|assembly) instructions\b', re.IGNORECASE)
# 同一模板的行间距和两列正文对齐可有半个 PDF 点的舍入差。
_LAYOUT_TOLERANCE_PT = 0.5


def _orthogonal(item):
    """判断是否仅由说明页常见的矩形或水平、垂直表格线组成。"""
    return item[0] == 're' or (item[0] == 'l' and
                              min(abs(a - b) for a, b in zip(item[1], item[2])) <= 0.02)


def has_pattern_geometry(page):
    """用另页具有可观跨度的多节非正交描边确认独立的纸样主体。"""
    width, height = page.cropbox.width, page.cropbox.height
    for drawing in page.get_cdrawings():
        if (drawing['type'] not in ('s', 'fs') or drawing.get('stroke_opacity') != 1
                or not drawing.get('color') or min(drawing['color']) >= 1):
            continue
        left, top, right, bottom = drawing['rect']
        if right - left < 0.12 * width or bottom - top < 0.08 * height:
            continue
        bends = 0
        for item in drawing['items']:
            if not _orthogonal(item):
                bends += 1
                if bends == 4:
                    return True
    return False


def _tinted_band(drawing, width, height):
    """识别不带描边且与页边留空的浅色宽底块，单独匹配时没有删除依据。"""
    if (drawing['type'] != 'f' or drawing.get('fill_opacity') != 1 or drawing.get('layer')
            or len(drawing['items']) != 1 or drawing['items'][0][0] != 're'):
        return False
    fill = drawing.get('fill')
    if not fill or not 0.9 <= min(fill) < 1:
        return False
    left, top, right, bottom = drawing['rect']
    span, depth = right - left, bottom - top
    return (0.03 * width < left < right < 0.97 * width and 0 < top < bottom < height
            and span >= 0.6 * width and depth >= 12 and span >= 8 * depth)


def _touches_another_fill(band, fills):
    """底块须与其他填充分开，避免保留相邻内容时改变共同外沿。"""
    left, top, right, bottom = band['rect']
    for other in fills:
        if other is not band:
            x0, y0, x1, y1 = other['rect']
            if x0 <= right and x1 >= left and y0 <= bottom and y1 >= top:
                return True
    return False


def _native_text(page):
    """只将正常不透明、水平的原生深色正文计入说明页证据。"""
    return [span for span in page.get_texttrace()
            if span['type'] == 0 and span['opacity'] == 1 and span['dir'] == (1.0, 0.0)
            and isinstance(span['color'], tuple) and max(span['color'], default=1) < 0.65
            and span['chars']]


def _is_note_heading(span, height):
    """识别页首简短说明标题，避免把正文中恰好出现的关键词当成标题。"""
    if span['bbox'][3] > 0.18 * height or len(span['chars']) > 36:
        return False
    label = ''.join(chr(char[0]) for char in span['chars'] if 0 <= char[0] <= 0x10FFFF)
    return bool(_INSTRUCTIONS.search(label))


def _table_row(drawing, spans):
    """用底块之后的标题列和正文列确认固定的双行表格结构。"""
    left, top, right, bottom = drawing['rect']
    cells = []
    for span in spans:
        x0, y0, x1, y1 = span['bbox']
        if drawing['seqno'] < span['seqno'] and left < x0 < x1 < right and top < y0 < y1 < bottom:
            x, baseline = span['chars'][0][2]
            cells.append((baseline, x, len(span['chars'])))
    if len(cells) != 3:
        return None
    (y0, x0, _), (y1, x1, body_length), (y2, x2, _) = sorted(cells)
    if (abs(y0 - y1) > _LAYOUT_TOLERANCE_PT or y2 - y1 < 6 or x1 - x0 < 10
            or abs(x1 - x2) > _LAYOUT_TOLERANCE_PT or body_length < 15):
        return None
    return x0 - left, x1 - left, y0 - top, y2 - top


def inspect_note_backgrounds(page, drawings):
    """返回已证同模板底块序号，交由转换器在可见性计算后省略落笔。"""
    if page.rotation or len(drawings) > 96:
        return set()
    if any(len(d['items']) != 1 or not _orthogonal(d['items'][0]) for d in drawings):
        return set()
    width, height = page.rect.width, page.rect.height
    fills = [drawing for drawing in drawings if drawing['type'] in ('f', 'fs')]
    bands = [drawing for drawing in fills if _tinted_band(drawing, width, height)
             and not _touches_another_fill(drawing, fills)]
    if len(bands) < 3:
        return set()
    # 裁切窗、混合组、图像或阴影会使平面表格证据含糊，整个页面保持原样。
    if (any(d['type'] in ('clip', 'group') for d in page.get_cdrawings(extended=True))
            or any(paint[0] not in ('stroke-path', 'fill-path', 'fill-text') for paint in page.get_bboxlog())):
        return set()
    spans = _native_text(page)
    if len(spans) < 12 or not any(_is_note_heading(span, height) for span in spans):
        return set()
    groups = defaultdict(list)
    for band in bands:
        row = _table_row(band, spans)
        if row is None:
            continue
        left, top, right, bottom = band['rect']
        template = tuple(round(value, 1) for value in (left, right, bottom - top, *row))
        groups[band['fill'], template].append((top, bottom, band['seqno']))
    result = set()
    for rows in groups.values():
        if len(rows) < 3:
            continue
        rows.sort()
        pitch = rows[1][0] - rows[0][0]
        if all(top > previous_bottom and abs(top - previous_top - pitch) <= _LAYOUT_TOLERANCE_PT
               for (previous_top, previous_bottom, _), (top, _, _) in zip(rows, rows[1:])):
            result.update(seqno for _, _, seqno in rows)
    return result
