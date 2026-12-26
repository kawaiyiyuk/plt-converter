"""Visible geometry and conservative image tracing for the standalone PLT tool."""
import math
from collections import Counter, deque

from .pdf_clip_contours import _clip_contour
from .pdf_image_policy import (
    RepeatedImageDecorations,
    has_closed_scan_pattern_evidence,
    has_open_scan_evidence,
    has_vector_pattern_evidence,
    has_visible_isolation_residue,
    image_decoration_fingerprint,
    matches_translucent_image_composite,
    remove_isolation_text_residue,
)
from .pdf_native_image_grid import read_native_image_grid
from .pdf_to_plt import (
    MAX_RASTER_SEGMENTS,
    RASTER_DPI,
    OutputSegmentLimit,
    PdfNativeClipError,
    iter_native_drawing_scopes,
    open_pdf_document,
)


_MAX_TRACE_PIXELS = 8_000_000
_MAX_SCAN_WINDOWS = 8
_SCAN_WINDOW_GUARD = 2
_MIN_TRACE_SCALE = 0.9
_MAX_SCAN_DPI = 288
_MAX_SOLID_RUN = 8
_MAX_INK_PIXELS = 180_000
_MAX_INK_COMPONENTS = 6000
_MAX_OVERLAP_OFFSET = 1.5
_MAX_CENTER_ERROR = 0.72
_MIN_OVERLAP_LENGTH = 3
_DARK = 210
_PAPER = 240
_MIN_PAPER_LUMINANCE = 96
_FAINT_CONTRAST = 5
_NEAR_WHITE_CONTRAST = 2
_TRANSLATE_DARK = bytes(value <= _DARK for value in range(256))
_TRANSLATE_INK = bytes(value < _PAPER for value in range(256))
_TRANSLATE_VECTOR_CORE = bytes(value < 170 for value in range(256))
_TRANSLATE_WHITE = bytes(value >= _PAPER for value in range(256))
_TAGGED_WATERMARK = object()


def _visible_image_boxes(page, crop, fitz, rotation):
    # Keep inline images, and leave clipping/occlusion to the composite check.
    for kind, bounds, *_ in page.get_bboxlog():
        if kind != 'fill-image':
            continue
        box = fitz.Rect(bounds)
        box = (box * rotation if rotation is not None else box) & crop
        if not box.is_empty:
            yield box


def intersects_page_images(page, crop, fitz, rotation):
    return next(_visible_image_boxes(page, crop, fitz, rotation), None) is not None


def _native_image_scale(page, crop, fitz, rotation):
    scale = RASTER_DPI / 72
    for info in page.get_image_info():
        box = fitz.Rect(info['bbox'])
        if rotation is not None:
            box = box * rotation
        if not box.intersects(crop):
            continue
        a, b, c, d, _, _ = info['transform']
        x_span, y_span = math.hypot(a, b), math.hypot(c, d)
        if x_span > 0 and y_span > 0:
            scale = max(scale, min(info['width'] / x_span, info['height'] / y_span))
    return min(max(RASTER_DPI / 72, math.floor(scale * 4) / 4), _MAX_SCAN_DPI / 72)


def _connected_tiles(boxes, fitz):
    tiles = []
    for box in boxes:
        merged = fitz.Rect(box)
        i = 0
        while i < len(tiles):
            if (merged + (-2, -2, 2, 2)).intersects(tiles[i]):
                merged.include_rect(tiles.pop(i))
                i = 0
            else:
                i += 1
        tiles.append(merged)
    return tiles


class _UncertainScanOutline(ValueError):
    """A solid scan region is connected to a possible pattern outline."""


class _UncertainFaintScan(ValueError):
    """A substantial thin image trace cannot be verified as a whole outline."""


class _ScanComponentLimit(ValueError):
    """A tile still has possible strokes after reaching its work budget."""


class _ScanSkeletonLimit(ValueError):
    """A stroke is still changing at its bounded thinning work limit."""


class MixedPageImages:
    """Separate image ink and exact vectors, and verify them against the composite."""

    def __init__(self, source, fitz):
        self.source = source
        self.fitz = fitz
        self.without_images = None
        self.images_only = None
        self.cleaned_pages = {False: set(), True: set()}
        self.decorations = None

        self.raster_labels = None
        self.tagged_watermarks = {}
        self.without_tagged_watermarks = None

    def reset_decoration_checks(self, document=None, indexes=()):
        self.decorations = RepeatedImageDecorations()
        if self.raster_labels is not None:
            self.raster_labels.close()
            self.raster_labels = None
        self._close_watermark_copy()
        self.tagged_watermarks = {}
        if document is not None:
            from .pdf_repeated_art import RepeatedRasterLabels, tagged_watermark_pages
            try:
                self.tagged_watermarks = tagged_watermark_pages(document, indexes, self.fitz)
            except (ValueError, TypeError, RuntimeError, AttributeError):
                # 声明或蒙版读不到时继续按原图描线。
                pass
            try:
                self.raster_labels = RepeatedRasterLabels(document, indexes, self.fitz)
            except (ValueError, TypeError, RuntimeError, AttributeError):
                # 无法确认字带的页面保留原墨迹，仍由后续的可见性规则核验。
                self.raster_labels = None

    def require_confirmed_decorations(self):
        if self.decorations is None:
            return
        page_index = self.decorations.first_unconfirmed_page()
        if page_index is not None:
            self._cannot_confirm_cut_pattern(self.images_only[page_index])

    def _close_watermark_copy(self):
        if self.without_tagged_watermarks is not None:
            self.without_tagged_watermarks.close()
            self.without_tagged_watermarks = None

    def close(self):
        self._close_watermark_copy()
        if self.without_images is not None:
            self.without_images.close()
        if self.images_only is not None:
            self.images_only.close()
        if self.raster_labels is not None:
            self.raster_labels.close()

    def trace(self, page, crop, units_per_inch, remaining_segments, rotation, vectors):
        fitz = self.fitz
        boxes = list(_visible_image_boxes(page, crop, fitz, rotation))
        if not boxes:
            return None
        bounds = fitz.Rect()
        for box in boxes:
            bounds.include_rect(box)
        native = _native_image_scale(page, bounds, fitz, rotation)
        tiles = [bounds]
        if 1 < len(boxes) <= 64 and native ** 2 * bounds.get_area() > _MAX_TRACE_PIXELS:
            # Do not spend the sampling budget on white paper between distant
            # images. Keep touching tiles together so no outline is split.
            tiles = _connected_tiles(boxes, fitz)
        max_scale = math.sqrt(_MAX_TRACE_PIXELS / sum(tile.get_area() for tile in tiles))
        # 原采样尺寸无法落入单个窗口时，只分块渲染，不在分界处拆笔。
        windowed = max_scale < _MIN_TRACE_SCALE
        requests = [native if len(tiles) == 1 else _native_image_scale(page, tile, fitz, rotation)
                    for tile in tiles]
        if windowed and sum(s ** 2 * tile.get_area() for s, tile in zip(requests, tiles)) > (
            _MAX_TRACE_PIXELS * _MAX_SCAN_WINDOWS
        ):
            self._cannot_trace(page, '图片分块超出描线计算上限')
        shapes = []
        segments = 0
        omitted = []
        omitted_fingerprints = []
        has_scan_pattern = False
        for tile, requested in zip(tiles, requests):
            scale = requested if windowed else min(requested, max_scale)
            strokes, skipped, confirmed, fingerprint = self._trace_tile(
                page, crop, units_per_inch, rotation, vectors, tile, scale,
                windowed=windowed, multiple_images=len(boxes) > 1)
            if skipped:
                omitted.extend(box for box in boxes if tile.intersects(box))
                omitted_fingerprints.append(fingerprint)
            has_scan_pattern |= confirmed
            segments += sum(len(path) - 1 for path in strokes)
            if segments > MAX_RASTER_SEGMENTS:
                self._cannot_trace(page, '图片描线超过单页线段上限')
            if segments > remaining_segments:
                raise OutputSegmentLimit()
            shapes.extend(strokes)
        if omitted and not has_scan_pattern:
            confirmed = has_vector_pattern_evidence(
                page, crop, fitz, rotation, vectors, units_per_inch / 72, omitted, allow_open=not shapes,
            )
            # 只记录整组图片都未发现可追踪笔段且可以逐像素比较的页。
            if self.decorations is not None and not shapes and all(omitted_fingerprints):
                if len(omitted_fingerprints) == 1 and omitted_fingerprints[0][0] is _TAGGED_WATERMARK:
                    # 同一个水印表单在纸上的全幅位置已核对。边缘页使用的裁边
                    # 可以不同，仍需另一页的纸样笔迹为该完整水印作证。
                    key = omitted_fingerprints[0]
                else:
                    key = tuple(crop), tuple(sorted(omitted_fingerprints))
                if confirmed:
                    self.decorations.confirm(key, page.number)
                else:
                    self.decorations.watch(key, page.number)
            elif not confirmed:
                self._cannot_confirm_cut_pattern(page)
        return shapes, ['已略过照片、浅色水印或无法确认线条的图像区域'] if omitted else []

    def _image_page(self, page, rotation, *, images_only):
        attribute = 'images_only' if images_only else 'without_images'
        document = getattr(self, attribute)
        if document is None:
            document = open_pdf_document(self.source, self.fitz)
            setattr(self, attribute, document)
        other = document[page.number]
        if page.number not in self.cleaned_pages[images_only]:
            self._isolate_page(page, other, rotation, images_only=images_only)
            self.cleaned_pages[images_only].add(page.number)
        return other

    def _sample_windows(self, page, rotation, image_box, matrix, pixels, *, need_backdrop):
        fitz = self.fitz
        guard = _SCAN_WINDOW_GUARD
        rows = _MAX_TRACE_PIXELS // pixels.width - 2 * guard
        if rows < guard or math.ceil(pixels.height / rows) > _MAX_SCAN_WINDOWS:
            self._cannot_trace(page, '图片分块超出描线计算上限')
        displays = [layer.get_displaylist() for layer in (
            page, self._image_page(page, rotation, images_only=False),
            self._image_page(page, rotation, images_only=True),
        )]
        size = pixels.width * pixels.height
        scan = bytearray(size)
        full = None
        behind = bytearray(size) if need_backdrop else None
        effect = False
        inverse = ~matrix
        previous_guard = None
        differing_guards = []
        for top in range(pixels.y0, pixels.y1, rows):
            bottom = min(top + rows, pixels.y1)
            window = fitz.IRect(pixels.x0, max(pixels.y0, top - guard),
                                pixels.x1, min(bottom + guard, pixels.y1))
            clip = (fitz.Rect(window) * inverse) & image_box
            layers = [display.get_pixmap(matrix=matrix, clip=clip, colorspace=fitz.csGRAY, alpha=False)
                      for display in displays]
            if any(tuple(layer.irect) != tuple(window) for layer in layers):
                self._cannot_trace(page, '图片分块的显示坐标不一致')
            sampled = [layer.samples for layer in layers]
            width = pixels.width
            # 相邻渲染重复检查分界两侧的实际墨迹样本，避免把采样差
            # 当成线条的断口或连通。只拼颜色数组，不补画线段。
            if previous_guard is not None:
                head = (min(top + guard, pixels.y1) - window.y0) * width
                guard_samples = [samples[:head] for samples in sampled]
                if guard_samples != previous_guard:
                    differing_guards.append((previous_guard, guard_samples))
            tail = (bottom - guard - window.y0) * width
            previous_guard = [samples[tail:] for samples in sampled]
            begin, end = (top - window.y0) * width, (bottom - window.y0) * width
            composite, background, image = [samples[begin:end] for samples in sampled]
            self._check_scan_occlusion(page, composite, background)
            effect |= composite != background
            start = (top - pixels.y0) * width
            stop = start + len(image)
            if full is None and composite != image:
                full = scan.copy()
            if full is not None:
                full[start:stop] = composite
            if behind is not None:
                behind[start:stop] = background
            scan[start:stop] = image
        if effect:
            if differing_guards and not _consistent_scan_guards(scan, differing_guards):
                self._cannot_trace(page, '图片分块边缘的采样不一致，无法确认完整的裁片轮廓')
            return scan, scan if full is None else full, behind
        return None

    def _check_scan_occlusion(self, page, full, behind):
        if _common_pixels(behind.translate(_TRANSLATE_VECTOR_CORE), full.translate(_TRANSLATE_WHITE)).strip(b'\0'):
            self._cannot_trace(page, '图片遮挡了矢量线条，无法确认原线')

    def _trace_tile(self, page, crop, units_per_inch, rotation, vectors, image_box, scale, *,
                    windowed, multiple_images):
        fitz = self.fitz
        # 单个区域内的渲染窗口共享原点和比例，才能按像素还原连通性。
        matrix = fitz.Matrix(scale, 0, 0, scale, -image_box.x0 * scale, -image_box.y0 * scale)
        pixels = (image_box * matrix).irect
        if pixels.width <= 0 or pixels.height <= 0:
            return (), False, False, None
        native_grid = None
        if windowed and pixels.width * pixels.height > _MAX_TRACE_PIXELS:
            if multiple_images and not vectors and (rotation is None or tuple(rotation) == (1, 0, 0, 1, 0, 0)):
                native_grid = read_native_image_grid(
                    page, crop, fitz, max_tile_pixels=_MAX_TRACE_PIXELS,
                    max_page_pixels=_MAX_TRACE_PIXELS * _MAX_SCAN_WINDOWS,
                    max_pixels_per_point=_MAX_SCAN_DPI / 72,
                )
            if native_grid is not None:
                # 已证明整页只有无叠压的原生图片格，原样本就是合成页的可见墨迹。
                scan = full = native_grid.samples
                behind = None
                if scan.count(255) == len(scan):
                    return (), False, False, None
                left, top, right, bottom = native_grid.bounds
                pixels = fitz.IRect(0, 0, native_grid.width, native_grid.height)
                image_box = fitz.Rect(native_grid.bounds)
                scale_x = pixels.width / (right - left)
                scale_y = pixels.height / (bottom - top)
                scale = min(scale_x, scale_y)
                native_origin = (left + 0.5 / scale_x, top + 0.5 / scale_y)
            else:
                layers = self._sample_windows(page, rotation, image_box, matrix, pixels, need_backdrop=bool(vectors))
                if layers is None:
                    return (), False, False, None
                scan, full, behind = layers
        else:
            if pixels.width * pixels.height > _MAX_TRACE_PIXELS + pixels.width + pixels.height:
                self._cannot_trace(page, '图片区域过大，无法可靠描线')
            params = dict(matrix=matrix, clip=image_box, colorspace=fitz.csGRAY, alpha=False)
            original = page.get_pixmap(**params)
            backdrop = self._image_page(page, rotation, images_only=False).get_pixmap(**params)
            pixels = fitz.IRect(original.irect)
            if backdrop.irect != original.irect:
                self._cannot_trace(page, '图片与矢量的显示坐标不一致')
            full, behind = original.samples, backdrop.samples
            if full == behind:
                return (), False, False, None
            isolated = self._image_page(page, rotation, images_only=True).get_pixmap(**params)
            if isolated.irect != original.irect:
                self._cannot_trace(page, '图片与原页的显示坐标不一致')
            scan = isolated.samples
            self._check_scan_occlusion(page, full, behind)

        if (not windowed and not multiple_images and page.number in self.tagged_watermarks
                and self._confirms_watermark_layer(page, rotation, params, pixels, scan, full)):
            return (), True, False, (_TAGGED_WATERMARK, self.tagged_watermarks[page.number])

        # A crossing or tangent does not subtract pixels from the isolated
        # image. Check the actual composite for visible ink separately so a
        # cover drawn later cannot resurrect a hidden part of the scan.
        lettering_removed = False
        if (not windowed and self.raster_labels is not None and page.number in self.raster_labels.pages
                and has_vector_pattern_evidence(page, crop, fitz, rotation, vectors, units_per_inch / 72,
                                                [image_box], allow_open=True)):
            filtered = self.raster_labels.sample(
                page, rotation, self.source, self._isolate_page, params, pixels, scan, full, behind)
            if filtered is not None:
                lettering_removed = True
                scan = filtered
        fingerprint_scan = None if windowed or lettering_removed else scan
        paper, faint_contrast = _uniform_scan_paper(scan)
        if paper is not None and paper < 255:
            levels = bytes(min(255, value + 255 - paper) for value in range(256))
            same_layer = scan is full
            scan = scan.translate(levels)
            full = scan if same_layer else full.translate(levels)
        gray = _gray_backing(scan) if not windowed and paper is None else None
        if gray is None:
            ink = _scan_mask(scan, full, _TRANSLATE_INK)
            dark = _scan_mask(scan, full, _TRANSLATE_DARK)
        else:
            # 大面积均匀灰底会和深色轮廓合成实心面。只追踪原图和合成页都可见的深墨。
            try:
                dark, weak = _backed_scan_mask(scan, full, behind, gray, pixels.width, pixels.height, scale)
            except _UncertainScanOutline:
                self._cannot_trace(page, '灰底区域有遮挡，无法确认完整的裁片轮廓')
            ink = bytearray(dark)
        solid_run = max(2, round(_MAX_SOLID_RUN * scale / (RASTER_DPI / 72)))
        faint = []
        faint_omitted = gray is not None
        recovered_groups = []
        try:
            if paper is not None:
                threshold = bytes(value <= 255 - faint_contrast for value in range(256))
                weak = _scan_mask(scan, full, threshold)
                faint, faint_omitted = _trace_faint_outlines(
                    weak, ink, dark, pixels.width, pixels.height, solid_run)
            elif gray is not None:
                faint, _ = _trace_faint_outlines(
                    weak, ink, dark, pixels.width, pixels.height, solid_run)
            paths, omitted = _trace_components(
                ink, dark, pixels.width, pixels.height, solid_run, scan, recovered_groups, composite=full)
        except _UncertainScanOutline:
            # 多张图片本身无法证明图纸缩小。仅在无矢量笔画且描线已失败时提示核对实尺。
            if multiple_images and not vectors:
                self._cannot_confirm_cut_pattern(page)
            self._cannot_trace(page, '实心图形与线条相连，无法确认完整的裁片轮廓')
        except _UncertainFaintScan:
            self._cannot_trace(page, '图像中的浅色主线无法确认完整的裁片轮廓')
        except _ScanSkeletonLimit:
            self._cannot_trace(page, '图片描线未能稳定，无法确认完整的裁片轮廓')
        except _ScanComponentLimit:
            self._cannot_trace(page, '图像中的线条或连片噪点过多，无法确认完整的裁片轮廓')
        if gray is not None and _panel_has_gap(paths, scale):
            self._cannot_trace(page, '灰底裁线存在缺口，无法确认完整的裁片轮廓')
        confirmed = _has_closed_pixel_path(paths) or bool(faint)
        omitted |= lettering_removed or faint_omitted or (paper is not None and paper < _PAPER and not (paths or faint))
        if omitted:
            if native_grid is not None:
                origin = native_origin
                evidence_x, evidence_y = scale / scale_x, scale / scale_y
            else:
                origin = ((pixels.x0 + 0.5 - matrix.e) / scale, (pixels.y0 + 0.5 - matrix.f) / scale)
                evidence_x = evidence_y = 1

            def evidence_paths(group):
                if evidence_x == evidence_y == 1:
                    return group
                return [[(x * evidence_x, y * evidence_y) for x, y in path] for path in group]

            def has_closed_evidence(group):
                return has_closed_scan_pattern_evidence(
                    evidence_paths(group), image_box, crop, scale, fitz, sample_origin=origin,
                )

            confirmed = (confirmed and has_closed_evidence((*paths, *faint))) or has_open_scan_evidence(
                evidence_paths(paths), pixels.width * evidence_x, pixels.height * evidence_y, scale,
            )
            if not confirmed and (recovered_groups or gray is not None):
                # 轮廓与内线相接时，单笔会在交点断开。仅验证同一墨迹组的实测闭面。
                groups = [paths] if gray is not None else recovered_groups
                confirmed = any(_substantial_network(group, solid_run) and has_closed_evidence(group)
                                for group in groups)

        fingerprint = None
        if omitted and not paths and not faint and fingerprint_scan is not None:
            fingerprint = image_decoration_fingerprint(
                fingerprint_scan, image_box, scale, pixels.width, pixels.height,
            )
        unit_scale = units_per_inch / 72
        if (paths or faint) and vectors:
            vector_pixels = [[
                ((crop.x0 + point['x'] / unit_scale) * scale + matrix.e - pixels.x0 - 0.5,
                 (crop.y1 - point['y'] / unit_scale) * scale + matrix.f - pixels.y0 - 0.5)
                for point in path
            ] for path in vectors]
            paths = _remove_confirmed_overlaps(
                paths, vector_pixels, scan, behind, pixels.width, pixels.height)
            faint = _remove_confirmed_overlaps(
                faint, vector_pixels, scan, behind, pixels.width, pixels.height, minimum_ink=faint_contrast)
        shapes = []
        for path in (*paths, *faint):
            points = []
            for x, y in path:
                if native_grid is not None:
                    source_x = native_origin[0] + x / scale_x
                    source_y = native_origin[1] + y / scale_y
                else:
                    source_x = (pixels.x0 + x + 0.5 - matrix.e) / scale
                    source_y = (pixels.y0 + y + 0.5 - matrix.f) / scale
                px = min(crop.x1, max(crop.x0, source_x))
                py = min(crop.y1, max(crop.y0, source_y))
                point = {'x': (px - crop.x0) * unit_scale, 'y': (crop.y1 - py) * unit_scale}
                if not points or point != points[-1]:
                    points.append(point)
            if len(points) > 1:
                shapes.append(points)
        return shapes, omitted, confirmed, fingerprint

    def _confirms_watermark_layer(self, page, rotation, params, pixels, scan, full):
        try:
            if self.without_tagged_watermarks is None:
                document = open_pdf_document(self.source, self.fitz)
                self.without_tagged_watermarks = document
                for xref in {xref for xref, _ in self.tagged_watermarks.values()}:
                    document.update_stream(xref, b'q Q')
            copy = self.without_tagged_watermarks[page.number]
            if intersects_page_images(copy, params['clip'], self.fitz, rotation):
                return False
            filtered = copy.get_pixmap(**params)
        except (ValueError, RuntimeError):
            return False
        # 原页与仅清除该表单的副本逐像素比较。Redact 底图会修改笔画的
        # 抗锯齿像素，不能用其取代这个保留原有矢量绘制的副本。
        return (filtered.irect == pixels and min(scan) >= 127
                and matches_translucent_image_composite(scan, full, filtered.samples))

    def _isolate_page(self, original, other, rotation, *, images_only):
        fitz = self.fitz
        # Work on an isolated copy of the complete PDF to preserve OCG state,
        # inherited resources, and shared Form XObjects.
        annotations = list(other.annots())
        if any(annot.type[0] == fitz.PDF_ANNOT_REDACT for annot in annotations):
            self._cannot_trace(original, '页面包含尚未应用的 PDF 删除标记')
        if images_only:
            # The composite and background still include normal annotation
            # appearances. Remove them only from the scan-only copy.
            for annotation in annotations:
                other.delete_annot(annotation)
            for widget in list(other.widgets()):
                other.delete_widget(widget)
        rect = other.rect * ~rotation if rotation is not None else other.rect
        other.add_redact_annot(rect, fill=False, cross_out=False)
        other.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE if images_only else fitz.PDF_REDACT_IMAGE_REMOVE,
            graphics=(fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED if images_only
                      else fitz.PDF_REDACT_LINE_ART_NONE),
            text=fitz.PDF_REDACT_TEXT_REMOVE if images_only else fitz.PDF_REDACT_TEXT_NONE,
        )
        if has_visible_isolation_residue(other, fitz, rotation, images_only=images_only):
            if images_only:
                from .pdf_repeated_art import remove_straddling_image_isolation_paths
                remove_isolation_text_residue(other, fitz, rotation)
                remove_straddling_image_isolation_paths(other, fitz, rotation)
            if not images_only or has_visible_isolation_residue(other, fitz, rotation, images_only=True):
                self._cannot_trace(original, '无法单独核对图片图层')

    @staticmethod
    def _cannot_confirm_cut_pattern(page):
        raise ValueError(
            f'第 {page.number + 1} 页的图片中无法确认完整的裁片轮廓。'
            '请上传包含清晰裁线的纸样 PDF，或只选择能看清裁片轮廓的页面。'
        )

    @staticmethod
    def _cannot_trace(page, reason):
        raise ValueError(f'第 {page.number + 1} 页：{reason}。请使用原始矢量 PDF，或改用 PDF 纸张转换。')


def _common_pixels(a, b):
    """Intersect byte-per-pixel binary masks without scanning in Python."""
    return (int.from_bytes(a, 'little') & int.from_bytes(b, 'little')).to_bytes(len(a), 'little')


def _consistent_scan_guards(scan, guards):
    # 灰阶有微小差值时，交界两侧应仍提供相同的深线、浅线和遮挡证据。
    # 纸张底色与真正描线使用同一次整区估计。
    paper, contrast = _uniform_scan_paper(scan)
    shift = 0 if paper is None else 255 - paper
    image = bytes(
        (value + shift < _PAPER) | ((value + shift <= _DARK) << 1)
        | ((paper is not None and value + shift <= 255 - contrast) << 2)
        for value in range(256)
    )
    composite = bytes(level | (int(value >= _PAPER) << 3) for value, level in enumerate(image))
    tables = composite, _TRANSLATE_VECTOR_CORE, image
    return all(
        first.translate(table) == second.translate(table)
        for before, after in guards for first, second, table in zip(before, after, tables)
    )


def _scan_mask(scan, full, threshold):
    if scan is full:
        return scan.translate(threshold)
    mask = bytearray(len(scan))
    # 阈值和位掩码逐块计算，避免大图产生多份整页临时副本。
    for start in range(0, len(scan), _MAX_TRACE_PIXELS):
        stop = start + _MAX_TRACE_PIXELS
        mask[start:stop] = _common_pixels(scan[start:stop].translate(threshold), full[start:stop].translate(threshold))
    return mask


def _uniform_scan_paper(scan):
    # 只有一种底色占绝大多数时，才按这层底色重设亮度。照片、
    # 阴影和色彩丰富的扫描仍使用原阈值。
    step = max(1, len(scan) // 16_000)
    histogram = Counter(scan[::step])
    paper = max(histogram, key=histogram.get)
    near_paper = sum(histogram[value] for value in range(paper - 2, paper + 3))
    minimum_paper_samples = 0.88 * histogram.total()
    if paper < _MIN_PAPER_LUMINANCE or near_paper < minimum_paper_samples:
        return None, _FAINT_CONTRAST
    # 只有绝大多数背景像素的亮度完全一致，才允许近白扫描用
    # 2 个灰阶作证。背景有起伏时仍要求更明显的色差。
    contrast = _NEAR_WHITE_CONTRAST if histogram[paper] >= minimum_paper_samples else _FAINT_CONTRAST
    return paper, contrast


def _remove_confirmed_overlaps(paths, vector_paths, scan, behind, width, height, *, minimum_ink=15):
    if not paths:
        return paths
    from shapely import LineString, STRtree

    edges = [
        LineString((start, end))
        for path in vector_paths
        for start, end in zip(path, path[1:])
        if start != end and min(start[0], end[0]) <= width + _MAX_OVERLAP_OFFSET
        and max(start[0], end[0]) >= -_MAX_OVERLAP_OFFSET
        and min(start[1], end[1]) <= height + _MAX_OVERLAP_OFFSET
        and max(start[1], end[1]) >= -_MAX_OVERLAP_OFFSET
    ]
    if not edges:
        return paths
    index = STRtree(edges)
    result = []
    for path in paths:
        pieces = []
        junctions = {}
        overlaps = False
        for start, end in zip(path, path[1:]):
            raster = LineString((start, end))
            ox, oy = start
            length = raster.length
            dx, dy = (end[0] - ox) / length, (end[1] - oy) / length
            covered = []
            for i in index.query(raster, predicate='dwithin', distance=_MAX_OVERLAP_OFFSET):
                confirmed = _coincident_range(
                    start, (dx, dy), length, edges[i], scan, behind, width, height, minimum_ink)
                if confirmed:
                    covered.append(confirmed)
            if not covered:
                _append_visible_piece(pieces, start, end)
                continue
            overlaps = True
            last = 0.0
            previous = start
            for low, high, snap_start, snap_end in sorted(covered):
                if low == 0:
                    junctions.setdefault(start, snap_start)
                if high == length:
                    junctions.setdefault(end, snap_end)
                if low > last:
                    _append_visible_piece(pieces, previous, snap_start)
                if high > last:
                    last, previous = high, snap_end
            if last < length:
                _append_visible_piece(pieces, previous, end)
        if len(pieces) > 1 and path[0] == path[-1] and pieces[-1][-1] == pieces[0][0]:
            pieces[0] = pieces.pop()[:-1] + pieces[0]
        for piece in pieces:
            piece[0] = junctions.get(piece[0], piece[0])
            piece[-1] = junctions.get(piece[-1], piece[-1])
        if overlaps and path[0] == path[-1]:
            # A subpixel bevel left between two matched sides is already
            # represented by their exact vector corner.
            corner_length = 2 * _MIN_OVERLAP_LENGTH if minimum_ink <= _FAINT_CONTRAST else _MIN_OVERLAP_LENGTH
            pieces = [piece for piece in pieces if LineString(piece).length >= corner_length or
                      not _covered_corner(LineString(piece), index)]
        result.extend(pieces)
    return result


def _covered_corner(piece, index):
    corner_rounding = 1.0
    vector_indexes = index.query(piece, predicate='dwithin', distance=corner_rounding)
    if len(vector_indexes) < 2:
        return False
    from shapely import union_all
    nearby = union_all([index.geometries[i] for i in vector_indexes])
    return nearby.buffer(corner_rounding).covers(piece)


def _append_visible_piece(pieces, start, end):
    if start == end:
        return
    if pieces and pieces[-1][-1] == start:
        pieces[-1].append(end)
    else:
        pieces.append([start, end])


def _coincident_range(origin, direction, length, vector, scan, behind, width, height, minimum_ink):
    ox, oy = origin
    dx, dy = direction
    (ax, ay), (bx, by) = vector.coords
    a = ((ax - ox) * dx + (ay - oy) * dy, (ay - oy) * dx - (ax - ox) * dy)
    b = ((bx - ox) * dx + (by - oy) * dy, (by - oy) * dx - (bx - ox) * dy)
    (first, first_normal), (last, last_normal) = sorted((a, b))
    low, high = max(0, first), min(length, last)
    if high - low < _MIN_OVERLAP_LENGTH:
        return None
    slope = (last_normal - first_normal) / (last - first)
    if abs(slope) > 0.08:
        return None

    def normal_at(along):
        return first_normal + (along - first) * slope

    for factor in (0.1, 0.5, 0.9):
        along = low + (high - low) * factor
        x, y = ox + along * dx, oy + along * dy
        normal = normal_at(along)
        if abs(normal) > _MAX_OVERLAP_OFFSET:
            return None
        center = _stroke_center(scan, width, height, x, y, -dy, dx, minimum_ink)
        if center is None or abs(center - normal) > _MAX_CENTER_ERROR:
            return None
        if _pixel_at(behind, width, height, x - normal * dy, y + normal * dx) >= _PAPER:
            return None

    def snapped(along):
        # Match actual vector endpoints within the raster corner's sampling
        # uncertainty. Longer overhangs keep the join on the vector interior.
        nearest = first if abs(along - first) < abs(along - last) else last
        if abs(along - nearest) <= 2:
            along = nearest
        normal = normal_at(along)
        return ox + along * dx - normal * dy, oy + along * dy + normal * dx

    # Subpixel endpoint differences belong to the same sampled stroke.
    low = 0.0 if low <= 0.75 else low
    high = length if length - high <= 0.75 else high
    return low, high, snapped(low), snapped(high)


def _stroke_center(scan, width, height, x, y, nx, ny, minimum_ink):
    # Measure the isolated ink band across the raster path. Using the binary
    # skeleton's position alone would merge parallel lines set apart by less
    # than one pixel, or miss the center because thinning rounds to one side.
    weighted = total = 0.0
    for sign in (-1, 1):
        for step in range(0 if sign == 1 else 1, 13):
            offset = sign * step / 2
            ink = 255 - _pixel_at(scan, width, height, x + offset * nx, y + offset * ny)
            if ink < minimum_ink:
                break
            total += ink
            weighted += offset * ink
    return weighted / total if total else None


def _pixel_at(data, width, height, x, y):
    # Bilinear sampling in coordinates whose integer points are pixel centers.
    left, top = math.floor(x), math.floor(y)
    if left < 0 or top < 0 or left + 1 >= width or top + 1 >= height:
        return 255
    dx, dy = x - left, y - top
    offset = top * width + left
    above = (1 - dx) * data[offset] + dx * data[offset + 1]
    below = (1 - dx) * data[offset + width] + dx * data[offset + width + 1]
    return (1 - dy) * above + dy * below


def _adjacent(index, width, height):
    y, x = divmod(index, width)
    return tuple(
        (y + dy) * width + x + dx if 0 <= x + dx < width and 0 <= y + dy < height else -1
        for dx, dy in ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1))
    )


def _ink_component(ink, dark_mask, seed, width, height):
    # Visit contiguous row spans. A photograph can contain millions of
    # touching pixels, so keep the pending scanline spans and retained ink
    # bounded independently of the component's area.
    def take_run(index):
        row = index // width
        start = ink.rfind(0, row * width, index)
        start = row * width if start == -1 else start + 1
        end = ink.find(0, index + 1, (row + 1) * width)
        end = (row + 1) * width if end == -1 else end
        ink[start:end] = b'\0' * (end - start)
        return start, end

    queue = deque([take_run(seed)])
    points = []
    retained_dark = None
    while queue:
        start, end = queue.popleft()
        if points is not None:
            if len(points) + end - start <= _MAX_INK_PIXELS:
                points.extend(range(start, end))
            else:
                retained_dark = {index for index in points if dark_mask[index]}
                points = None
        if retained_dark is not None:
            # An oversized pale region can still contain a small, verifiable
            # set of dark line pixels. Retain those under the same pixel cap.
            hit = dark_mask.find(1, start, end)
            while hit != -1:
                retained_dark.add(hit)
                if len(retained_dark) > _MAX_INK_PIXELS:
                    retained_dark = None
                    break
                hit = dark_mask.find(1, hit + 1, end)
        row, col = divmod(start, width)
        low_col, high_col = max(0, col - 1), min(width, col + end - start + 1)
        for adjacent_row in (row - 1, row + 1):
            if not 0 <= adjacent_row < height:
                continue
            first = adjacent_row * width + low_col
            stop = adjacent_row * width + high_col
            hit = ink.find(1, first, stop)
            while hit != -1:
                span = take_run(hit)
                queue.append(span)
                hit = ink.find(1, span[1], stop)
    return points, retained_dark


def _separate_parallel_ink(dark, scan, width, solid_run):
    """Recognize a continuous light gutter between two long dark bands.

    Only remove rows or columns that are light along their entire length,
    bounded on both sides by full dark runs. A faint line on its own, a
    crossing or two touching strokes never supplies that evidence.
    """
    if len(dark) < 48:
        return
    top, bottom = min(dark) // width, max(dark) // width
    left = min(index % width for index in dark)
    right = max(index % width for index in dark)
    horizontal = right - left > bottom - top
    span, depth = sorted((right - left + 1, bottom - top + 1), reverse=True)
    if depth < 3 or depth > solid_run or span < max(16, 5 * depth):
        return
    first = top * width + left
    along, across = (1, width) if horizontal else (width, 1)
    profile = []
    for offset in range(depth):
        start = first + offset * across
        row = scan[start:start + span * along:along]
        profile.append((min(row), max(row)))
    for i in range(1, depth - 1):
        if profile[i][0] >= 180 and max(profile[i-1][1], profile[i+1][1]) <= 110:
            dark.difference_update(first + i * across + j * along for j in range(span))


def _trace_faint_outlines(evidence, ink, dark_mask, width, height, solid_run):
    # 较大的薄线必须能用可见像素核对轮廓。骨架在交点分段后
    # 仍可围成裁片，内线和外轮廓作为同一个连通组保留。
    from shapely import LineString, polygonize

    paths = []
    omitted = False
    candidates = 0
    weak = bytearray(evidence)
    seed = weak.find(1)
    while seed != -1:
        component, retained_dark = _ink_component(weak, dark_mask, seed, width, height)
        seed = weak.find(1, seed + 1)
        if component is None:
            omitted |= not retained_dark
            continue
        if len(component) < 3:
            continue
        dark_count = sum(dark_mask[index] for index in component)
        if dark_count * 4 >= len(component) * 3:
            continue
        left, top, right, bottom = _ink_bounds(component, width)
        span_x, span_y = right - left, bottom - top
        area = span_x * span_y
        small = area < width * height / 12
        if (small and min(span_x, span_y) < 4 * solid_run) or len(component) * 5 >= area:
            omitted |= not dark_count and max(span_x, span_y) >= 2 * solid_run
            continue
        if dark_count and _mostly_dark_with_antialias_fringe(component, dark_mask, width, height):
            continue
        candidates += 1
        if candidates > _MAX_INK_COMPONENTS:
            raise _ScanComponentLimit()
        points = set(component)
        if _solid_ink_box(points, width, height, solid_run + 1) is not None:
            omitted = True
            continue
        skeleton = _thin(points, width, height, solid_run)
        if skeleton is None:
            raise _ScanSkeletonLimit()
        paths_in_component = list(_skeleton_paths(skeleton, width, height, evidence, solid_run))
        edges = [LineString(path) for path in paths_in_component]
        faces = polygonize(edges).geoms
        stroke_length = sum(edge.length for edge in edges)
        broad_outline = not small and sum(face.area for face in faces) >= area / 4
        # 弱像素可能把小字、水印和轮廓粘成一个网。只有细且连续的
        # 笔画才能用局部闭合作证，旁边碰巧围起来的小面不能放行整网。
        narrow_outline = (len(component) * 2 <= stroke_length * solid_run
                          and len(edges) * solid_run <= stroke_length
                          and any(_is_substantial_faint_face(face, solid_run) for face in faces))
        if broad_outline or narrow_outline:
            paths.extend(paths_in_component)
            for index in component:
                ink[index] = 0
        elif not small and stroke_length >= span_x + span_y:
            # 大范围、可追踪的浅线已经出现，但像素不能证明完整闭合。
            # 同页的小框或页框不能替代这部分实际墨迹。
            raise _UncertainFaintScan()
        else:
            omitted = True
    return paths, omitted


def _is_substantial_faint_face(face, solid_run):
    # 小裁片看自身围住的面积和两向尺寸。用纸幅比例会漏掉独立小片，
    # 也会在小片接到一条长深线时把这条长线的范围误算作裁片面积。
    left, top, right, bottom = face.bounds
    width, height = right - left, bottom - top
    return (min(width, height) >= 4 * solid_run and face.area >= (6 * solid_run) ** 2
            and face.area >= width * height / 4)


def _mostly_dark_with_antialias_fringe(component, dark, width, height):
    # 深线周围一像素的灰边属于同一笔。局部接到浅轮廓的深色
    # 内线只解释附近灰像素，无法取代独立跨过纸面的浅线。
    near_dark = 0
    for index in component:
        if dark[index] or any(other >= 0 and dark[other] for other in _adjacent(index, width, height)):
            near_dark += 1
            if near_dark * 4 >= len(component) * 3:
                return True
    return False


def _gray_backing(scan):
    # 白纸和浅灰底需分别形成稳定峰值，同时存在独立深墨。
    step = max(1, len(scan) // 32000)
    hist = Counter(scan[::step])
    size = hist.total()
    level = max(range(165, _DARK + 1), key=hist.__getitem__)
    if (hist[level] >= size * .18 and sum(hist[k] for k in range(246, 256)) >= size * .25
            and sum(hist[k] for k in range(level - 3, level + 4)) + sum(hist[k] for k in range(246, 256)) >= .87 * size
            and .001 * size <= sum(hist[k] for k in range(level - 18)) <= .09 * size):
        return level
    return None


def _backed_scan_mask(scan, full, behind, gray, width, height, scale):
    """只在灰底连片处按局部对比取线，白底上与填充接近的独立笔画仍用正常阈值。"""
    import numpy as np

    # 先找有连续灰色内区的底块，再按其原始轮廓量笔迹。灰度相同的
    # 独立窄线和小裁片不属于底块，仍以白纸为参照，不能按整页阈值抹去。
    radius = max(4, round(2 * scale * 72 / 25.4))
    source = np.frombuffer(scan, dtype=np.uint8).reshape(height, width)
    merged = np.frombuffer(full, dtype=np.uint8).reshape(height, width)
    background = np.frombuffer(behind, dtype=np.uint8).reshape(height, width)
    near = np.frombuffer(bytes(abs(x - gray) <= 8 for x in range(256)), dtype=np.uint8)

    def count_near(block, r):
        side = 2 * r + 1
        buf = np.pad(block, r, mode='edge')
        total = np.pad(buf, ((1, 0), (1, 0))).cumsum(0, dtype=np.int32).cumsum(1, dtype=np.int32)
        return total[side:,side:] - total[:-side,side:] - total[side:,:-side] + total[:-side,:-side]

    dark = np.empty_like(source)
    weak = np.empty_like(source)
    for start in range(0, height, 256):
        end = min(start + 256, height)
        low, high = max(0, start - 3 * radius), min(height, end + 3 * radius)
        level_count = count_near(near[source[low:high]], radius)
        panel = count_near(level_count >= (2 * radius + 1) ** 2 * .82, radius + 1) > 0
        panel = panel[start - low:end - low]
        # 原图和合成页都要存在对应笔迹。阴影边沿不能使浅色内框断开。
        # 仅比较同一位置的原扫描、无图背景和最终合成。深色矢量
        # 穿过裁线时墨迹仍在；变浅且只剩背景色时不能把旧线描回。
        composite = merged[start:end].astype(np.int16)
        covered = ((composite - source[start:end] >= 5)
                   & (np.abs(composite - background[start:end]) <= 1))
        if np.any((source[start:end] <= gray - 5) & ((composite >= gray - 3) | covered) & panel):
            raise _UncertainScanOutline()
        pixels = np.maximum(source[start:end], merged[start:end])
        dark[start:end] = np.where(panel, pixels <= gray - 10, pixels <= _DARK)
        weak[start:end] = np.where(panel, pixels <= gray - 5, pixels < _PAPER)
    return bytearray(dark), bytearray(weak)


def _panel_has_gap(paths, scale):
    """同一灰底墨迹组存在隔空相向的断口时，不以旁侧闭环证明完整。"""
    from shapely import LineString, STRtree, points

    degree = Counter(p for line in paths for p in (line[0], line[-1]))
    unit = scale * 72 / 25.4
    # 仅连接已有的同点，避免把两块裁片之间的距离当成同一条断线。
    owners = {}
    parent = list(range(len(paths)))

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    ends = []
    for k, line in enumerate(paths):
        for a, b in ((line[0], line[1]), (line[-1], line[-2])):
            owner = owners.setdefault(a, k)
            parent[root(owner)] = root(k)
            # 仅比较有足够实测长度的直笔，避免把短虚线和文字笔端当作轮廓断口。
            if degree[a] == 1 and math.dist(a, b) >= 4 * unit:
                ends.append((k, a, b))
    if len(ends) < 2:
        return False
    lengths = Counter()
    for k, line in enumerate(paths):
        lengths[root(k)] += LineString(line).length
    pts = points([point for _, point, _ in ends])
    tree = STRtree(pts)

    def faces(a, b, c):
        return ((a[0]-b[0]) * (c[0]-a[0]) + (a[1]-b[1]) * (c[1]-a[1])
                >= .995 * math.dist(a, b) * math.dist(a, c))

    for i, (k, a, b) in enumerate(ends):
        length = lengths[root(k)]
        if length < 25 * unit:
            continue
        for other in tree.query(pts[i], predicate='dwithin', distance=min(length / 3, 40 * unit)):
            if other <= i:
                continue
            m, c, d = ends[other]
            if root(m) == root(k) and math.dist(a, c) > unit and faces(a, b, c) and faces(c, d, a):
                return True
    return False


def _substantial_network(paths, solid_run):
    from shapely import LineString, polygonize

    if len(paths) < 2:
        return False
    edges = [LineString(path) for path in paths if len(path) >= 2]
    return any(_is_substantial_faint_face(face, solid_run) for face in polygonize(edges).geoms)


def _is_scan_fringe(component, dark, width, height):
    """仅允许薄墨边缘的灰阶变化，不能沿着淡色遮挡补线。"""
    if component is None or not dark or len(component) > 2 * len(dark):
        return False
    component = set(component)
    pale = component.difference(dark)
    # 只在深墨的两像素边沿内吸收抗锯齿。远端孤点可以忽略，成片的淡墨保留拒绝。
    for _ in range(2):
        pale = {k for k in pale if not any(
            n in component and n not in pale for n in _adjacent(k, width, height))}
    return len(pale) <= max(4, len(dark) // 200) and _solid_ink_box(pale, width, height, 4) is None


def _trace_components(ink, dark_mask, width, height, solid_run, scan, recovered_groups=None, *, composite=None):
    paths = []
    omitted = False
    components = 0
    samples = (scan,) if composite is None or scan is composite else (scan, composite)
    seed = ink.find(1)
    while seed != -1:
        component, retained_dark = _ink_component(ink, dark_mask, seed, width, height)
        seed = ink.find(1, seed + 1)
        if component is not None and len(component) < 3:
            continue
        components += 1
        if components > _MAX_INK_COMPONENTS:
            raise _ScanComponentLimit()
        if component is None:
            if retained_dark and _solid_ink_box(retained_dark, width, height, solid_run + 1) is None:
                paths.extend(_trace_pale_connected_outline(
                    None, retained_dark, dark_mask, width, height, solid_run))
            omitted = True
            continue
        dark = {index for index in component if dark_mask[index]}
        if len(dark) < 3:
            omitted = True
            continue
        solid = _solid_ink_box(dark, width, height, solid_run + 1)
        if solid is None and _continuous_tone(component, dark, width, height):
            paths.extend(_trace_pale_connected_outline(
                component, dark, dark_mask, width, height, solid_run, recovered_groups))
            omitted = True
            continue
        if solid is not None:
            left, top, right, bottom = _ink_bounds(dark, width)
            x0, y0, x1, y1 = solid
            dark_extends_mark = max(x0 - left, y0 - top, right - x1, bottom - y1) >= solid_run
            sparse_outline = dark_extends_mark and len(dark) * 4 < (right - left) * (bottom - top)
            recovered, thin_exit, mark_omitted = _trace_past_solid_mark(
                dark, solid, width, height, solid_run, dark_mask, samples)
            if not recovered and (sparse_outline or thin_exit):
                from .pdf_scan_junctions import recover_junctions
                recovered = recover_junctions(dark, solid, width, height, solid_run, dark_mask, scan)
                if not recovered:
                    raise _UncertainScanOutline()
                if recovered_groups is not None:
                    recovered_groups.append(recovered)
            paths.extend(recovered)
            omitted |= mark_omitted
            continue
        _separate_parallel_ink(dark, scan, width, solid_run)
        skeleton = _thin(dark, width, height, solid_run)
        if skeleton is None:
            raise _ScanSkeletonLimit()
        paths.extend(_skeleton_paths(skeleton, width, height, dark_mask, solid_run))
    return paths, omitted


def _trace_pale_connected_outline(component, dark, dark_mask, width, height, solid_run, recovered_groups=None):
    # A photo or pale mark on its own can be skipped. A long, sparse dark
    # trace in the same connected component needs its own outline check.
    left, top, right, bottom = _ink_bounds(dark, width)
    span_x, span_y = right - left, bottom - top
    area = span_x * span_y
    sparse = max(span_x, span_y) >= 4 * solid_run and len(dark) * 4 < area
    if not sparse or (component is not None and len(component) * 4 >= area):
        # In a dense region require evidence outside a broad pale block
        # before interpreting the dark pixels as a possible outline.
        if component is None:
            return ()
        block = _solid_ink_box(set(component), width, height, solid_run + 1)
        if block is None:
            return ()
        x0, y0, x1, y1 = block
        extends_block = max(x0 - left, y0 - top, right - x1, bottom - y1) >= solid_run
        if not (sparse and extends_block) and not any(
            any(_solid_contact_bands(dark, block, width, height, solid_run, horizontal=horizontal))
            for horizontal in (False, True)
        ):
            return ()
    fringe = _is_scan_fringe(component, dark, width, height)
    skeleton = _thin(dark, width, height, solid_run)
    if skeleton is None:
        raise _ScanSkeletonLimit()
    paths = list(_skeleton_paths(skeleton, width, height, dark_mask, solid_run))
    # 只用测得的深色墨迹验证闭合，连带区域内的开口不自动补线。
    if paths and all(_is_closed_pixel_outline(path) for path in paths):
        return paths
    if fringe and paths:
        if recovered_groups is not None:
            recovered_groups.append(paths)
        return paths
    raise _UncertainScanOutline()


def _continuous_tone(component, dark, width, height):
    # Reject broad grey regions. Areas limited to the antialias fringe
    # of a thin stroke remain eligible.
    return len(dark) * 4 < len(component) or any(
        index not in dark and not any(
            neighbour in dark for neighbour in _adjacent(index, width, height)
        )
        for index in component
    )


def _ink_bounds(dark, width):
    return (
        min(index % width for index in dark), min(dark) // width,
        max(index % width for index in dark) + 1, max(dark) // width + 1,
    )


def _solid_ink_box(ink, width, height, side):
    """Find a solid square core and expand to its full rectangular bounds."""
    for index in ink:
        top, left = divmod(index, width)
        right, bottom = left + side, top + side
        if right <= width and bottom <= height and all(
            index + dy * width + dx in ink for dy in range(side) for dx in range(side)
        ):
            break
    else:
        return None

    while left > 0 and all(y * width + left - 1 in ink for y in range(top, bottom)):
        left -= 1
    while right < width and all(y * width + right in ink for y in range(top, bottom)):
        right += 1
    while top > 0 and all((top - 1) * width + x in ink for x in range(left, right)):
        top -= 1
    while bottom < height and all(bottom * width + x in ink for x in range(left, right)):
        bottom += 1
    return left, top, right, bottom


def _trace_past_solid_mark(dark, box, width, height, solid_run, dark_mask, samples):
    left, top, right, bottom = box
    horizontal = _solid_contact_bands(dark, box, width, height, solid_run, horizontal=True)
    vertical = _solid_contact_bands(dark, box, width, height, solid_run, horizontal=False)
    thin_exit = any(horizontal) or any(vertical)
    if max(right - left, bottom - top) > 2 * solid_run:
        return (), thin_exit, True
    # Match the same thin, straight band on both sides of a compact mark.
    # Protect a possible second stroke if it reaches any other side.
    x_band, y_band = horizontal[0], vertical[0]
    along_x = x_band and x_band == horizontal[1] and not any(vertical)
    along_y = y_band and y_band == vertical[1] and not any(horizontal)
    if not (along_x or along_y):
        return (), thin_exit, True
    spot = {y * width + x for y in range(top, bottom) for x in range(left, right)}
    if along_x:
        measured = {y * width + x for y in x_band for x in range(left, right)}
        band, block_edges = x_band, (top, bottom)
    else:
        measured = {y * width + x for x in y_band for y in range(top, bottom)}
        band, block_edges = y_band, (left, right)
    # The identified block and the retained band are already dark pixels.
    trace_ink = dark - (spot - measured)
    if _solid_ink_box(trace_ink, width, height, solid_run + 1) is not None:
        return (), thin_exit, True
    uniform_band = _is_uniform_open_band(trace_ink, width, band, block_edges, along_x)
    skeleton = _thin(trace_ink, width, height, solid_run)
    if skeleton is None:
        raise _ScanSkeletonLimit()
    paths = list(_skeleton_paths(skeleton, width, height, dark_mask, solid_run))
    if len(paths) != 1:
        return (), thin_exit, True
    if _has_closed_pixel_path(paths):
        return paths, thin_exit, True
    if uniform_band and _has_uniform_ink_contact(dark, width, height, samples):
        return paths, thin_exit, False
    return (), thin_exit, True


def _is_uniform_open_band(ink, width, band, block_edges, horizontal):
    """仅接受贯穿整个连通域的连续直笔，局部两侧最多各宽一像素。"""
    if band[0] - block_edges[0] > 1 or block_edges[1] - band[-1] > 2:
        return False
    left, top, right, bottom = _ink_bounds(ink, width)
    start, end, length = (top, bottom, right - left) if horizontal else (left, right, bottom - top)
    # 逐像素面积与外框一致，才证明两端和中间都只有同一条实测墨带。
    return start == band[0] and end == band[-1] + 1 and len(ink) == length * len(band)


def _has_uniform_ink_contact(dark, width, height, samples):
    """复核二值阈值以内的亮沟，以及阈值以外相接的浅线。"""
    reference = next(iter(dark))
    for layer in samples:
        level = layer[reference]
        if any(layer[index] != level for index in dark):
            return False
    boundary = {
        other for index in dark for other in _adjacent(index, width, height)
        if other not in dark
    }
    # 即使灰阶未进入淡墨遮罩，从任一墨像素连出去的第一格也须是底色。
    # 贴采样边缘无法证明该侧完整，沿用未确认的处理。
    return -1 not in boundary and all(layer[index] == 255 for layer in samples for index in boundary)


def _solid_contact_bands(dark, box, width, height, solid_run, *, horizontal):
    left, top, right, bottom = box
    if horizontal:
        first, last, low, high = left, right, top, bottom
        length, depth, along, across = width, height, 1, width
    else:
        first, last, low, high = top, bottom, left, right
        length, depth, along, across = height, width, width, 1
    flank = range(max(0, low - 1), min(depth, high + 1))

    def band(offset):
        return tuple(cross for cross in flank if offset * along + cross * across in dark)

    def stable(offset, direction):
        if not 0 <= offset + direction * (solid_run - 1) < length:
            return ()
        profile = band(offset)
        if not profile or profile[0] < low or profile[-1] >= high:
            return ()
        if profile[-1] - profile[0] + 1 != len(profile) or len(profile) > solid_run:
            return ()
        if all(band(offset + direction * i) == profile for i in range(1, solid_run)):
            return profile
        return ()

    return stable(first - 1, -1), stable(last, 1)


def _thin(ink, width, height, solid_run):
    source = ink.copy()
    skeleton = _thin_frontier(ink, width, height)
    if skeleton is None or not skeleton:
        return skeleton
    bounds = _ink_bounds(source, width)
    span_loss = max(abs(a - b) for a, b in zip(bounds, _ink_bounds(skeleton, width)))
    if span_loss <= 2 * solid_run:
        return skeleton
    # 双像素宽的斜线可能拓扑不变却缩成一个点。只有整段单一墨带
    # 仍连续可测时，把两端的源像素固定后重新细化。
    anchors = _single_band_ends(source, width, bounds, solid_run)
    return _thin_frontier(source, width, height, anchors) if anchors else None


def _single_band_ends(ink, width, bounds, solid_run):
    left, top, right, bottom = bounds
    horizontal = right - left >= bottom - top
    profiles = {}
    for index in ink:
        y, x = divmod(index, width)
        along, across = (x, y) if horizontal else (y, x)
        profiles.setdefault(along, []).append(across)
    ends = []
    previous = None
    for along in range(left, right) if horizontal else range(top, bottom):
        band = sorted(profiles.get(along, ()))
        if not band or len(band) > solid_run or band[-1] - band[0] + 1 != len(band):
            return ()
        center = band[0] + band[-1]
        if previous is not None and abs(center - previous) > 4:
            return ()
        previous = center
        across = band[(len(band) - 1) // 2]
        ends.append(across * width + along if horizontal else along * width + across)
    return {ends[0], ends[-1]}


def _make_thinning_tables():
    # 位 0 从正北开始，按顺时针排列，与 _adjacent 的八邻域顺序一致。
    directions = (((0, 2, 4), (2, 4, 6)), ((0, 2, 6), (0, 4, 6)))
    tables = []
    for first, second in directions:
        table = bytearray(256)
        for mask in range(256):
            neighbours = tuple(bool(mask & (1 << bit)) for bit in range(8))
            table[mask] = (
                2 <= sum(neighbours) <= 6
                and not all(neighbours[i] for i in first)
                and not all(neighbours[i] for i in second)
                and sum(not neighbours[i - 1] and neighbours[i] for i in range(8)) == 1
            )
        tables.append(bytes(table))
    return tuple(tables)


_THINNING_TABLES = _make_thinning_tables()


def _thin_frontier(ink, width, height, anchors=()):
    # 两个方向各保留一组候选。只有八邻域改变的像素需要重查，
    # 同一方向的一轮仍须先确定整批删除点，再统一删除。
    pending = [ink.copy(), ink.copy()]
    # 每个像素初始检查两次，每次删除至多唤醒 8 个邻点的两个方向。
    # 不限制轮数，长斜线可以继续收敛，且每个连通域的工作量有确定上界。
    work = 18 * len(ink)
    bottom = width * (height - 1)
    while any(pending):
        for direction, table in enumerate(_THINNING_TABLES):
            candidates, pending[direction] = pending[direction], set()
            work -= len(candidates)
            if work < 0:
                return None
            remove = []
            for index in candidates:
                if index in anchors:
                    continue
                column = index % width
                if 0 < column < width - 1 and width <= index < bottom:
                    north = index - width
                    south = index + width
                    mask = (
                        (north in ink)
                        | ((north + 1 in ink) << 1)
                        | ((index + 1 in ink) << 2)
                        | ((south + 1 in ink) << 3)
                        | ((south in ink) << 4)
                        | ((south - 1 in ink) << 5)
                        | ((index - 1 in ink) << 6)
                        | ((north - 1 in ink) << 7)
                    )
                else:
                    mask = sum(
                        (neighbour in ink) << bit
                        for bit, neighbour in enumerate(_adjacent(index, width, height))
                    )
                if table[mask]:
                    remove.append(index)
            ink.difference_update(remove)
            changed = {
                neighbour for index in remove for neighbour in _adjacent(index, width, height)
                if neighbour in ink
            }
            for frontier in pending:
                frontier.difference_update(remove)
                frontier.update(changed)
    return ink


def _skeleton_paths(ink, width, height, dark_mask, solid_run):
    from shapely import LineString

    graph = {}
    for index in ink:
        neighbours = _adjacent(index, width, height)
        graph[index] = [
            neighbour for position, neighbour in enumerate(neighbours)
            if neighbour in ink and (
                position % 2 == 0 or
                (neighbours[position - 1] not in ink and neighbours[(position + 1) % 8] not in ink)
            )
        ]
    seen = set()
    starts = sorted(graph, key=lambda index: (len(graph[index]) == 2, index))
    for start in starts:
        for end in graph[start]:
            edge = min(start, end), max(start, end)
            if edge in seen:
                continue
            path = [start]
            previous, current = start, end
            while True:
                seen.add((min(previous, current), max(previous, current)))
                path.append(current)
                if current == start or len(graph[current]) != 2:
                    break
                first, second = graph[current]
                previous, current = current, second if first == previous else first
            xy = list(LineString([(index % width, index // width) for index in path])
                      .simplify(0.6, preserve_topology=True).coords)
            # Thinning retracts flat caps on thick lines. Restore only open
            # endpoints and only while their original, visible ink continues.
            if len(graph[path[0]]) == 1:
                xy[0] = _visible_endpoint(xy[0], xy[1], dark_mask, width, height, solid_run)
            if len(graph[path[-1]]) == 1:
                xy[-1] = _visible_endpoint(xy[-1], xy[-2], dark_mask, width, height, solid_run)
            yield xy


def _visible_endpoint(end, previous, dark, width, height, solid_run):
    x, y = end
    dx, dy = x - previous[0], y - previous[1]
    length = math.hypot(dx, dy)
    px, py = x, y
    for step in range(1, solid_run + 1):
        qx, qy = x + dx / length * step / 2, y + dy / length * step / 2
        if not (0 <= qx < width - 1 and 0 <= qy < height - 1):
            break
        if _pixel_at(dark, width, height, qx, qy) < 0.5:
            break
        px, py = qx, qy
    return px, py


def _is_closed_pixel_outline(path):
    from shapely import Polygon

    return len(path) >= 4 and path[0] == path[-1] and Polygon(path).area >= 64


def _has_closed_pixel_path(paths):
    return any(_is_closed_pixel_outline(path) for path in paths)


def exact_native_regions(page, drawings, fitz, crop, rotation, *, advisory=False, frame_candidates=None):
    """Intersect native clip paths before emitting visible cutting lines."""
    from .pdf_paint_visibility import visible_paint
    from .pdf_path_boundaries import recover_path_boundaries
    drawings = recover_path_boundaries(page, drawings, fitz, advisory=advisory, masks_only=advisory)
    if frame_candidates is not None:
        drawings = frame_candidates(drawings)
    regions = _native_regions(page, drawings, fitz, crop, rotation, advisory)
    yield from visible_paint(regions, fitz, rotation, advisory=advisory)


def _native_regions(page, drawings, fitz, crop, rotation, advisory):
    from .pdf_native_ink import paint_context
    from .pdf_clip_contours import rotated_area
    regions = {}
    for drawing, scopes in iter_native_drawing_scopes(drawings):
        if drawing.get('_soft_mask_source'):
            # 蒙版绘制本身没有页面墨迹，保留序号供紧邻填充并面。
            yield {**drawing, 'fill_opacity': 0, 'stroke_opacity': 0}, crop, None
            continue
        # Invisible transparency groups do not contribute to the preview.
        if any(scope.get('opacity', 1) == 0 for scope in scopes):
            continue
        if any(scope['type'] == 'group' and
               (scope.get('opacity') != 1 or scope.get('blendmode') != 'Normal')
               for scope in scopes):
            drawing = {**drawing, '_uncertain_opacity': True}
        drawing = paint_context(drawing, scopes, rotation, fitz)
        box = crop
        clips = [scope for scope in scopes if scope['type'] == 'clip']
        for scope in clips:
            native_box = fitz.Rect(scope['scissor'])
            box = box & (native_box * rotation if rotation is not None else native_box)
        if box.is_empty:
            continue
        contour = None
        for scope in clips:
            key = id(scope)
            if key not in regions:
                try:
                    regions[key] = _clip_contour(scope, rotation, fitz)
                except (ValueError, TypeError):
                    if not advisory:
                        raise PdfNativeClipError(
                            f'第 {page.number + 1} 页含无法可靠解释的 PDF 裁切区域。请改用 PDF 纸张转换。'
                        ) from None
                    regions[key] = False
            region = regions[key]
            if region is False:
                break
            if region is not None:
                contour = region if contour is None else contour.intersection(region)
        else:
            if contour is not None and '_ink_window' in drawing:
                drawing = {**drawing, '_ink_polygon': contour}
            if drawing.get('_glyph_window') is not None:
                window = rotated_area(drawing['_glyph_window'], rotation)
                contour = window if contour is None else window.intersection(contour)
            if drawing.get('_soft_mask_window') is not None:
                window = rotated_area(drawing['_soft_mask_window'], rotation)
                contour = window if contour is None else window.intersection(contour)
                opaque = rotated_area(drawing['_soft_mask_opaque'], rotation)
                drawing = {**drawing, '_soft_mask_opaque': opaque}
                if drawing.get('fill') is not None and not opaque.covers(contour):
                    from shapely import box as polygon_box

                    bounds = fitz.Rect(drawing['rect'])
                    if rotation is not None:
                        bounds = bounds * rotation
                    if not opaque.covers(contour.intersection(polygon_box(*bounds))):
                        drawing['_soft_mask_partial'] = True
                if (not window.is_empty and drawing.get('width', 0) > 0
                        and drawing.get('stroke_opacity') and min(drawing.get('color') or (1,)) < 1):
                    native_window = fitz.Rect(window.bounds)
                    if '_ink_window' in drawing:
                        native_window &= drawing['_ink_window']
                    drawing.update(_ink_window=native_window, _ink_polygon=contour)
            if contour is None or not contour.is_empty:
                yield drawing, box, contour


def clip_to_contour(paths, contour, fitz, *, exclude=False):
    from shapely import LineString, get_parts, prepare

    prepare(contour)
    for path in paths:
        line = LineString([tuple(point) for point in path])
        untouched = contour.disjoint(line) if exclude else contour.covers(line)
        if untouched:
            yield path
            continue
        visible = line.difference(contour) if exclude else line.intersection(contour)
        for clipped in get_parts(visible):
            if clipped.geom_type == 'LineString' and clipped.length:
                yield [fitz.Point(*point) for point in clipped.coords]
