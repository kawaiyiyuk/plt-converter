import json
import math
import os
from pathlib import Path
from struct import Struct

from .pdf_metadata import decode_pdf_layout_metadata


MAX_PDF_PAGES = 200
PREVIEW_WIDTH_PX = 360
EDITOR_PREVIEW_WIDTH_PX = 1080
RASTER_DPI = 96
BEZIER_STEPS = 12
MAX_RASTER_SEGMENTS = 60000
MM_TO_PT = 72 / 25.4
# PDF coordinates are written to .001 pt, then transformed through float32
# page and clip rectangles. Keep this far below one HPGL plotter unit.
CROP_ROUNDING_PT = 0.004
DEFAULT_PDF_TO_PLT_LINE_WIDTH_MM = 1.0


def inspect_pdf(source, preview_folder, preview_id, *, shared_layout=False, independent_tool=False):
    """Read PDF pages and create small preview images for the mobile client."""
    fitz = load_fitz()
    if not source:
        raise ValueError('PDF 文件为空')

    document = open_pdf_document(source, fitz)
    try:
        if document.page_count > MAX_PDF_PAGES:
            raise ValueError(f'PDF 页数过多，最多支持 {MAX_PDF_PAGES} 页')
        if document.page_count == 0:
            raise ValueError('PDF 没有可用页面')
        preflight = []
        validate_pdf_complexity(document, preflight=preflight, fitz=fitz, independent_tool=independent_tool)
        # Imported here: the projection image packages this module without
        # pdf_cover_filter (see Dockerfile.projection) and never builds previews.
        from .pdf_cover_filter import detect_leading_cover_pages
        try:
            cover_pages = set(detect_leading_cover_pages(document, fitz))
        except Exception:
            # Cover hints are advisory; a detection failure must not block the preview.
            cover_pages = set()
        review_pages = set()
        if independent_tool and not cover_pages:
            # 线索不足以自动移除时，只给用户原页码，不改变参与页和旧版行为。
            from .pdf_cover_filter import detect_cover_review_pages
            try:
                review_pages = set(detect_cover_review_pages(document, fitz))
            except Exception:
                review_pages = set()
        # The crop editor opens on the first participating page, so it also
        # needs the high-resolution preview when leading covers are excluded.
        editor_indexes = {0, min(set(range(document.page_count)) - cover_pages, default=0)}
        pages = []
        for index in range(document.page_count):
            page = document.load_page(index)
            rect = page.rect
            scale = min(1, PREVIEW_WIDTH_PX / max(rect.width, 1))
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            preview_path = Path(preview_folder) / f'{preview_id}-{index}.png'
            transparent_preview(pixmap, fitz).save(str(preview_path))
            page_result = {
                'index': index,
                'label': f'{index + 1}',
                'width_mm': rect.width * 25.4 / 72,
                'height_mm': rect.height * 25.4 / 72,
                'preview_name': preview_path.name,
                'preflight': preflight[index],
            }
            if index in cover_pages:
                page_result['suggested_exclusion'] = 'cover'
            elif index in review_pages:
                page_result['review_exclusion'] = 'instructions'
            if index in editor_indexes:
                editor_scale = min(2, EDITOR_PREVIEW_WIDTH_PX / max(rect.width, 1))
                editor_pixmap = page.get_pixmap(
                    matrix=fitz.Matrix(editor_scale, editor_scale),
                    alpha=False,
                )
                editor_preview_path = Path(preview_folder) / f'{preview_id}-{index}-editor.png'
                editor_pixmap.save(str(editor_preview_path))
                page_result['editor_preview_name'] = editor_preview_path.name
            pages.append(page_result)
        return pages
    finally:
        document.close()


def transparent_preview(pixmap, fitz):
    """Remove white paper while preserving the RGB appearance on white.

    Start from the flattened RGB render, so explicit PDF white fills are also
    removed. MuPDF stores premultiplied RGBA: subtract each pixel's white
    component directly and pass the already premultiplied samples to Pixmap.
    Calling set_alpha() with its default would multiply the colors twice.
    """
    rgb = pixmap.samples
    pixel_count = pixmap.width * pixmap.height
    try:
        import numpy as np
    except ImportError:
        # NumPy is optional in local and older deployments.
        rgba = bytearray(pixel_count * 4)
        target = 0
        for red, green, blue in zip(rgb[0::3], rgb[1::3], rgb[2::3]):
            white = min(red, green, blue)
            rgba[target] = red - white
            rgba[target + 1] = green - white
            rgba[target + 2] = blue - white
            rgba[target + 3] = 255 - white
            target += 4
    else:
        pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(pixel_count, 3)
        # 按通道取共同白色分量，直接写入预乘 RGBA，避免整张 RGB 的广播临时副本。
        red, green, blue = pixels.T
        white = np.minimum(red, green)
        np.minimum(white, blue, out=white)
        rgba = np.empty((pixel_count, 4), dtype=np.uint8)
        for index, channel in enumerate((red, green, blue)):
            np.subtract(channel, white, out=rgba[:, index])
        np.subtract(255, white, out=rgba[:, 3])
        rgba = rgba.tobytes()

    return fitz.Pixmap(fitz.csRGB, pixmap.width, pixmap.height, rgba, True)


def read_pdf_layout_metadata(source):
    """Return validated round-trip layout metadata from PDFs created by this service."""
    fitz = load_fitz()
    document = open_pdf_document(source, fitz)
    try:
        return read_pdf_layout_metadata_from_document(document)
    finally:
        document.close()


def read_pdf_layout_metadata_from_document(document):
    subject = (getattr(document, 'metadata', None) or {}).get('subject', '')
    metadata = decode_pdf_layout_metadata(subject)
    if not metadata:
        return None
    page_indexes = sorted(
        index for index in metadata['page_slots'] if index is not None
    )
    if page_indexes != list(range(document.page_count)):
        return None
    return metadata


def validate_metadata_mode(mode, embedded_layout):
    if mode not in (None, '', 'original', 'current'):
        raise ValueError('元数据处理方式只支持 original 或 current')
    if embedded_layout and not mode:
        raise ValueError('检测到排版信息，无法确认 PDF 是否被修改；请先选择“使用原排版”或“按当前 PDF 内容”')
    return mode or None


def parse_preserve_outer_edges(value=False):
    return parse_pdf_boolean('preserve_outer_edges', value)


def parse_pdf_boolean(name, value):
    """Accept only booleans or their HTTP true/false spellings."""
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.lower() in {'true', 'false'}:
        return value.lower() == 'true'
    raise ValueError(f'{name} 只支持 true 或 false')


class OutputSegmentLimit(ValueError):
    def __init__(self):
        super().__init__('PDF 线条数量超过服务器限制')


class PdfNativeClipError(ValueError):
    """A PDF clipping region could not be converted to reliable PLT geometry."""


class GeneratedPltCapacityLimit(ValueError):
    """The generated PLT exceeds the path, point or command budget."""


def convert_pdf_to_plt(source, options=None, path_postprocessor=None, *,
                       merge_over_limit=False, independent_tool=False, respect_pdf_clips=False,
                       physical_vector_paths=False):
    """Convert vector PDF paths, or raster page lines as a best-effort fallback, to HPGL."""
    options = options or {}
    fitz = load_fitz()
    units_per_inch = positive_int(options.get('units_per_inch', 1016), 'units_per_inch', 100000)
    line_width_mm = max(
        0.03,
        float(options.get('line_width_mm', DEFAULT_PDF_TO_PLT_LINE_WIDTH_MM)),
    )
    margin_mm = clamp(float(options.get('margin_mm', 0)), 0, 100)
    crop_margins = parse_crop_margins(options)
    page_crop_margins = parse_page_crop_margins(options.get('page_crop_margins_mm'))
    preserve_outer_edges = parse_preserve_outer_edges(options.get('preserve_outer_edges', False))
    fit_cropped_cells = parse_pdf_boolean('fit_cropped_cells', options.get('fit_cropped_cells', False))
    if fit_cropped_cells and preserve_outer_edges:
        raise ValueError('自适应拼页不能同时保留外围裁边')
    simple_mode = parse_pdf_boolean('simple_mode', options.get('simple_mode', False))
    rows = positive_int(options.get('rows', 1), 'rows')
    columns = positive_int(options.get('columns', 1), 'columns')
    order = options.get('order', 'row') if options.get('order', 'row') in {'row', 'column'} else 'row'
    output_rotation = normalize_output_rotation(options.get('output_rotation', 0))

    document = open_pdf_document(source, fitz)
    mixed_pages = None
    try:
        if independent_tool:
            from .pdf_mixed_visibility import MixedPageImages
            mixed_pages = MixedPageImages(source, fitz)
        if document.page_count > MAX_PDF_PAGES:
            raise ValueError(f'PDF 页数过多，最多支持 {MAX_PDF_PAGES} 页')
        page_count = document.page_count
        embedded_layout = read_pdf_layout_metadata_from_document(document)
        metadata_mode = validate_metadata_mode(options.get('metadata_mode'), embedded_layout)
        if metadata_mode == 'current':
            embedded_layout = None
        validate_pdf_complexity(document, fitz=fitz, independent_tool=independent_tool)
        placements, enabled_pages = resolve_page_placements(
            page_count,
            rows,
            columns,
            order,
            options.get('page_slots'),
            options.get('enabled_pages'),
        )
        cells = {
            page_index_to_cell(slot, rows, columns, order): page_index
            for slot, page_index in placements
        }
        page_cells = {page_index: cell for cell, page_index in cells.items()}
        if page_crop_margins is not None and set(page_crop_margins) != {str(i) for i in enabled_pages}:
            raise ValueError('逐页裁边必须且只能包含全部参与页')
        embedded_layout_applied = embedded_layout_matches_options(
            embedded_layout,
            rows,
            columns,
            order,
            options.get('page_slots'),
            crop_margins,
        )
        embedded_layout_applied = (embedded_layout_applied and not preserve_outer_edges
                                   and page_crop_margins is None and not fit_cropped_cells)

        page_crops = {}
        base_sizes = {}
        extensions = {}
        maximum_segments = output_segment_limit()
        for index in enabled_pages:
            page = document.load_page(index)
            page_margins = page_crop_margins[str(index)] if page_crop_margins is not None else crop_margins
            # Our own whole-sheet PDF may be as narrow as one pen width.
            # A manually changed crop must still pass the usual 1 mm check.
            original_sheet = embedded_layout if embedded_layout_applied and page_count == 1 else None
            base_crop_rect = build_crop_rect(page, page_margins, fitz, index + 1,
                                             original_sheet=original_sheet)
            crop_rect = base_crop_rect
            if preserve_outer_edges:
                row, column = page_cells[index]
                from .pdf_tile_geometry import crop_at_shared_edges
                effective_crop = crop_at_shared_edges(page_margins, row, column, cells)
                crop_rect = build_crop_rect(page, effective_crop, fitz, index + 1)
                base_sizes[index] = (
                    base_crop_rect.width * units_per_inch / 72,
                    base_crop_rect.height * units_per_inch / 72,
                )
                extensions[index] = (
                    (base_crop_rect.x0 - crop_rect.x0) * units_per_inch / 72,
                    (crop_rect.y1 - base_crop_rect.y1) * units_per_inch / 72,
                )
            page_crops[index] = (crop_rect, base_crop_rect)
        curve_budget = None
        if independent_tool or physical_vector_paths:
            from .pdf_plot_paths import CurveBudget
            curve_budget = CurveBudget(units_per_inch)
        extraction = dict(ignore_internal_guides=bool(embedded_layout),
                          ignore_crop_guides=metadata_mode != 'current',
                          preserve_outer_edges=preserve_outer_edges, mixed_pages=mixed_pages,
                          respect_pdf_clips=respect_pdf_clips or independent_tool or physical_vector_paths,
                          curve_budget=curve_budget)
        allow_plain_fallback = simple_mode and merge_over_limit and parse_pdf_boolean(
            'allow_plain_fallback', options.get('allow_plain_fallback', False))
        if independent_tool and merge_over_limit and len(page_crops) > 1:
            from .pdf_vector_replay import VectorReplay
            extraction['replay'] = VectorReplay()
        outlined_pages = set()
        if simple_mode:
            # Page slots, neighbours, selected crops and sheet orientation are
            # already fixed. Keep print marks available to the layout analysis.
            # Do not spend the final output's segment budget expanding discarded
            # strokes while materializing that layout.
            from .pdf_print_marks import confirmed_marks_for_layout
            from .pdf_print_text import detect_print_text
            print_marks = confirmed_marks_for_layout(
                document, page_cells, include_note_backgrounds=independent_tool,
            )
            extraction['outlined_pages'] = outlined_pages
            extraction['print_marks'] = print_marks
            extraction['print_text'] = detect_print_text(document, page_cells, fitz)
        gap_units = round(margin_mm * units_per_inch / 25.4)
        fit_geometry = None
        if fit_cropped_cells:
            from .pdf_tile_geometry import build_fit_cropped_geometry
            fit_geometry = build_fit_cropped_geometry(
                page_cells, {index: (base.width * units_per_inch / 72, base.height * units_per_inch / 72)
                             for index, (_, base) in page_crops.items()}, rows, columns, gap_units)
        def build_validated_output(merge_offsets=None):
            pages = extract_layout_pages(document, page_crops, units_per_inch, fitz, maximum_segments,
                                         merge_offsets=merge_offsets, **extraction)
            if not pages:
                raise ValueError('PDF 没有可转换的页面')

            tile_width = (max(size[0] for size in base_sizes.values()) if preserve_outer_edges
                          else max(page['width_units'] for page in pages.values()))
            tile_height = (max(size[1] for size in base_sizes.values()) if preserve_outer_edges
                           else max(page['height_units'] for page in pages.values()))
            output_paths = []
            output_width = columns * tile_width + max(columns - 1, 0) * gap_units
            output_height = rows * tile_height + max(rows - 1, 0) * gap_units
            window_offsets = layout_page_offsets(page_cells, rows, tile_width, tile_height, gap_units, extensions)
            if fit_geometry:
                output_width, output_height = fit_geometry['width'], fit_geometry['height']
                window_offsets = fit_geometry['offsets']
            min_x, min_y = 0, 0
            if preserve_outer_edges:
                max_x, max_y = output_width, output_height
                for page_index, (x, y) in window_offsets.items():
                    min_x, min_y = min(min_x, x), min(min_y, y)
                    max_x = max(max_x, x + pages[page_index]['width_units'])
                    max_y = max(max_y, y + pages[page_index]['height_units'])
                output_width, output_height = max_x - min_x, max_y - min_y
                window_offsets = {index: (x - min_x, y - min_y)
                                  for index, (x, y) in window_offsets.items()}
            for _, page_index in placements:
                offset_x, offset_y = window_offsets[page_index]
                # 每页只可排入一个格子。平移后释放浮点副本，后续仅需页元数据。
                for shape in pages[page_index].pop('shapes'):
                    output_paths.append(offset_shape(shape, offset_x, offset_y))

            if not output_paths:
                raise ValueError('PDF 页面没有可转换的线条内容')
            if path_postprocessor is not None:
                seam_x = (fit_geometry['seam_x'] if fit_geometry else
                          [index * (tile_width + gap_units) - min_x for index in range(1, columns)])
                seam_y = (fit_geometry['seam_y'] if fit_geometry else
                          [index * (tile_height + gap_units) - min_y for index in range(1, rows)])
                grid = {
                    'x': seam_x + [
                        -min_x,
                        output_width if fit_geometry else columns * tile_width + (columns - 1) * gap_units - min_x,
                    ],
                    'y': seam_y + [
                        -min_y,
                        output_height if fit_geometry else rows * tile_height + (rows - 1) * gap_units - min_y,
                    ],
                    'seam_x': seam_x,
                    'seam_y': seam_y,
                }
                output_paths = path_postprocessor(output_paths, grid)
                if not output_paths:
                    raise ValueError('PDF 页面没有可转换的线条内容')
            if embedded_layout_applied:
                output_paths, output_width, output_height = normalize_generated_pdf_paths(
                    output_paths,
                    embedded_layout,
                    units_per_inch,
                )
            output_paths, output_width, output_height = rotate_output_paths(
                output_paths,
                output_width,
                output_height,
                output_rotation,
            )
            validate_generated_plt(output_paths, units_per_inch)
            return pages, output_paths, output_width, output_height

        def convert_with_overlap_recovery():
            try:
                return build_validated_output(), False
            except (OutputSegmentLimit, GeneratedPltCapacityLimit):
                if not merge_over_limit:
                    raise
            # Release the failed pass and its traceback before rereading any page.
            tile_width = max(base.width for _, base in page_crops.values()) * units_per_inch / 72
            tile_height = max(base.height for _, base in page_crops.values()) * units_per_inch / 72
            offsets = (fit_geometry['offsets'] if fit_geometry else
                       layout_page_offsets(page_cells, rows, tile_width, tile_height, gap_units, extensions))
            if not (fit_geometry or gap_units):
                # 只对标准无缝网格复用公共边坐标。不同页宽、手动拼缝和普通近邻线不吸附。
                extraction['shared_edges'] = {
                    index: (tile_width, tile_height, (col + 1) * tile_width, (rows - row) * tile_height)
                    for index, (row, col) in page_cells.items()
                }
            outlined_pages.clear()
            if curve_budget is not None:
                curve_budget.can_relax = False
            try:
                try:
                    return build_validated_output(offsets), True
                except (OutputSegmentLimit, GeneratedPltCapacityLimit):
                    if curve_budget is None or not curve_budget.can_relax or outlined_pages:
                        raise
                # The default precision and exact overlap merge both failed.
                # Re-evaluate eligible interior strokes once within 1 mm.
                curve_budget.merged = False
                curve_budget.relaxed = True
                return build_validated_output(offsets), True
            except OutputSegmentLimit:
                raise GeneratedPltCapacityLimit(
                    f'合并完全重合的线段后，参与页的线条数量仍超过 {maximum_segments:,} 段。'
                    '可移出封面、说明页，或按裁片分批转换。') from None
            except GeneratedPltCapacityLimit as exc:
                raise GeneratedPltCapacityLimit(f'合并完全重合的线段后仍超出输出上限。{exc}。'
                                                '可移出封面、说明页，或按裁片分批转换。') from None

        plain_fallback = False
        if allow_plain_fallback:
            from .pdf_plot_text import TextOutlineLimit
            try:
                output, merged_overlaps = convert_with_overlap_recovery()
            except TextOutlineLimit:
                plain_fallback = True
            except GeneratedPltCapacityLimit:
                if not outlined_pages:
                    raise
                plain_fallback = True
        if plain_fallback:
            # Keep the same document, placement, crop, rotation and job identity.
            # Only the new client opts in and can display the missing-text warning.
            simple_mode = False
            for key in ('print_marks', 'print_text', 'outlined_pages'):
                extraction.pop(key)
        if not allow_plain_fallback or plain_fallback:
            output, merged_overlaps = convert_with_overlap_recovery()
        extraction.pop('replay', None)
        pages, output_paths, output_width, output_height = output
        if curve_budget is not None and curve_budget.relaxed:
            merged_overlaps = curve_budget.merged
    finally:
        if mixed_pages is not None:
            mixed_pages.close()
        document.close()

    counts = {}
    if simple_mode:
        from collections import Counter
        counts = Counter(kind for marks in print_marks.values() for kind in marks.values())
        for page in pages.values():
            counts.update(page.get('removed_text', ()))
    plt = serialize_hpgl(output_paths, units_per_inch, line_width_mm)
    return plt, {
        **({'plain_fallback': 'text_capacity'} if plain_fallback else {}),
        **({'curve_recovery': True} if curve_budget and curve_budget.relaxed else {}),
        **({'simplification': {
            'removed_objects': sum(counts.values()),
            'by_kind': dict(counts),
            'output_segments': sum(
                (round(a['x']), round(a['y'])) != (round(b['x']), round(b['y']))
                for shape in output_paths for a, b in zip(shape, shape[1:])
            ),
        }} if simple_mode else {}),
        'page_count': page_count,
        'selected_count': len(enabled_pages),
        'empty_cells': max(rows * columns - len(enabled_pages), 0),
        'rows': rows,
        'columns': columns,
        'order': order,
        'output_rotation': output_rotation,
        'margin_mm': margin_mm,
        'preserve_outer_edges': preserve_outer_edges,
        **({'fit_cropped_cells': True} if fit_cropped_cells else {}),
        'crop_left_mm': crop_margins['left'],
        'crop_right_mm': crop_margins['right'],
        'crop_top_mm': crop_margins['top'],
        'crop_bottom_mm': crop_margins['bottom'],
        'width_mm': round(output_width * 25.4 / units_per_inch, 2),
        'height_mm': round(output_height * 25.4 / units_per_inch, 2),
        'source_types': sorted({page['source_type'] for page in pages.values()}),
        **({'merged_overlaps': True} if merged_overlaps else {}),
        'raster_fallback': any(page['source_type'] in ('raster', 'mixed') for page in pages.values()),
        **({'mixed_image_omissions': [
            {'page_number': page_index + 1, 'reason': reason}
            for page_index, page in pages.items() for reason in page.get('image_warnings', ())
        ]} if any(page.get('image_warnings') for page in pages.values()) else {}),
        'embedded_layout_detected': bool(embedded_layout),
        'embedded_layout_applied': embedded_layout_applied,
    }


def embedded_layout_matches_options(
    metadata,
    rows,
    columns,
    order,
    page_slots,
    crop_margins,
):
    if not metadata or not metadata.get('complete_layout') or page_slots is None:
        return False
    if rows != metadata['rows'] or columns != metadata['columns'] or order != metadata['order']:
        return False
    normalized_slots = [None if value is None else int(value) for value in page_slots]
    if normalized_slots != metadata['page_slots']:
        return False
    expected_crop = metadata['crop_margins_mm']
    return all(
        abs(float(crop_margins[side]) - float(expected_crop[side])) <= 1e-6
        for side in ('top', 'right', 'bottom', 'left')
    )


def normalize_generated_pdf_paths(shapes, metadata, units_per_inch):
    min_x = min(point['x'] for shape in shapes for point in shape)
    min_y = min(point['y'] for shape in shapes for point in shape)
    normalized = [
        [
            {
                'x': round(point['x'] - min_x),
                'y': round(point['y'] - min_y),
            }
            for point in shape
        ]
        for shape in shapes
    ]
    width = round(metadata['drawing_width_mm'] * units_per_inch / 25.4)
    height = round(metadata['drawing_height_mm'] * units_per_inch / 25.4)
    return normalized, width, height


def normalize_output_rotation(value):
    try:
        rotation = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError('output_rotation 参数无效') from error
    if rotation not in {0, 90, 180, 270}:
        raise ValueError('output_rotation 只支持 0、90、180、270')
    return rotation


def rotate_output_paths(shapes, width, height, rotation):
    """在完成拼版后绕输出边界顺时针旋转全部路径。"""
    if rotation == 0:
        return shapes, width, height

    def rotate_point(point):
        x = point['x']
        y = point['y']
        if rotation == 90:
            return {'x': round(y), 'y': round(width - x)}
        if rotation == 180:
            return {'x': round(width - x), 'y': round(height - y)}
        return {'x': round(height - y), 'y': round(x)}

    rotated = [[rotate_point(point) for point in shape] for shape in shapes]
    if rotation in {90, 270}:
        return rotated, height, width
    return rotated, width, height


def resolve_page_placements(page_count, rows, columns, order, page_slots, enabled_pages):
    """校验页面布局，并且只返回真正参与转换的页面。"""
    capacity = rows * columns
    if page_slots is not None:
        if len(page_slots) > capacity:
            raise ValueError('page_slots 数量不能超过行列总格数')
        selected_slots = [int(value) for value in page_slots if value is not None]
        if any(value < 0 or value >= page_count for value in selected_slots):
            raise ValueError('page_slots 包含无效页面')
        if len(selected_slots) != len(set(selected_slots)):
            raise ValueError('page_slots 不能重复使用同一页面')
        placements = [
            (slot_index, int(page_index))
            for slot_index, page_index in enumerate(page_slots)
            if page_index is not None
        ]
        enabled_pages = [page_index for _, page_index in placements]
    else:
        if enabled_pages is None:
            enabled_pages = list(range(page_count))
        enabled_pages = [int(index) for index in enabled_pages]
        if any(index < 0 or index >= page_count for index in enabled_pages):
            raise ValueError('enabled_pages 包含无效页面')
        enabled_pages = list(dict.fromkeys(enabled_pages))
        if len(enabled_pages) > capacity:
            raise ValueError('所选页面数量不能超过行列总格数')
        placements = [
            (output_index, page_index)
            for output_index, page_index in enumerate(enabled_pages)
        ]
    if not enabled_pages:
        raise ValueError('至少保留一个 PDF 页面')
    return placements, enabled_pages


def load_fitz():
    try:
        import pymupdf as fitz
    except ImportError as error:
        try:
            import fitz
        except ImportError:
            raise RuntimeError('PDF 转换服务缺少 PyMuPDF 依赖') from error
    return fitz


def open_pdf_document(source, fitz):
    try:
        document = fitz.open(stream=source, filetype='pdf')
    except Exception as error:
        file_data_error = getattr(fitz, 'FileDataError', None)
        if file_data_error and isinstance(error, file_data_error):
            raise ValueError('PDF 文件无法读取或已损坏') from error
        raise
    if not document.is_pdf:
        document.close()
        raise ValueError('文件内容不是 PDF，请选择原始 PDF 文件')
    if document.needs_pass:
        document.close()
        raise ValueError('PDF 需要密码，请先使用无需密码的版本')
    return document


def output_segment_limit():
    return max(1000, int(os.getenv('PDF_MAX_OUTPUT_SEGMENTS', '300000')))


def validate_pdf_complexity(document, *, preflight=None, fitz=None, independent_tool=False):
    maximum_pixels = max(1_000_000, int(os.getenv('PDF_MAX_TOTAL_PIXELS', '200000000')))
    maximum_drawings = max(1000, int(os.getenv('PDF_MAX_DRAWINGS', '250000')))
    total_pixels = 0
    total_drawings = 0
    for index in range(document.page_count):
        page = document.load_page(index)
        total_pixels += max(1, round(page.rect.width)) * max(1, round(page.rect.height))
        if total_pixels > maximum_pixels:
            raise ValueError(f'PDF 页面总像素量超过服务器限制（按原页面尺寸累计，上限 {maximum_pixels:,}）')
        read_drawings = getattr(page, 'get_cdrawings', page.get_drawings)
        if preflight is None:
            drawings = read_drawings()
        else:
            # The projection-only runtime also imports this module. It never
            # builds workbench thumbnails and does not need this dependency.
            from .pdf_preflight import page_preflight
            drawings = native_clip_drawings(page, read_drawings)
        if independent_tool:
            total_drawings += _count_page_drawings(page, drawings, fitz)
        elif preflight is None:
            total_drawings += len(drawings)
        else:
            total_drawings += sum(d.get('type') not in ('clip', 'group') for d in drawings)
        if total_drawings > maximum_drawings:
            raise ValueError(f'PDF 矢量路径数量超过服务器限制（{maximum_drawings:,} 个绘图对象）')
        if preflight is not None:
            preflight.append(page_preflight(page, drawings, fitz, output_segment_limit(),
                                            independent_tool=independent_tool))
        del drawings


def _count_page_drawings(page, drawings, fitz):
    """仅给 PDF 转 PLT 计算容量，不修改原绘图顺序、裁框和输出几何。"""
    width, height = page.rect.width, page.rect.height
    if getattr(page, 'rotation', 0) in (90, 270):
        # MuPDF 返回的绘图与笔画边界都在未旋转的页面物理坐标。
        width, height = height, width
    painted = None
    stroke_bounds = None
    read_bounds = getattr(page, 'get_bboxlog', None)

    def outside_page(bounds):
        if bounds is None or len(bounds) != 4 or not all(map(math.isfinite, bounds)):
            return False
        x0, y0, x1, y1 = bounds
        if x0 > x1 or y0 > y1:
            return False
        # 相切、横竖零高宽、裁边附近坐标均保留。
        return (x1 < -CROP_ROUNDING_PT or y1 < -CROP_ROUNDING_PT
                or x0 > width + CROP_ROUNDING_PT or y0 > height + CROP_ROUNDING_PT)

    count = 0
    for index, drawing in enumerate(drawings):
        kind = drawing.get('type')
        if kind in ('clip', 'group'):
            continue
        count += 1
        if not outside_page(drawing.get('rect')):
            continue
        if kind == 'f':
            count -= 1
        elif kind in ('s', 'fs') and read_bounds:
            if painted is None:
                try:
                    painted = read_bounds()
                except (AttributeError, TypeError, ValueError, RuntimeError):
                    painted = ()
            if stroke_bounds is None:
                from .pdf_page_budget import conservative_stroke_bounds

                stroke_bounds = conservative_stroke_bounds(page, drawings, fitz, painted)
            if outside_page(stroke_bounds.get(index)):
                count -= 1
    return count


def parse_crop_margins(options):
    """规范化四边裁剪值，非法输入必须显式失败。"""
    result = {}
    for side in ('left', 'right', 'top', 'bottom'):
        name = f'crop_{side}_mm'
        try:
            value = float(options.get(name, 0))
        except (TypeError, ValueError) as error:
            raise ValueError(f'{name} 参数无效') from error
        if not math.isfinite(value) or value < 0:
            raise ValueError(f'{name} 必须是大于等于 0 的有限数值')
        result[side] = value
    return result


def parse_page_crop_margins(value):
    """Validate per-source-page crop margins; empty means no override."""
    if value is None or value == '':
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError) as error:
            raise ValueError('逐页裁边格式无效') from error
    if not isinstance(value, dict):
        raise ValueError('逐页裁边必须是页码到四边数值的对象')
    if not value:
        return None
    result = {}
    sides = {'left', 'right', 'top', 'bottom'}
    for index, margins in value.items():
        if (not isinstance(index, str) or not index.isascii() or not index.isdecimal()
                or str(int(index)) != index or not isinstance(margins, dict)
                or set(margins) != sides):
            raise ValueError('逐页裁边页码或四边格式无效')
        normalized = {}
        for side, amount in margins.items():
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                raise ValueError('逐页裁边必须是大于等于 0 的有限数值')
            try:
                amount = float(amount)
            except (OverflowError, ValueError) as error:
                raise ValueError('逐页裁边必须是大于等于 0 的有限数值') from error
            if not math.isfinite(amount) or amount < 0:
                raise ValueError('逐页裁边必须是大于等于 0 的有限数值')
            normalized[side] = amount
        result[index] = normalized
    return result


def build_crop_rect(page, crop_margins, fitz, page_number=None, *, original_sheet=None):
    """手动裁边至少保留 1mm，原排版允许恢复未缩放的窄幅图。"""
    left = crop_margins['left'] * MM_TO_PT
    right = crop_margins['right'] * MM_TO_PT
    top = crop_margins['top'] * MM_TO_PT
    bottom = crop_margins['bottom'] * MM_TO_PT
    # Validate doubles before fitz.Rect quantizes coordinates; allow only
    # round-off at the 1mm boundary, not a smaller physical crop.
    remaining_width = page.rect.width - left - right
    remaining_height = page.rect.height - top - bottom
    def valid_extent(extent, axis):
        if extent >= MM_TO_PT - 1e-9:
            return True
        if original_sheet is None or extent <= 0:
            return False
        expected = original_sheet[f'drawing_{axis}_mm'] * MM_TO_PT
        return expected <= extent + CROP_ROUNDING_PT

    if not (valid_extent(remaining_width, 'width') and valid_extent(remaining_height, 'height')):
        prefix = f'第 {page_number} 页' if page_number else 'PDF 页面'
        raise ValueError(f'{prefix}裁边后必须至少保留 1mm × 1mm')
    return fitz.Rect(left, top, page.rect.width - right, page.rect.height - bottom)


def native_clip_drawings(page, read_drawings=None):
    """Read clip hierarchy when supported, retaining older Page compatibility."""
    try:
        return (read_drawings or page.get_drawings)(extended=True)
    except TypeError:
        return (read_drawings or page.get_drawings)()


def physical_rotation_matrix(page, fitz):
    """Map unrotated physical coordinates to the displayed page rectangle."""
    matrix = getattr(page, 'rotation_matrix', None)
    angle = getattr(page, 'rotation', 0)
    if not angle or matrix is None:
        return matrix
    # Some MuPDF versions use the raw CropBox dimensions for this translation
    # even though the drawing coordinates and page.rect already apply UserUnit.
    return fitz.Matrix(matrix.a, matrix.b, matrix.c, matrix.d,
                       page.rect.width if angle in (90, 180) else 0,
                       page.rect.height if angle in (180, 270) else 0)


def iter_native_drawing_scopes(drawings):
    """Track native clipping and group scopes in painting order."""
    scopes = []
    for drawing in drawings:
        level = drawing.get('level', 0)
        while scopes and scopes[-1]['level'] >= level:
            scopes.pop()
        if drawing.get('type') in ('clip', 'group'):
            scopes.append(drawing)
        else:
            yield drawing, scopes


def iter_native_clipped_drawings(page, drawings, fitz, crop_rect):
    """Yield drawings with their visible rectangular bounds in display coordinates.

    Scissors are exact for rectangular clips. Legacy shared callers retain
    the existing bounding-box limitation for other clip contours.
    """
    rotation_matrix = getattr(page, 'rotation_matrix', None)
    for drawing, scopes in iter_native_drawing_scopes(drawings):
        visible_crop = crop_rect
        for scope in scopes:
            if scope['type'] == 'clip':
                native_rect = fitz.Rect(scope['scissor'])
                visible_crop = visible_crop & (native_rect * rotation_matrix
                                               if rotation_matrix is not None else native_rect)
        if not visible_crop.is_empty:
            yield drawing, visible_crop


def layout_page_offsets(page_cells, rows, tile_width, tile_height, gap_units, extensions):
    offsets = {}
    for index, (row, column) in page_cells.items():
        left, bottom = extensions.get(index, (0, 0))
        offsets[index] = (column * (tile_width + gap_units) - left,
                          (rows - row - 1) * (tile_height + gap_units) - bottom)
    return offsets


def extract_layout_pages(document, page_crops, units_per_inch, fitz, remaining_segments, *,
                         ignore_internal_guides, ignore_crop_guides, preserve_outer_edges,
                         merge_offsets=None, print_marks=None, print_text=None, outlined_pages=None,
                         mixed_pages=None, respect_pdf_clips=False, curve_budget=None, replay=None,
                         shared_edges=None):
    pages = {}
    seen_edges = set() if merge_offsets is not None else None
    # 水印证据只对本次实际参与的页面有效，重试须重新验证。
    if mixed_pages is not None:
        mixed_pages.reset_decoration_checks(document if print_marks is not None else None, page_crops)
    extract = _extract_page if replay is None else replay.extract
    for index, (crop, base_crop) in page_crops.items():
        source_page = document.load_page(index)
        overlap_options = ({'seen_edges': seen_edges, 'page_offset': merge_offsets[index]}
                           if merge_offsets is not None else {})
        if merge_offsets is not None and shared_edges is not None:
            width, height, right, top = shared_edges[index]
            # 两个方向分别核对。保留外围裁边时，仅外侧伸展，内侧接缝不变。
            x_edge = ((crop.x1 - crop.x0) * units_per_inch / 72
                      if base_crop.width * units_per_inch / 72 == width and crop.x1 == base_crop.x1 else None)
            y_edge = ((crop.y1 - crop.y0) * units_per_inch / 72
                      if base_crop.height * units_per_inch / 72 == height and crop.y0 == base_crop.y0 else None)
            overlap_options['grid_edge'] = (x_edge, y_edge, right, top)
        page = extract(
            source_page, units_per_inch, fitz, remaining_segments, crop,
            **({'excluded_seqnos': print_marks.get(index, {})} if print_marks is not None else {}),
            ignore_internal_guides=ignore_internal_guides,
            ignore_crop_guides=ignore_crop_guides,
            guide_crop_rect=base_crop,
            respect_native_clips=preserve_outer_edges or respect_pdf_clips,
            respect_pdf_clips=respect_pdf_clips,
            mixed_pages=mixed_pages, curve_budget=curve_budget,
            **overlap_options,
        )
        remaining_segments -= sum(len(shape) - 1 for shape in page['shapes'])
        if print_marks is not None and (page['source_type'] in ('vector', 'mixed') or page.get('scan_centerline')):
            # Raw PDF text is separate from get_drawings(). Keep annotations on
            # mixed vector/text pages; pure text/image pages already use tracing.
            from .pdf_plot_text import text_outline_page
            page['removed_text'] = []
            text = text_outline_page(source_page, fitz, print_text.get(index), page['removed_text'],
                                     strip_internal=ignore_internal_guides)
            if text is not None:
                owner, text_page = text
                if outlined_pages is not None:
                    outlined_pages.add(index)
                with owner:
                    letters = _extract_page(
                        text_page, units_per_inch, fitz, remaining_segments, crop,
                        ignore_crop_guides=False, respect_native_clips=True,
                        respect_pdf_clips=respect_pdf_clips, curve_budget=curve_budget, **overlap_options,
                    )
                remaining_segments -= sum(len(shape)-1 for shape in letters['shapes'])
                page['shapes'].extend(letters['shapes'])
        if remaining_segments < 0:
            raise OutputSegmentLimit()
        pages[index] = page
    if mixed_pages is not None:
        mixed_pages.require_confirmed_decorations()
    return pages


# 等值的正负零统一，保留相邻双精度坐标的每一位，不能按毫米或整格去重。
_PACK_EDGE = Struct('4d').pack


def _edge_position(x, y, offset, grid_edge):
    # 例如第六页末端 5w+w 与第七页开头 6w 可能差一个浮点尾数。
    # 仅在局部坐标严格等于格宽或格高时使用相邻格的起点。
    return (grid_edge[2] if grid_edge and x == grid_edge[0] else x + offset[0],
            grid_edge[3] if grid_edge and y == grid_edge[1] else y + offset[1])


def unique_visible_runs(points, seen_edges, placed_point, budget=None):
    """Keep first traversal in either direction, splitting at repeated edges."""
    run = []
    if len(points) < 2:
        return
    a = placed_point(points[0])
    for start, end in zip(points, points[1:]):
        b = placed_point(end)
        first, last = (a, b) if a <= b else (b, a)
        edge = _PACK_EDGE(first[0] or 0., first[1] or 0., last[0] or 0., last[1] or 0.)
        a = b
        if edge in seen_edges:
            if budget is not None:
                budget.merged = True
            if run:
                yield run
                run = []
            continue
        seen_edges.add(edge)
        if not run:
            run.append(start)
        run.append(end)
    if run:
        yield run


def _extract_page(
    page,
    units_per_inch,
    fitz,
    remaining_segments,
    crop_rect=None,
    ignore_internal_guides=False,
    ignore_crop_guides=True,
    guide_crop_rect=None,
    respect_native_clips=False,
    seen_edges=None,
    page_offset=(0, 0),
    excluded_seqnos=None,
    mixed_pages=None,
    respect_pdf_clips=False,
    curve_budget=None,
    record=None,
    grid_edge=None,
):
    crop_rect = crop_rect or fitz.Rect(0, 0, page.rect.width, page.rect.height)
    page_width = crop_rect.width * units_per_inch / 72
    page_height = crop_rect.height * units_per_inch / 72
    shapes = []
    merge_overlaps = seen_edges is not None
    # Compact tuples let us skip discarded print objects without constructing
    # a Point/Rect instance for every vertex of their outlines.
    compact = (respect_pdf_clips or merge_overlaps or excluded_seqnos is not None) and hasattr(page, 'get_cdrawings')
    read_drawings = page.get_cdrawings if compact else page.get_drawings
    drawings = native_clip_drawings(page, read_drawings) if respect_native_clips else read_drawings()
    rotation_matrix = getattr(page, 'rotation_matrix', None)
    if respect_pdf_clips:
        from .pdf_mixed_visibility import exact_native_regions
        rotation_matrix = physical_rotation_matrix(page, fitz)
        visible_drawings = exact_native_regions(page, drawings, fitz, crop_rect, rotation_matrix)
    elif respect_native_clips:
        visible_drawings = ((drawing, rect, None) for drawing, rect in
                            iter_native_clipped_drawings(page, drawings, fitz, crop_rect))
    else:
        visible_drawings = ((drawing, crop_rect, None) for drawing in drawings)
    def placed_point(point):
        return _edge_position((point.x - crop_rect.x0) * units_per_inch / 72,
                              (crop_rect.y1 - point.y) * units_per_inch / 72, page_offset, grid_edge)

    seen_items = set() if merge_overlaps else None
    plotter = None
    if curve_budget is not None:
        from .pdf_plot_paths import PlotPaths
        plotter = PlotPaths(page, drawings, fitz, curve_budget)

    def legacy_paths(drawing, clip_key):
        for item in drawing.get('items', []):
            if merge_overlaps:
                # An exact primitive in the same clip yields the same segments.
                # This bounded cache only avoids repeatedly flattening curves.
                key = (item, clip_key)
                if key in seen_items:
                    continue
                if len(seen_items) >= 16384:
                    seen_items.clear()
                seen_items.add(key)
            if merge_overlaps and item[0] == 'c' and tuple(item[1]) > tuple(item[-1]):
                # Reversed control points describe the same curve. Evaluate it in
                # one direction to avoid last-bit differences in the segment keys.
                points = drawing_item_points(('c', *reversed(item[1:])), fitz)[::-1]
            else:
                points = drawing_item_points(item, fitz)
            yield points

    def selected_drawings():
        for drawing, visible_crop, contour in visible_drawings:
            if excluded_seqnos and drawing.get('seqno') in excluded_seqnos:
                continue
            if (respect_pdf_clips and plotter is not None
                    and not drawing.get('fill_opacity') and not drawing.get('stroke_opacity')):
                # 保留透明操作的序号，避免把连续填充误判为被其他内容隔开。
                yield drawing, visible_crop, contour
                continue
            fill = drawing.get('fill')
            if respect_native_clips:
                # A fully transparent or pure white fill without a stroke has
                # no ink in the preview. Keep near-white fills: they can still
                # render to RGB 254, retaining a visible alpha of 1.
                if (drawing.get('type') == 'f' and drawing.get('color') is None
                        and (drawing.get('fill_opacity', 1) <= 0
                             or (fill is not None and all(channel >= 1 for channel in fill)))):
                    continue
            if respect_pdf_clips and drawing.get('color') is not None:
                stroke_ink = drawing.get('stroke_opacity', 1) > 0 and min(drawing['color']) < 1
                fill_ink = (fill is not None and drawing.get('fill_opacity', 1) > 0 and min(fill) < 1)
                if not (stroke_ink or fill_ink):
                    continue
            if ignore_internal_guides and is_internal_guide_drawing(drawing):
                continue
            if ignore_crop_guides and is_crop_guide_drawing(drawing, guide_crop_rect or crop_rect, rotation_matrix, fitz):
                continue
            yield drawing, visible_crop, contour

    selected = selected_drawings()
    if plotter is not None and respect_pdf_clips:
        from .pdf_fill_union import merge_fill_regions
        selected = merge_fill_regions(selected, fitz, rotation_matrix, page=page)
    page_rect = page.rect
    page_width_pt, page_height_pt = page_rect.width, page_rect.height
    # pymupdf 对无旋转的点同样会做一次 float32 舍入，不能直接跳过。
    identity = rotation_matrix is not None and tuple(rotation_matrix) == (1, 0, 0, 1, 0, 0)
    if identity:
        pair = Struct('ff')
    for drawing, visible_crop, contour in selected:
        drawing_shapes = []
        first_run = True
        covers = drawing.get('_ink_covers', ())
        covered_fill_edges = drawing.get('_covered_fill_edges')
        clip_key = (tuple(visible_crop), contour, covers, covered_fill_edges) if merge_overlaps else None
        if merge_overlaps and plotter is not None and '_ink_window' in drawing:
            # 同一中心线在不同笔宽、原生裁区下，伸入窗口的墨迹可能完全不同。
            clip_key += (drawing['width'], tuple(drawing['_ink_window']), drawing.get('_ink_polygon'),
                         drawing.get('_fringe_pen'))
        if '_merged_fill_paths' in drawing:
            paths = drawing['_merged_fill_paths']
        elif plotter is not None:
            bounds = drawing.get('rect')
            if bounds is not None and '_ink_window' not in drawing and drawing.get('dashes') in (None, '', '[] 0'):
                rect = fitz.Rect(bounds).normalize()
                if rotation_matrix is not None:
                    rect = rect * rotation_matrix
                # Bounds may have zero height or width on real strokes.
                if (rect.x1 < visible_crop.x0 - CROP_ROUNDING_PT or rect.x0 > visible_crop.x1 + CROP_ROUNDING_PT or
                        rect.y1 < visible_crop.y0 - CROP_ROUNDING_PT or rect.y0 > visible_crop.y1 + CROP_ROUNDING_PT):
                    continue
            paths = plotter.paths(drawing, clip_key, visible_crop, rotation_matrix, contour)
        else:
            paths = legacy_paths(drawing, clip_key)
        if '_ink_window' in drawing:
            from .pdf_native_ink import visible_pen_runs
            # B/B* 的隐式填充闭边及虚线空档都没有描边，不能据填充边推算笔宽。
            pen_paths = None
            if plotter is not None and (drawing['type'] == 'fs' or '_union_stroke_outlines' in drawing):
                pen = {**drawing, 'type': 's', 'fill': None}
                pen.pop('_union_stroke_outlines', None)
                pen_paths = plotter.paths(pen, None, visible_crop, rotation_matrix, contour)
            paths = visible_pen_runs(paths, drawing, rotation_matrix, fitz, pen_paths)
        for points in paths:
            # get_drawings 返回未旋转坐标，先转成与预览及 page.rect 一致的显示坐标。
            if identity:
                points = [fitz.Point(*pair.unpack(pair.pack(p.x, p.y))) for p in points]
            elif rotation_matrix is not None:
                points = [point * rotation_matrix for point in points]
            clipped_paths = clip_page_polyline(points, page_width_pt, page_height_pt, fitz, visible_crop)
            if contour is not None:
                from .pdf_mixed_visibility import clip_to_contour
                clipped_paths = clip_to_contour(clipped_paths, contour, fitz)
            if covered_fill_edges is not None:
                from .pdf_mixed_visibility import clip_to_contour
                clipped_paths = clip_to_contour(clipped_paths, covered_fill_edges, fitz, exclude=True)
            for cover in covers:
                clipped_paths = cover.clips(clipped_paths, fitz)
            for clipped in clipped_paths:
                if (plotter is not None and len(clipped) >= 2 and fitz_points_equal(clipped[0], clipped[-1])
                        and all(fitz_points_equal(clipped[0], p) for p in clipped[1:])
                        and any(not fitz_points_equal(points[0], p) for p in points[1:])):
                    continue  # Contact at one clip boundary is not a pen-down run.
                if record is not None and record.data is not None and len(clipped) >= 2:
                    record.append(clipped, first_run, crop_rect, units_per_inch)
                    first_run = False
                runs = unique_visible_runs(clipped, seen_edges, placed_point, curve_budget) if merge_overlaps else (clipped,)
                for visible_points in runs:
                    if len(visible_points) - 1 > remaining_segments:
                        raise OutputSegmentLimit()
                    converted = [
                        {
                            'x': (point.x - crop_rect.x0) * units_per_inch / 72,
                            'y': (crop_rect.y1 - point.y) * units_per_inch / 72,
                        }
                        for point in visible_points
                    ]
                    append_contiguous_shape(drawing_shapes, converted)
                    remaining_segments -= len(visible_points) - 1
        shapes.extend(drawing_shapes)
    has_vector_drawings = (any(item.get('type') not in {'clip', 'group'} for item in drawings)
                           if respect_native_clips else bool(drawings))
    traced = (mixed_pages.trace(page, crop_rect, units_per_inch, remaining_segments, rotation_matrix, shapes)
              if mixed_pages is not None else None)
    if traced is not None:
        image_shapes, warnings = traced
        return {
            'width_units': page_width,
            'height_units': page_height,
            'shapes': [*shapes, *image_shapes],
            'source_type': ('mixed' if shapes else 'raster') if image_shapes else 'vector',
            'image_warnings': warnings,
            'scan_centerline': bool(image_shapes),
        }
    if has_vector_drawings:
        return {
            'width_units': page_width,
            'height_units': page_height,
            'shapes': shapes,
            'source_type': 'vector',
        }
    # An empty tile without a border has no paths. Never rasterize its
    # printed page number into the middle of the recovered drawing.
    cleaned = None
    if ignore_internal_guides:
        from .pdf_plot_text import without_internal_print_text
        cleaned = without_internal_print_text(page, fitz)
    try:
        image_page = cleaned[0] if cleaned is not None else page
        if ignore_internal_guides and not image_page.get_bboxlog():
            return dict(width_units=page_width, height_units=page_height, shapes=[], source_type='vector')
        return {
            'width_units': page_width,
            'height_units': page_height,
            'shapes': rasterize_page(image_page, units_per_inch, fitz, remaining_segments, crop_rect),
            'source_type': 'raster',
        }
    finally:
        if cleaned is not None:
            cleaned.close()


def is_internal_guide_drawing(drawing):
    color = drawing.get('color')
    if not color or len(color) < 3:
        return False
    red, green, blue = (float(value) for value in color[:3])
    is_page_guide = (
        abs(red) <= 0.02
        and abs(green - 0.55) <= 0.02
        and abs(blue - 0.55) <= 0.02
    )
    is_scale_marker = (
        abs(red - 1.0) <= 0.02
        and abs(green) <= 0.02
        and abs(blue) <= 0.02
    )
    return is_page_guide or is_scale_marker


def append_contiguous_shape(shapes, points):
    if len(points) < 2:
        return
    if shapes and hpgl_points_equal(shapes[-1][-1], points[0]):
        shapes[-1].extend(points[1:])
        return
    shapes.append(points)


def hpgl_points_equal(first, second):
    return (
        abs(float(first['x']) - float(second['x'])) < 1e-7
        and abs(float(first['y']) - float(second['y'])) < 1e-7
    )


def is_crop_guide_drawing(drawing, crop_rect, rotation_matrix, fitz):
    """只忽略恰好位于裁边线上的纯红色水平或垂直辅助线。"""
    color = drawing.get('color')
    if (
        not color
        or len(color) < 3
        or color[0] < 0.9
        or color[1] > 0.1
        or color[2] > 0.1
    ):
        return False

    tolerance = 0.5
    found_visible_item = False
    for item in drawing.get('items', []):
        points = drawing_item_points(item, fitz)
        if rotation_matrix is not None:
            points = [point * rotation_matrix for point in points]
        if not points:
            continue
        found_visible_item = True
        on_vertical_boundary = any(
            all(abs(point.x - edge_x) <= tolerance for point in points)
            for edge_x in (crop_rect.x0, crop_rect.x1)
        )
        on_horizontal_boundary = any(
            all(abs(point.y - edge_y) <= tolerance for point in points)
            for edge_y in (crop_rect.y0, crop_rect.y1)
        )
        if not on_vertical_boundary and not on_horizontal_boundary:
            return False
    return found_visible_item


# Preserve 1:1 output. Keep room below the 1 mm contour tolerance for
# clipping and final plotter-coordinate rounding (0.025 mm at 1016/in).
CURVE_ERROR_PT = 0.2 * MM_TO_PT


def adaptive_curve_points(item, fitz, tolerance_pt=CURVE_ERROR_PT, *, refine=None):
    """Flatten one cubic in physical point coordinates, preserving reversals."""
    controls = tuple(map(tuple, item[1:5]))
    # Use one evaluation order for reversed paths, including during retries.
    reverse = controls[::-1] < controls
    if reverse:
        controls = controls[::-1]
    result = [fitz.Point(controls[0])]
    xmin, ymin = map(min, zip(*controls))
    xmax, ymax = map(max, zip(*controls))
    span = max(xmax - xmin, ymax - ymin)
    # Small notches and lettering still need a shape, not just a chord.
    error = min(tolerance_pt, max(.01, .025 * span))
    # A long thin filled crescent still has two sides. Only a truly
    # straight, monotone cubic should collapse into its closing edge.
    a, b, c, d = controls
    vx, vy = d[0] - a[0], d[1] - a[1]
    chord = math.hypot(vx, vy)
    if chord:
        altitude = max(abs(vx*(y-a[1]) - vy*(x-a[0])) for x, y in (b, c)) / chord
        if altitude:
            error = min(error, max(.002, altitude / 4))
    pending = [(controls, 0)]
    while pending:
        ((x0, y0), (x1, y1), (x2, y2), (x3, y3)), level = pending.pop()
        dx, dy = x3 - x0, y3 - y0
        length = math.hypot(dx, dy)
        # A cubic stays inside the convex hull of its four controls. Test
        # projections too: a collinear path can turn back beyond an endpoint.
        cross = max(abs(dx*(y1-y0) - dy*(x1-x0)), abs(dx*(y2-y0) - dy*(x2-x0)))
        low = min(dx*(x1-x0) + dy*(y1-y0), dx*(x2-x0) + dy*(y2-y0))
        high = max(dx*(x1-x3) + dy*(y1-y3), dx*(x2-x3) + dy*(y2-y3))
        flat = length and cross <= error*length and low >= -1e-6*length and high <= 1e-6*length
        if flat and cross and refine and length > .35 * MM_TO_PT:
            # Near a tangent a small normal error can move the intersection
            # many millimetres along a cut. Bound the chord there as well.
            flat = not refine(min(x0,x1,x2,x3), min(y0,y1,y2,y3),
                              max(x0,x1,x2,x3), max(y0,y1,y2,y3))
        if (flat or max(abs(x1-x0), abs(x2-x0), abs(y1-y0), abs(y2-y0), length) <= .001):
            result.append(fitz.Point(x3, y3))
            continue
        if level >= 32 or len(result) > 65536:
            raise OutputSegmentLimit()
        ab = ((x0+x1)/2, (y0+y1)/2)
        cd = ((x2+x3)/2, (y2+y3)/2)
        abc = ((x0+2*x1+x2)/4, (y0+2*y1+y2)/4)
        bcd = ((x1+2*x2+x3)/4, (y1+2*y2+y3)/4)
        mid = ((abc[0]+bcd[0])/2, (abc[1]+bcd[1])/2)
        pending.append(((mid, bcd, cd, (x3, y3)), level+1))
        pending.append((((x0, y0), ab, abc, mid), level+1))
    if reverse:
        result.reverse()
    return result


def drawing_item_points(item, fitz):
    kind = item[0]
    if isinstance(item[1], tuple):
        # Compact MuPDF paths use tuples. Match Page.get_drawings normalization.
        if kind == 're':
            item = (kind, fitz.Rect(item[1]).normalize())
        elif kind == 'qu':
            item = (kind, fitz.Quad(item[1]))
        elif kind in ('l', 'c'):
            item = (kind, *(fitz.Point(point) for point in item[1:]))
    if kind == 'l':
        return [item[1], item[2]]
    if kind == 're':
        rect = item[1]
        return [rect.tl, rect.tr, rect.br, rect.bl, rect.tl]
    if kind == 'qu':
        quad = item[1]
        return [quad.ul, quad.ur, quad.lr, quad.ll, quad.ul]
    if kind == 'c':
        return cubic_bezier(item[1], item[2], item[3], item[4], fitz)
    return []


def clip_page_polyline(points, width, height, fitz, clip_rect=None):
    if len(points) < 2:
        return []
    # 完全在框内的连续笔画可跳过逐段裁切。保留原端点插值的浮点舍入，
    # 避免跨页去重或半格取整出现差异。边界外的点仍走原吸附和裁剪。
    if clip_rect is not None:
        left, top, right, bottom = clip_rect.x0, clip_rect.y0, clip_rect.x1, clip_rect.y1
        if all(left <= p.x <= right and top <= p.y <= bottom for p in points):
            inside = [points[0]]
            for a, b in zip(points, points[1:]):
                x, y = a.x + (b.x - a.x), a.y + (b.y - a.y)
                if x == b.x and y == b.y:
                    inside.append(b)
                elif left <= x <= right and top <= y <= bottom and abs(x-b.x) < 1e-7 and abs(y-b.y) < 1e-7:
                    inside.append(fitz.Point(x, y))
                else:
                    break
            else:
                return [inside]
    paths = []
    current = []
    for start, end in zip(points, points[1:]):
        clipped = clip_page_segment(start, end, width, height, fitz, clip_rect)
        if not clipped:
            if len(current) > 1:
                paths.append(current)
            current = []
            continue
        clipped_start, clipped_end = clipped
        if not current or not fitz_points_equal(current[-1], clipped_start):
            if len(current) > 1:
                paths.append(current)
            current = [clipped_start]
        current.append(clipped_end)
    if len(current) > 1:
        paths.append(current)
    return paths


def clip_page_segment(start, end, width, height, fitz, clip_rect=None):
    x1, y1 = start.x, start.y
    x2, y2 = end.x, end.y
    lower = 0.0
    upper = 1.0
    minimum_x = clip_rect.x0 if clip_rect is not None else 0
    maximum_x = clip_rect.x1 if clip_rect is not None else width
    minimum_y = clip_rect.y0 if clip_rect is not None else 0
    maximum_y = clip_rect.y1 if clip_rect is not None else height
    # Match the broad-phase bounds check. Only snap endpoints that lie
    # just outside the crop, never extend a shallow crossing along its edge.
    if clip_rect is not None:
        def snap(value, low, high):
            if low - CROP_ROUNDING_PT <= value < low:
                return low
            if high < value <= high + CROP_ROUNDING_PT:
                return high
            return value
        x1, x2 = (snap(x, minimum_x, maximum_x) for x in (x1, x2))
        y1, y2 = (snap(y, minimum_y, maximum_y) for y in (y1, y2))
    dx, dy = x2 - x1, y2 - y1
    for direction, distance in (
        (-dx, x1 - minimum_x),
        (dx, maximum_x - x1),
        (-dy, y1 - minimum_y),
        (dy, maximum_y - y1),
    ):
        if abs(direction) < 1e-12:
            if distance < 0:
                return None
            continue
        ratio = distance / direction
        if direction < 0:
            if ratio > upper:
                return None
            lower = max(lower, ratio)
        else:
            if ratio < lower:
                return None
            upper = min(upper, ratio)
    def inside_crop(ratio):
        return fitz.Point(
            min(max(x1 + ratio * dx, minimum_x), maximum_x),
            min(max(y1 + ratio * dy, minimum_y), maximum_y),
        )

    return inside_crop(lower), inside_crop(upper)


def fitz_points_equal(first, second):
    return abs(first.x - second.x) < 1e-7 and abs(first.y - second.y) < 1e-7


def cubic_bezier(start, control_a, control_b, end, fitz, steps=BEZIER_STEPS):
    points = []
    for index in range(steps + 1):
        t = index / steps
        inverse = 1 - t
        points.append(fitz.Point(
            inverse ** 3 * start.x
            + 3 * inverse ** 2 * t * control_a.x
            + 3 * inverse * t ** 2 * control_b.x
            + t ** 3 * end.x,
            inverse ** 3 * start.y
            + 3 * inverse ** 2 * t * control_a.y
            + 3 * inverse * t ** 2 * control_b.y
            + t ** 3 * end.y,
        ))
    return points


def rasterize_page(
    page,
    units_per_inch,
    fitz,
    remaining_segments=MAX_RASTER_SEGMENTS,
    crop_rect=None,
):
    scale = RASTER_DPI / 72
    pixmap = page.get_pixmap(
        matrix=fitz.Matrix(scale, scale),
        alpha=False,
        clip=crop_rect,
    )
    channels = pixmap.n
    samples = pixmap.samples
    shapes = []
    pixel_units = units_per_inch / RASTER_DPI
    for y in range(pixmap.height):
        run_start = None
        row_offset = y * pixmap.width * channels
        for x in range(pixmap.width + 1):
            dark = False
            if x < pixmap.width:
                offset = row_offset + x * channels
                red, green, blue = samples[offset:offset + 3]
                dark = (red * 299 + green * 587 + blue * 114) / 1000 < 210
            if dark and run_start is None:
                run_start = x
            elif not dark and run_start is not None:
                if x - run_start >= 2:
                    shapes.append([
                        {'x': run_start * pixel_units, 'y': (pixmap.height - y) * pixel_units},
                        {'x': x * pixel_units, 'y': (pixmap.height - y) * pixel_units},
                    ])
                run_start = None
                if len(shapes) > MAX_RASTER_SEGMENTS:
                    raise ValueError(f'图片页描线超过单页线条数量上限 {MAX_RASTER_SEGMENTS:,} 段。'
                                     '可换用原始矢量 PDF，或将这一页按裁片分开。')
                if len(shapes) > remaining_segments:
                    raise OutputSegmentLimit()
    return shapes


def page_index_to_cell(page_index, rows, columns, order):
    capacity = rows * columns
    if page_index >= capacity:
        return None
    if order == 'column':
        return page_index % rows, page_index // rows
    return page_index // columns, page_index % columns


def offset_shape(shape, offset_x, offset_y):
    return [
        {'x': round(point['x'] + offset_x), 'y': round(point['y'] + offset_y)}
        for point in shape
    ]


def serialize_hpgl(shapes, units_per_inch, line_width_mm):
    commands = ['IN;', 'WU0;', 'SP1;']
    commands.append(f'PW{format_hpgl_decimal(line_width_mm)};')
    for shape in shapes:
        if len(shape) < 2:
            continue
        commands.append(f"PU{format_point(shape[0])};")
        commands.append('PD' + ','.join(format_point(point) for point in shape) + ';')
    commands.append('PU;')
    commands.append('SP0;')
    return ''.join(commands).encode('ascii')


def validate_generated_plt(shapes, units_per_inch):
    valid_shapes = [shape for shape in shapes if len(shape) >= 2]
    maximum_paths = max(100, int(os.getenv('PLT_MAX_PATHS', '100000')))
    if len(valid_shapes) > maximum_paths:
        raise GeneratedPltCapacityLimit(f'PLT 路径过多，最多支持 {maximum_paths} 条')

    emitted_points = sum(len(shape) + 1 for shape in valid_shapes)
    maximum_points = max(1000, int(os.getenv('PLT_MAX_POINTS', '500000')))
    if emitted_points > maximum_points:
        raise GeneratedPltCapacityLimit(f'PLT 坐标点过多，最多支持 {maximum_points} 个')

    emitted_commands = 6 + len(valid_shapes) * 2
    maximum_commands = max(1000, int(os.getenv('PLT_MAX_COMMANDS', '250000')))
    if emitted_commands > maximum_commands:
        raise GeneratedPltCapacityLimit(f'PLT 命令数量过多，最多支持 {maximum_commands} 条')

    if not valid_shapes:
        return
    low_x = high_x = valid_shapes[0][0]['x']
    low_y = high_y = valid_shapes[0][0]['y']
    for shape in valid_shapes:
        for point in shape:
            x, y = point['x'], point['y']
            if x < low_x:
                low_x = x
            elif x > high_x:
                high_x = x
            if y < low_y:
                low_y = y
            elif y > high_y:
                high_y = y
    width_mm = (high_x - low_x) * 25.4 / units_per_inch
    height_mm = (high_y - low_y) * 25.4 / units_per_inch
    maximum_dimension = max(100, float(os.getenv('PLT_MAX_DIMENSION_MM', '10000')))
    if width_mm > maximum_dimension or height_mm > maximum_dimension:
        raise ValueError(f'PLT 尺寸过大，单边最多支持 {maximum_dimension:g}mm')


def format_point(point):
    return f"{int(round(point['x']))},{int(round(point['y']))}"


def format_hpgl_decimal(value):
    return f'{float(value):.6f}'.rstrip('0').rstrip('.')


def positive_int(value, name, maximum=24):
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f'{name} 参数无效') from error
    if result <= 0 or result > maximum:
        raise ValueError(f'{name} 必须在 1～{maximum} 之间')
    return result


def clamp(value, minimum, maximum):
    return min(max(value, minimum), maximum)
