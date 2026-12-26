"""识别可从默认拼版排除的前置说明页。"""

from collections import Counter
import re

from .pdf_shared_layout import _PIECE_LABEL, detect_verified_cover


_ILLUSTRATION_TITLES = {'效果图', '款式图', '成品图', '成品效果图', '款式效果图'}
_ASSEMBLY_TITLES = {'拼接示意图', '拼版示意图', '拼贴示意图', '排版示意图', 'assemblydiagram'}
_PRINT_INSTRUCTIONS = re.compile(r'打印|拼接|拼版|尺码表|尺寸表|打印比例')
_PAGE_NUMBER = re.compile(
    r'(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)|第\s*(\d{1,3})\s*页\s*[,，]?\s*共\s*(\d{1,3})\s*页'
)
_GRID_NUMBERS = re.compile(r'\d{1,2}(?:\s+\d{1,2})?')
_CM_MEASUREMENT = re.compile(r'\d+(?:\.\d+)?\s*(?:cm|厘米)', re.I)


def detect_leading_cover_pages(document, fitz):
    """返回原页索引，证据不足时保留参与页。"""
    from .pdf_to_plt import read_pdf_layout_metadata_from_document

    if len(document) < 3:
        return []
    layout = read_pdf_layout_metadata_from_document(document)
    if layout and layout.get('complete_layout'):
        return []

    first = document[0]
    lines = _normalized_lines(first)
    purpose = _illustrated_cover_purpose(first, lines, fitz)
    if purpose:
        if _is_assembly_thumbnail(document[1], fitz) and _numbered_pattern_body(document, 2, fitz):
            return [0, 1]
        if _numbered_pattern_body(document, 1, fitz):
            return [0]
        if purpose == 'illustration' and _grid_pattern_body(document, fitz):
            return [0]

    return [0] if detect_verified_cover(document, fitz, strict_title=True) else []


def detect_cover_review_pages(document, fitz):
    """返回供用户核对的候选原页。识别结果不等同于默认排除。"""
    from .pdf_to_plt import read_pdf_layout_metadata_from_document

    if len(document) < 5:
        return []
    layout = read_pdf_layout_metadata_from_document(document)
    if layout and layout.get('complete_layout'):
        return []

    first = document[0]
    if first.rotation or next(iter(first.annots() or ()), None):
        return []
    boxes = _image_boxes(first, fitz)
    first_area = first.rect.get_area()
    if not any(box.get_area() >= .1 * first_area for box in boxes) or first.get_cdrawings():
        return []
    if len(boxes) == 2 and _reviewable_numbered_body_after_overview(document, fitz):
        return [0]
    if any(_has_sparse_pattern_ink(first, box, fitz) for box in boxes):
        return []

    if (len(boxes) == 1 and boxes[0].get_area() >= .9 * first_area
            and not first.get_text().strip() and _assembly_thumbnail_box(document[1], fitz) is not None
            and _same_sheet(first.rect, document[1].rect)
            and _same_sheet(first.rect, document[2].rect, transposed=True)
            and _numbered_pattern_body(document, 2, fitz)):
        return [0, 1]
    if (len(boxes) == 2 and max(box.get_area() for box in boxes) >= .9 * first_area
            and _reviewable_grid_front(document, fitz)):
        return [0]
    return _reviewable_instruction_booklet(document, boxes, fitz)


def _same_sheet(first, second, *, transposed=False):
    sides = (second.height, second.width) if transposed else (second.width, second.height)
    return abs(first.width - sides[0]) <= .5 and abs(first.height - sides[1]) <= .5



def _reviewable_numbered_body_after_overview(document, fitz):
    """异纸幅缩略总览加连续编号正文，仅提示用户核对原首页。"""
    first = document[0]
    if first.get_text().strip() or any(_same_sheet(first.rect, document[1].rect, transposed=value)
                                      for value in (False, True)):
        return False
    images = first.get_image_info(xrefs=True)
    if len(images) != 2:
        return False
    overview, badge = sorted(images, key=lambda image: fitz.Rect(image['bbox']).get_area(), reverse=True)
    badge_box = fitz.Rect(badge['bbox'])
    if (fitz.Rect(overview['bbox']).get_area() < .9 * first.rect.get_area()
            or not badge['xref'] or badge['xref'] == overview['xref']
            or badge_box.get_area() > .02 * first.rect.get_area()
            or badge_box.x0 < .65 * first.rect.width or badge_box.y0 < .85 * first.rect.height):
        return False
    right = first.rect.x1 - badge_box.x1
    bottom = first.rect.y1 - badge_box.y1
    for page in document.pages(1):
        images = page.get_image_info(xrefs=True)
        if page.rotation or len(images) != 1 or images[0]['xref'] != badge['xref']:
            return False
        box = fitz.Rect(images[0]['bbox'])
        if (not page.rect.contains(box)
                or abs(box.width - badge_box.width) > .5 or abs(box.height - badge_box.height) > .5
                or abs(page.rect.x1 - box.x1 - right) > .5 or abs(page.rect.y1 - box.y1 - bottom) > .5):
            return False
    return _numbered_pattern_body(document, 1, fitz)


def _reviewable_grid_front(document, fitz):
    """只有同纸幅的完整二维编号页组和同一页角图，才提示核对首页。"""
    sheet = document[0].rect
    indexes = []
    for page in document.pages(1):
        if page.rotation or not _same_sheet(sheet, page.rect):
            return False
        matches = [match.groups() for line in page.get_text().splitlines()
                   if (match := re.fullmatch(r'([1-9]\d?)[-－]([1-9]\d?)', line.strip()))]
        if len(matches) != 1:
            return False
        indexes.append(tuple(map(int, matches[0])))
    rows, columns = indexes[-1]
    if (min(rows, columns) < 2 or rows * columns != len(indexes)
            or indexes != [(r + 1, c + 1) for r in range(rows) for c in range(columns)]
            or not _body_has_printable_geometry(document, 1, fitz)):
        return False

    first = document[0]
    images = first.get_image_info(xrefs=True)
    if len(images) != 2:
        return False
    cover, badge = sorted(images, key=lambda image: fitz.Rect(image['bbox']).get_area(), reverse=True)
    area = first.rect.get_area()
    badge_box = fitz.Rect(badge['bbox'])
    if (not badge['xref'] or not cover['xref']
            or badge_box.get_area() > .02 * area or badge_box.x0 < .65 * first.rect.width
            or badge_box.y0 < .85 * first.rect.height):
        return False
    for page in document.pages(1):
        images = page.get_image_info(xrefs=True)
        if len(images) != 1 or any(images[0][key] != badge[key] for key in ('xref', 'bbox', 'transform')):
            return False
    return True


def _reviewable_instruction_booklet(document, cover_images, fitz):
    """用原生印刷说明与另一纸幅的成组裁片共同定位说明册边界。"""
    first = document[0]
    if (first.rect.width < first.rect.height + 24
            or any(box.get_area() >= .78 * first.rect.get_area() for box in cover_images)
            or not any(_has_illustration_tones(first, box, fitz, require_colour=True) for box in cover_images)):
        return []
    guide = assembly = False
    start = None
    for index in range(1, len(document)):
        page = document[index]
        if not _same_sheet(first.rect, page.rect):
            start = index
            break
        lines = _normalized_lines(page)
        text = ' '.join(page.get_text().casefold().split())
        if (page.rotation or next(iter(page.annots() or ()), None) or len(lines) < 4
                or not _only_print_decoration(page, page.get_cdrawings(), [], lines, fitz)):
            return []
        images = page.get_image_info()
        if any(fitz.Rect(image['bbox']).get_area() >= .5 * page.rect.get_area() for image in images):
            return []
        guide |= ('printinginstructions' in lines and 'instructions pages' in text
                  and ('actual size' in text or '100%' in text))
        assembly |= 'assembleyourpattern' in lines

    if (not guide or not assembly or start is None or len(document) - start < 4
            or not _same_sheet(first.rect, document[start].rect, transposed=True)
            or not _body_has_printable_geometry(document, start, fitz, count=len(document) - start)):
        return []
    mark_counts = Counter()
    marks_by_page = []
    has_cut_label = False
    for index in range(start, len(document)):
        page = document[index]
        if page.rotation or page.get_image_info() or not _same_sheet(document[start].rect, page.rect):
            return []
        text = page.get_text()
        page_numbers = re.findall(r'(?im)\bpage\s+(\d+)\s*$', text)
        if page_numbers != [str(index + 1)]:
            return []
        marks = {match for line in text.splitlines()
                 if re.fullmatch(r'\s*(?:[1-9]\d?[A-Z]\s*)+', line)
                 for match in re.findall(r'[1-9]\d?[A-Z]', line)}
        if len(marks) < 2:
            return []
        marks_by_page.append(marks)
        mark_counts.update(marks)
        has_cut_label |= bool(re.search(r'(?im)^\s*cut\s+[1-9]\d?\b', text))
    if not has_cut_label or set(mark_counts.values()) != {2}:
        return []
    # 每个拼口标记必须对应两页，整组纸样必须通过拼口彼此连通。
    seen = marks_by_page.pop()
    while marks_by_page:
        joined = [marks for marks in marks_by_page if marks & seen]
        if not joined:
            return []
        seen = seen.union(*joined)
        marks_by_page = [marks for marks in marks_by_page if marks not in joined]
    return list(range(start))


def _normalized_lines(page):
    return [re.sub(r'\s+', '', line).strip('：:').casefold()
            for line in page.get_text().splitlines() if line.strip()]


def _image_boxes(page, fitz):
    boxes = [fitz.Rect(image['bbox']) for image in page.get_image_info()]
    if len(boxes) > 64 or any(box.is_empty or not page.rect.contains(box) for box in boxes):
        return []
    merged = []
    for box in sorted(boxes, key=lambda item: (item.x0, item.x1, item.y0)):
        # 有些 PDF 把同一张照片写成上下相接的许多窄条。
        if (merged and abs(merged[-1].x0 - box.x0) <= .25
                and abs(merged[-1].x1 - box.x1) <= .25
                and abs(merged[-1].y1 - box.y0) <= .25):
            merged[-1].include_rect(box)
        else:
            merged.append(box)
    return merged


def _has_illustration_tones(page, box, fitz, *, require_colour=False):
    """在小图上确认整块色调变化，保留只有少量线墨的扫描图。"""
    if box.get_area() < .035 * page.rect.get_area() or min(box.width, box.height) < 48:
        return False
    scale = min(1, 192 / max(box.width, box.height))
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, colorspace=fitz.csRGB)
    pixels = pixmap.width * pixmap.height
    luminance = Counter()
    coloured = saturated = 0
    for red, green, blue in zip(*[iter(pixmap.samples)] * 3):
        luminance[(red + green + blue) // 96] += 1
        saturation = max(red, green, blue) - min(red, green, blue)
        coloured += saturation >= 20
        saturated += saturation >= 35
    tones = sum(count >= pixels * .025 for level, count in luminance.items() if level < 7)
    varied = tones >= 3 or tones >= 2 and saturated >= pixels * .12
    return bool(pixels and varied and (not require_colour or coloured >= pixels * .12))


def _has_sparse_pattern_ink(page, box, fitz):
    """在插图之外确认可能存在的浅底细线，整页保留交给用户选择。"""
    if min(box.width, box.height) < 36:
        return False
    scale = min(1, 192 / max(box.width, box.height))
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, colorspace=fitz.csGRAY)
    width, height = pixmap.width, pixmap.height
    samples = pixmap.samples
    if not samples or sum(value >= 200 for value in samples) < len(samples) * .5:
        return False
    paper = sorted(samples)[len(samples) // 2]
    # 淡色线稿平底附近灰度集中，粗描边也可能超过稀疏墨量阈值。
    # 仅对近似双色的线稿另外查连通性，不按照片的大块阴影判定裁片。
    levels = Counter(samples)
    dark = max((v for v in levels if v <= paper - 12), key=levels.get, default=0)
    two_tone = paper >= 180 and sum(
        count for value, count in levels.items()
        if abs(value - paper) <= 10 or abs(value - dark) <= 10
    ) >= len(samples) * .90
    contrast = 12 if two_tone and len(levels) <= 32 else 33
    ink = bytearray(value <= paper - contrast for value in samples)
    if not any(ink) or (not two_tone and (
            sum(value >= 200 for value in samples) < len(samples) * .72 or sum(ink) > len(ink) * .15)):
        return False

    for index, marked in enumerate(ink):
        if not marked:
            continue
        ink[index] = 0
        pending = [index]
        top, left = divmod(index, width)
        right, bottom = left, top
        while pending:
            y, x = divmod(pending.pop(), width)
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            for ny in range(max(0, y - 1), min(height, y + 2)):
                for nx in range(max(0, x - 1), min(width, x + 2)):
                    neighbor = ny * width + nx
                    if ink[neighbor]:
                        ink[neighbor] = 0
                        pending.append(neighbor)
        spans = (right - left) / width, (bottom - top) / height
        if min(spans) >= .32 and max(spans) >= .55:
            return True
    return False


def _illustrated_cover_purpose(page, lines, fitz):
    if not lines or page.rotation or next(iter(page.annots() or ()), None):
        return None
    text = ' '.join(lines)
    if _PIECE_LABEL.search(text):
        return None
    illustration = bool(_ILLUSTRATION_TITLES.intersection(lines) and _PRINT_INSTRUCTIONS.search(text))
    catalogue = len(lines) >= 3 and '纸样' in text and bool(_CM_MEASUREMENT.search(text))
    print_guide = '打印' in text and len(_CM_MEASUREMENT.findall(text)) >= 2
    if not (illustration or catalogue or print_guide):
        return None

    boxes = _image_boxes(page, fitz)
    if not boxes or any(box.get_area() >= page.rect.get_area() * .78 for box in boxes):
        return None
    if len(boxes) > 1 and any(_has_sparse_pattern_ink(page, box, fitz) for box in boxes):
        return None
    drawings = page.get_cdrawings()
    if not _only_print_decoration(page, drawings, boxes, lines, fitz):
        return None
    if illustration and any(_has_illustration_tones(page, box, fitz) for box in boxes):
        return 'illustration'
    # 无插图标题时，要求明确分开的目录插图或可核对尺寸的打印校验框。
    if catalogue and not drawings and len(boxes) >= 3:
        vertical = sorted(boxes, key=lambda box: box.y0)
        if all(a.y1 <= b.y0 + .25 for a, b in zip(vertical, vertical[1:])) and any(
            _has_illustration_tones(page, box, fitz, require_colour=True) for box in boxes
        ):
            return 'catalogue'
    if print_guide and len(boxes) >= 2 and _calibration_rectangles(drawings, text, fitz):
        if any(_has_illustration_tones(page, box, fitz, require_colour=True) for box in boxes):
            return 'print_guide'
    return None


def _calibration_rectangles(drawings, text, fitz):
    cm = {float(value) for value in re.findall(r'(\d+(?:\.\d+)?)\s*(?:cm|厘米)', text, re.I)}
    if len(drawings) != 1 or len(drawings[0].get('items', ())) != 1:
        return False
    item = drawings[0]['items'][0]
    if item[0] != 're':
        return False
    box = fitz.Rect(item[1]).normalize()
    return all(any(abs(side * 2.54 / 72 - value) < .08 for value in cm)
               for side in (box.width, box.height))


def _only_print_decoration(page, drawings, images, lines, fitz):
    """允许印刷框、轴向印刷线和小字形，保留无法解释的裁剪线。"""
    if not drawings:
        return True
    text = ' '.join(lines)
    calibration = _calibration_rectangles(drawings, text, fitz)
    panels = _adjacent_print_panels(drawings, images, fitz)
    width, height = page.rect.width, page.rect.height
    unexplained_strokes = []
    for drawing in drawings:
        color = _darkest_paint(drawing)
        if color is None:
            continue
        box = fitz.Rect(drawing['rect']).normalize()
        items = drawing.get('items', ())
        if max(box.width, box.height) <= 12:
            if box.width < 1.2 or box.height < 1.2:
                unexplained_strokes.extend(_thin_outline_edges(items, fitz))
            continue
        if not all(_rectilinear_print_item(item) for item in items):
            return False
        if calibration or tuple(box) in panels:
            continue
        if box.width < 1.2 or box.height < 1.2:
            unexplained_strokes.extend(_thin_outline_edges(items, fitz))
            continue
        enclosing_frame = box.width >= width * .72 and box.height >= height * .76
        filled_panel = drawing['type'] == 'f' and (
            any(box.contains(image) for image in images)
            or any(panel.contains(box) for panel in map(fitz.Rect, panels))
        )
        color_panel = ('尺码表' in text or '尺寸表' in text) and (
            drawing['type'] == 'f' and color and min(color) >= .65 and len(items) == 1
        )
        if not (enclosing_frame or filled_panel or color_panel):
            return False
    if _is_measurement_grid(unexplained_strokes, text):
        return True
    return not _has_independent_outline(unexplained_strokes)


def _is_measurement_grid(strokes, text):
    """只有存在尺码标记且所有线均是贯穿表格的行列，才按说明表处理。"""
    if len(strokes) < 8 or not ('尺码' in text or '尺寸' in text):
        return False
    xs = [x for line in strokes for x, _ in line]
    ys = [y for line in strokes for _, y in line]
    width, height = max(xs)-min(xs), max(ys)-min(ys)
    horizontal, vertical = set(), set()
    for (x, y), (u, v) in strokes:
        if y == v and abs(x-u) >= width-1:
            horizontal.add(round(y))
        elif x == u and abs(y-v) >= height-1:
            vertical.add(round(x))
        else:
            return False
    return len(horizontal) >= 4 and len(vertical) >= 4


def _darkest_paint(drawing):
    # PDF 的描边和填充独立绘制，检查其中任何深色可见墨迹。
    paints = [drawing.get(paint) for paint, opacity in (('color', 'stroke_opacity'), ('fill', 'fill_opacity'))
              if drawing.get(paint) and drawing.get(opacity, 1) > 0]
    if not paints:
        return None
    darkest = min(paints, key=min)
    return darkest if min(darkest) < .995 else None


def _thin_outline_edges(items, fitz):
    """细长填充条与独立直线都可能构成裁片边缘，按同一端点图核对。"""
    for item in items:
        if item[0] in ('l', 'c'):
            yield item[1], item[-1]
        elif item[0] == 're':
            rect = fitz.Rect(item[1]).normalize()
            corners = (rect.tl, rect.tr, rect.br, rect.bl, rect.tl)
            yield from zip(corners, corners[1:])


def _has_independent_outline(strokes):
    # 分次绘制的轴向线也可能组成同一裁剪轮廓。按端点连通后，
    # 保留在两个方向都有足够跨度的独立线组。
    # 纸样的同一边可由若干窄矩形或曲线组成。只在判别时把相距一笔宽的端点视为相邻。
    cells = {}
    def endpoint(point):
        x, y = point
        key = int(x), int(y)
        for i in range(key[0] - 1, key[0] + 2):
            for j in range(key[1] - 1, key[1] + 2):
                for cx, cy in cells.get((i, j), ()):
                    if abs(cx - x) <= 1 and abs(cy - y) <= 1:
                        return cx, cy
        cells.setdefault(key, []).append((x, y))
        return x, y

    neighbors = {}
    for start, end in strokes:
        a, b = endpoint(start), endpoint(end)
        if a != b:
            neighbors.setdefault(a, set()).add(b)
            neighbors.setdefault(b, set()).add(a)
    while neighbors:
        start = next(iter(neighbors))
        pending = [start]
        x0 = x1 = start[0]
        y0 = y1 = start[1]
        while pending:
            point = pending.pop()
            links = neighbors.pop(point, None)
            if links is None:
                continue
            x, y = point
            x0, x1 = min(x0, x), max(x1, x)
            y0, y1 = min(y0, y), max(y1, y)
            pending.extend(links)
        if min(x1 - x0, y1 - y0) >= 12:
            return True
    return False


def _adjacent_print_panels(drawings, images, fitz):
    # 标题、印刷说明和效果图可以放在拼接的矩形栏目内。单独的
    # 大矩形不算栏目，保留可能是裁片边界的独立矩形。
    rectangles = set()
    for drawing in drawings:
        box = fitz.Rect(drawing['rect']).normalize()
        items = drawing.get('items', ())
        if (box.width >= 100 and box.height >= 32 and items
                and all(_rectilinear_print_item(item) for item in items)):
            rectangles.add(tuple(box))
    if len(rectangles) > 40:
        return set()
    panels = set()
    for left in rectangles:
        if not any((fitz.Rect(left) & image).get_area() >= image.get_area() * .6 for image in images):
            continue
        pending = set(rectangles)
        pending.remove(left)
        connected = {left}
        frontier = [left]
        while frontier:
            box = frontier.pop()
            adjacent = {other for other in pending if _shares_panel_edge(box, other)}
            connected.update(adjacent)
            frontier.extend(adjacent)
            pending.difference_update(adjacent)
        if len(connected) >= 2:
            panels.update(connected)
    return panels


def _shares_panel_edge(first, second):
    left, top, right, bottom = first
    x, y, u, v = second
    if abs(right - x) <= 1.2 or abs(u - left) <= 1.2:
        return min(bottom, v) - max(top, y) >= .9 * min(bottom - top, v - y)
    if abs(bottom - y) <= 1.2 or abs(v - top) <= 1.2:
        return min(right, u) - max(left, x) >= .9 * min(right - left, u - x)
    return False


def _rectilinear_print_item(item):
    if item[0] == 're':
        return True
    if item[0] not in ('l', 'c'):
        return False
    x = [point[0] for point in item[1:]]
    y = [point[1] for point in item[1:]]
    sides = max(x) - min(x), max(y) - min(y)
    return min(sides) <= 1.2 or max(sides) <= 5


def _assembly_thumbnail_box(page, fitz):
    lines = _normalized_lines(page)
    if (len(lines) != 1 or lines[0] not in _ASSEMBLY_TITLES
            or next(iter(page.annots() or ()), None)):
        return None
    boxes = _image_boxes(page, fitz)
    if page.rotation or page.get_cdrawings() or len(boxes) != 1:
        return None
    box = boxes[0]
    return box if .1 <= box.get_area() / page.rect.get_area() <= .68 else None


def _is_assembly_thumbnail(page, fitz):
    box = _assembly_thumbnail_box(page, fitz)
    if box is None:
        return False
    scale = min(1, 192 / max(box.width, box.height))
    image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, colorspace=fitz.csGRAY)
    if not image.width or not image.height:
        return False
    ink = [value < 144 for value in image.samples]
    rows = [ink[i:i + image.width] for i in range(0, len(ink), image.width)]
    # 拼接缩略图须能看到两个方向的网格，低密度边框或照片本身不够。
    return _has_separated_grid_lines(rows) and _has_separated_grid_lines(list(zip(*rows)))


def _has_separated_grid_lines(rows):
    if not rows:
        return False
    limit = len(rows[0]) * .68
    solid = [index for index, row in enumerate(rows) if sum(row) >= limit]
    groups = [index for index, prev in zip(solid[1:], solid) if index - prev >= 5]
    return len(groups) >= 2


def _numbered_pattern_body(document, start, fitz):
    count = len(document) - start
    if count < 4:
        return False
    first_page_rect = document[start].rect
    for index in range(start, len(document)):
        page = document[index]
        if (abs(page.rect.width - first_page_rect.width) > .5
                or abs(page.rect.height - first_page_rect.height) > .5):
            return False
        numbered = [(int(a or c), int(b or d)) for a, b, c, d in _PAGE_NUMBER.findall(page.get_text())
                    if int(b or d) == count]
        if numbered != [(index - start + 1, count)]:
            return False
    return _body_has_printable_geometry(document, start, fitz)


def _grid_pattern_body(document, fitz):
    if len(document) < 5:
        return False
    # 制图软件常把第一个格子输出为“1 1”，随后按 PDF 文字块拆开两个坐标。
    if '11' not in _normalized_lines(document[1]):
        return False
    coordinates = [_grid_coordinates(document[index]) for index in range(1, min(7, len(document)))]
    if coordinates[0] != (1, 1) or None in coordinates or len(set(coordinates)) < 4:
        return False
    return _body_has_printable_geometry(document, 1, fitz)


def _grid_coordinates(page):
    tokens = [line.strip() for line in page.get_text().splitlines() if _GRID_NUMBERS.fullmatch(line.strip())]
    if not tokens:
        return None
    pair = tokens[0].split()
    if len(pair) == 2:
        return tuple(map(int, pair))
    if len(tokens) >= 2 and tokens[1].isdigit():
        return int(tokens[1]), int(tokens[0])
    return None


def _body_has_printable_geometry(document, start, fitz, *, count=2):
    for index in range(start, start + count):
        page = document[index]
        if not any(
            (color := drawing.get('color') or drawing.get('fill'))
            and min(color) < .9
            and max(fitz.Rect(drawing['rect']).width, fitz.Rect(drawing['rect']).height) >= 72
            and any(not _rectilinear_print_item(item) for item in drawing['items'])
            for drawing in page.get_cdrawings()
        ):
            return False
    return True
