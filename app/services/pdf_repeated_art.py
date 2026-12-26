"""Positive evidence for separating repeated lettering from PDF scan ink."""

import re
from collections import Counter
from math import hypot, isfinite
from statistics import median
from xml.etree import ElementTree


def remove_straddling_image_isolation_paths(page, fitz, rotation):
    """Retry path removal in the image-only copy across the actual path bounds."""
    paper = page.rect if rotation is None else page.rect * ~rotation
    retry = fitz.Rect()
    for kind, bounds, *_ in page.get_bboxlog():
        if kind not in {'fill-path', 'stroke-path'} or not all(isfinite(value) for value in bounds):
            continue
        box = fitz.Rect(bounds)
        if not box.is_infinite and box.intersects(paper) and not paper.contains(box):
            retry.include_rect(box)
    if retry.is_empty or retry.is_infinite:
        return

    # 跨边的复合路径可能在全页隔离后残留。只在图片副本按实际外框重试，
    # 保留每个图像及其蒙版。调用方仍须复核副本是否清除其它绘制。
    page.add_redact_annot(retry + (-1, -1, 1, 1), fill=False, cross_out=False)
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                          graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                          text=fitz.PDF_REDACT_TEXT_NONE)


def _connected_pixels(pending, width):
    while pending:
        component = [pending.pop()]
        for index in component:
            x = index % width
            neighbors = (index - width, index + width,
                         index - 1 if x else -1, index + 1 if x + 1 < width else -1)
            for neighbor in neighbors:
                if neighbor in pending:
                    pending.remove(neighbor)
                    component.append(neighbor)
        yield component


def _glyph_components(mask):
    width = mask.width
    alpha = mask.samples
    pending = {index for index, value in enumerate(alpha) if value}
    items = []
    for component in _connected_pixels(pending, width):
        if len(items) == 32:
            return ()
        xs, ys = zip(*(divmod(index, width)[::-1] for index in component))
        left, top, right, bottom = min(xs), min(ys), max(xs) + 1, max(ys) + 1
        span, rise = right - left, bottom - top
        strong = [(x, y) for index, x, y in zip(component, xs, ys) if alpha[index] >= 128]
        if len(strong) < len(component) * 0.58:
            return ()
        # 归一化笔画块用于辨认同一字形在字带中的重复字位。
        cells = Counter(((x - left) * 12 // span, (y - top) * 12 // rise) for x, y in strong)
        bitmap = frozenset(cell for cell, count in cells.items() if count >= max(1, span * rise / 360))
        items.append((left, top, right, bottom, len(strong) / (span * rise), bitmap))
    return sorted(items)


def _is_glyph_row(items):
    height = median(bottom - top for _, top, _, bottom, _, _ in items)
    return (all(0.12 * height <= right - left <= 1.65 * height and density >= 0.27
                for left, _, right, _, density, _ in items)
            and max(item[1] for item in items) - min(item[1] for item in items) <= 0.16 * height
            and max(item[3] for item in items) - min(item[3] for item in items) <= 0.16 * height
            and all(left[2] <= right[0] for left, right in zip(items, items[1:])))


def _has_repeated_glyphs(items):
    prior = []
    repetitions = 0
    for *_, bitmap in items:
        if any(len(bitmap & other) >= 0.84 * len(bitmap | other) for other in prior):
            repetitions += 1
        else:
            prior.append(bitmap)
    return repetitions >= 3 and len(prior) >= 5


def _paired_lettering(document, fitz, entry, *, title):
    xref, mask_xref, width, height, *_ = entry
    if document.xref_get_key(xref, 'SMask') != ('xref', f'{mask_xref} 0 R'):
        return False
    mask = fitz.Pixmap(document, mask_xref)
    if mask.n != 1 or (mask.width, mask.height) != (width, height):
        return False
    items = _glyph_components(mask)
    if title:
        return 10 <= len(items) <= 24 and _is_glyph_row(items) and _has_repeated_glyphs(items)
    # 短字带须另有左侧图标，字形从图标右侧独立排成同一行。
    for split in (1, 2, 3):
        icons, glyphs = items[:split], items[split:]
        if 5 <= len(glyphs) <= 10 and max(item[2] for item in icons) < glyphs[0][0]:
            if max(item[2] for item in icons) <= width * 0.36 and _is_glyph_row(glyphs):
                return True
    return False


def _lettering_refs(document, pages, fitz):
    if not 2 <= len(pages) <= 32:
        return frozenset()
    resources = [document[index].get_images(full=True) for index in pages]
    # 同一图像在不同页面可用不同的资源名，引用编号和真实蒙版须相同。
    shared = set.intersection(*(set(entry[:4] for entry in entries) for entries in resources))
    eligible = [item for item in shared if item[1] and item[2] * item[3] <= 400_000
                and 3.5 * item[3] <= item[2] <= 18 * item[3]]
    if len(eligible) != 2:
        return frozenset()
    title, badge = sorted(eligible, key=lambda item: item[2] / item[3], reverse=True)
    if not (8 * title[3] <= title[2] and badge[2] <= 7 * badge[3]):
        return frozenset()
    if not _paired_lettering(document, fitz, title, title=True):
        return frozenset()
    if not _paired_lettering(document, fitz, badge, title=False):
        return frozenset()
    return title[0], badge[0]


def _label_placement(document, page_indexes, fitz, title, badge):
    from shapely import Polygon, box

    prior_axes = []
    varied = False
    for page_index in page_indexes:
        page = document[page_index]
        # 不为单个装饰候选解码大图。未知内嵌图随后也会参加实际叠压核对。
        resources = {entry[:4] for entry in page.get_images(full=True)}
        if sum(entry[2] * entry[3] for entry in resources) > 1_000_000:
            return False
        sheet = box(*(page.rect * page.derotation_matrix))
        entries = []
        for info in page.get_image_info(xrefs=True):
            a, b, c, d, e, f = info['transform']
            if not all(isfinite(value) for value in (a, b, c, d, e, f)):
                return False
            footprint = Polygon(((e, f), (e + a, f + b), (e + a + c, f + b + d), (e + c, f + d)))
            if not footprint.is_valid:
                return False
            visible = footprint.intersection(sheet)
            if not visible.is_empty:
                sliver = visible.area <= min(2, 0.005 * footprint.area)
                entries.append((info['xref'], visible, (a, b), hypot(a, b), sliver))
        titles = [item for item in entries if item[0] == title and not item[4]]
        badges = [item for item in entries if item[0] == badge and not item[4]]
        if not titles or len(titles) != len(badges):
            return False
        for label in [*titles, *badges]:
            if any(other is not label and label[1].intersects(other[1]) for other in entries):
                return False
        axes = []
        used = set()
        for _, shape, (a, b), length, _ in titles:
            axis = a / length, b / length
            matches = [index for index, (_, candidate, (c, d), span, _) in enumerate(badges)
                       if 0.30 <= span / length <= 0.86
                       and abs(axis[0] * c + axis[1] * d) >= 0.99 * span
                       and shape.distance(candidate) <= 0.20 * length]
            if len(matches) != 1 or matches[0] in used:
                return False
            used.add(matches[0])
            axes.append(axis)
            varied |= any(abs(axis[0] * x + axis[1] * y) < 0.97 for x, y in prior_axes)
        prior_axes.extend(axes)
    return varied


class RepeatedRasterLabels:
    """用同伴字带确认重复排印，只在图片副本过滤完整字形组成的长字带。"""

    def __init__(self, document, page_indexes, fitz):
        page_indexes = tuple(page_indexes)
        self.pages = frozenset()
        self.title = None
        self.fitz = fitz
        self.filtered = None
        self.isolated_pages = set()
        try:
            pair = _lettering_refs(document, page_indexes, fitz)
            if pair and _label_placement(document, page_indexes, fitz, *pair):
                self.pages = frozenset(page_indexes)
                self.title = pair[0]
        except (ValueError, RuntimeError):
            # 附加证明读不到时，交还原有描线流程。
            return

    def close(self):
        if self.filtered is not None:
            self.filtered.close()

    def _open(self, source):
        # XObject 替换只针对隔离副本，而且用透明图保留原来的绘制变换。
        with self.fitz.open(stream=source) as document:
            image = '<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8'
            mask = document.get_new_xref()
            document.update_object(mask, image + ' >>')
            document.update_stream(mask, b'\0')
            # 短字带左侧可能是带标题的小裁片，其像素仍交给常规描线。
            document.update_object(self.title, image + f' /SMask {mask} 0 R >>')
            document.update_stream(self.title, b'\0')
            self.filtered = self.fitz.open(stream=document.tobytes())

    def sample(self, page, rotation, source, isolate_page, params, pixels, scan, full, behind):
        """返回同一像素原点上的图片副本行缓冲，证据不足时返回 None。"""
        if page.number not in self.pages:
            return None
        try:
            if self.filtered is None:
                self._open(source)
            copy = self.filtered[page.number]
            if page.number not in self.isolated_pages:
                isolate_page(page, copy, rotation, images_only=True)
                self.isolated_pages.add(page.number)
            pixmap = copy.get_pixmap(**params)
        except (ValueError, RuntimeError):
            return None
        if pixmap.irect != pixels:
            return None
        result = pixmap.samples
        if result == scan or len(result) != len(scan):
            return None
        # 凡有另一个图层的墨迹、遮挡或位移，都保留原扫描供常规算法判断。
        if any(before != after and (after != 255 or base != 255 or before != composite)
               for before, after, base, composite in zip(scan, result, behind, full)):
            return None
        return result


_FORM_PAINT = re.compile(
    rb'q\s+/([a-zA-Z0-9_.-]+)\s+gs(?:\s+[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)){6}'
    rb'\s+cm\s+/([a-zA-Z0-9_.-]+)\s+Do\s+Q'
)


def _reference(document, xref, key):
    kind, value = document.xref_get_key(xref, key)
    return int(value.split()[0]) if kind == 'xref' else None


def _has_independent_cut_ink(xs, ys, span, rise, image_height):
    from shapely import MultiPoint, contains_xy

    # 独立细直线和窄长刀口不是可用来证明文字的笔画。
    size = max(span, rise)
    if size >= 0.073 * image_height and min(span, rise) <= 0.17 * size:
        return True
    if size < 0.04 * image_height or len(xs) >= 0.56 * span * rise:
        return False

    # 每行仅取两端就能得到同样的凸包，无需让几何库遍历整块实心墨迹。
    extents = {}
    for x, y in zip(xs, ys):
        left, right = extents.get(y, (x, x))
        extents[y] = min(left, x), max(right, x)
    hull = MultiPoint([(x, y) for y, limits in extents.items() for x in limits]).convex_hull
    if size >= 0.073 * image_height and hull.area < 0.15 * size ** 2:
        return True
    outline = hull.simplify(0.035 * size, preserve_topology=True)
    if outline.geom_type != 'Polygon' or len(outline.exterior.coords) > 6:
        return False
    core = outline.buffer(-max(2, min(span, rise) * 0.16))
    # 直边围住的大块留白可能是独立的闭合裁片。文字行内也不能略过这种图形。
    return not core.is_empty and sum(contains_xy(core, xs, ys)) < 0.10 * len(xs)


def _has_uniform_baseline(row):
    top = median(glyph[1] for glyph in row)
    bottom = median(glyph[3] for glyph in row)
    tolerance = 0.075 * (bottom - top)
    return sum(abs(glyph[1] - top) <= tolerance and abs(glyph[3] - bottom) <= tolerance
               for glyph in row) >= 0.86 * len(row)


def _matches_glyph(glyph, other):
    width = glyph[2] - glyph[0]
    height = glyph[3] - glyph[1]
    other_width = other[2] - other[0]
    other_height = other[3] - other[1]
    if not (0.8 <= width / other_width <= 1.25 and 0.8 <= height / other_height <= 1.25):
        return False
    bitmap, other_bitmap = glyph[-1], other[-1]
    # 宽度窄的字形只要偏一个像素，归一化后的墨点分布就会明显变化。
    slim = width / height < 0.25 and other_width / other_height < 0.25
    if len(bitmap & other_bitmap) < (0.70 if slim else 0.85) * len(bitmap | other_bitmap):
        return False
    # 字体大小变化会使边缘墨点偏一格。跨过字腔的额外笔画不属于这种边缘漂移。
    detail, other_detail = glyph[-2], other[-2]
    return _near_glyph_cells(detail, other_detail) and _near_glyph_cells(other_detail, detail)


def _near_glyph_cells(bitmap, other):
    return all(any((x + dx, y + dy) in other for dx in (-1, 0, 1) for dy in (-1, 0, 1))
               for x, y in bitmap - other)


def _watermark_settings_match(document, owner, opacity):
    settings = _reference(document, owner, 'PieceInfo/ADBE_CompoundType/DocSettings')
    if not settings:
        return False
    data = document.xref_stream(settings)
    if data is None or len(data) > 2_048:
        return False
    try:
        payload = data.decode('utf-8-sig')
        if '<!' in payload:
            return False
        root = ElementTree.fromstring(payload)
        return (root.tag == 'WatermarkSettings' and root.find('SourceFile').get('name') == 'CurrentImage'
                and float(root.find('Opacity').get('value')) == opacity)
    except (AttributeError, TypeError, ValueError, ElementTree.ParseError):
        return False


def _is_watermark_lettering(mask, *, file_settings):
    width, height = mask.width, mask.height
    alpha = mask.samples
    pending = {index for index, value in enumerate(alpha) if value >= 6}
    if not 0.02 * len(alpha) <= len(pending) <= 0.3 * len(alpha):
        return False

    glyphs = []
    small_marks = 0
    for component in _connected_pixels(pending, width):
        ys, xs = zip(*(divmod(index, width) for index in component))
        left, right, top, bottom = min(xs), max(xs) + 1, min(ys), max(ys) + 1
        span, rise = right - left, bottom - top
        # 水印可以由断开的字形笔画组成，但较长或稀疏的线段可能是裁线。
        density = len(component) / (span * rise)
        if max(span, rise) > 0.175 * height or density < 0.20:
            return False
        if _has_independent_cut_ink(xs, ys, span, rise, height):
            return False
        if len(component) >= 0.0015 * height ** 2:
            cells = Counter(((x - left) * 12 // span, (y - top) * 12 // rise) for x, y in zip(xs, ys))
            bitmap = frozenset(cell for cell, count in cells.items() if count >= max(1, span * rise / 360))
            detail = frozenset(((x - left) * 24 // span, (y - top) * 24 // rise) for x, y in zip(xs, ys))
            glyphs.append((left, top, right, bottom, density, detail, bitmap))
        elif len(component) >= 0.0003 * height ** 2:
            small_marks += 1
        if len(glyphs) > 100:
            return False
    if len(glyphs) < 16 or not _has_repeated_glyphs(glyphs):
        return False

    centers = sorted((glyph[1] + glyph[3]) / 2 for glyph in glyphs)
    lower, upper = max(zip(centers, centers[1:]), key=lambda pair: pair[1] - pair[0])
    if not 0.10 * height <= upper - lower <= 0.30 * height:
        return False
    split = (lower + upper) / 2
    rows = ([glyph for glyph in glyphs if glyph[1] + glyph[3] < 2 * split],
            [glyph for glyph in glyphs if glyph[1] + glyph[3] >= 2 * split])
    if not all(len(row) >= 8 and max(box[2] for box in row) - min(box[0] for box in row) >= 0.60 * width
               for row in rows):
        return False
    if all(_has_uniform_baseline(row) for row in rows):
        # 规则字行可以逐个对照另一行的字形；多出或被黏连改变的墨迹不能随文字移除。
        if small_marks or not all(any(_matches_glyph(glyph, other) for other in rows[1 - index])
                                  for index, row in enumerate(rows) for glyph in row):
            return False
    elif not file_settings or min(map(len, rows)) < 22:
        # 多部件字形无法逐个笔画配对，须另有文件自带的水印生成设置和完整的两行证据。
        return False
    top = min(glyph[1] for glyph in glyphs)
    bottom = max(glyph[3] for glyph in glyphs)
    # 两行之外有墨迹时保留原图处理，包括可能构成细轮廓的淡像素。
    margin = round(height * 0.035)
    return (bottom - top <= height * 0.46 and not any(alpha[:max(0, top - margin) * width])
            and not any(alpha[(bottom + margin) * width:]))


def _tagged_watermark_image(document, fitz, entry):
    image, mask, width, height, *_, owner = entry
    if not (0 < owner and mask and 0 < width * height <= 400_000 and 2.5 * height <= width <= 6 * height):
        return None
    if document.xref_get_key(owner, 'PieceInfo/ADBE_CompoundType/Private') != ('name', '/Watermark'):
        return None
    # 只处理明确标为水印、内容也确实只有一张透明图片的表单。
    content = document.xref_stream(owner)
    if content is None or len(content) > 512:
        return None
    paint = _FORM_PAINT.fullmatch(content.strip())
    if paint is None:
        return None
    state, name = (part.decode('ascii') for part in paint.groups())
    if _reference(document, owner, f'Resources/XObject/{name}') != image:
        return None
    gs = _reference(document, owner, f'Resources/ExtGState/{state}')
    if not gs or set(document.xref_get_keys(gs)) - {'Type', 'CA', 'ca'}:
        return None
    kind, opacity = document.xref_get_key(gs, 'ca')
    if kind not in {'int', 'float'} or not 0 < float(opacity) <= 0.5:
        return None
    if (_reference(document, image, 'SMask') != mask
            or document.xref_get_key(image, 'Mask')[0] != 'null'
            or document.xref_get_key(mask, 'Decode')[0] != 'null'):
        return None
    pixmap = fitz.Pixmap(document, mask)
    if pixmap.n != 1 or (pixmap.width, pixmap.height) != (width, height):
        return None
    settings_match = _watermark_settings_match(document, owner, float(opacity))
    return owner if _is_watermark_lettering(pixmap, file_settings=settings_match) else None


def tagged_watermark_pages(document, page_indexes, fitz):
    """Identify the same declared, image-only lettering watermark on selected pages."""
    page_indexes = tuple(page_indexes)
    if len(page_indexes) < 2:
        return {}
    groups = {}
    for index in page_indexes:
        page = document[index]
        images = page.get_images(full=True)
        if len(images) != 1:
            continue
        entry = images[0]
        owner = entry[-1]
        if not owner or not any(xref == owner and parent == 0 for xref, _, parent, _ in page.get_xobjects()):
            continue
        boxes = [bounds for kind, bounds, *_ in page.get_bboxlog() if kind == 'fill-image']
        if len(boxes) != 1 or not all(isfinite(value) for value in boxes[0]):
            continue
        groups.setdefault((*entry[:4], owner, boxes[0]), (entry, []))[1].append(index)
    found = {}
    for key, (entry, indexes) in groups.items():
        if len(indexes) < 2:
            continue
        owner = _tagged_watermark_image(document, fitz, entry)
        if owner is not None:
            found.update(dict.fromkeys(indexes, (owner, key[-1])))
    return found
