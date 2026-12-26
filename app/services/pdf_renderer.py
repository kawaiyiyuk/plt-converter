import math
import os
import zlib

import pymupdf

from .pdf_metadata import MAX_GRID_SIZE, encode_pdf_layout_metadata, max_roundtrip_drawing_dimension_mm
from .plt_parser import PLT_LABEL_FONT_SIZE_PT


MM_TO_PT = 72 / 25.4
PDF_MAX_PAGE_POINTS = 14400
PAPER_SIZES_MM = {
    'A0': (841, 1189),
    'A1': (594, 841),
    'A2': (420, 594),
    'A3': (297, 420),
    'A4': (210, 297),
    'LETTER': (216, 279),
}


def _label_position(shape, x, y):
    rotation = shape.get('rotation', 0)
    if not rotation:
        return f'{x} {y} Td'
    matrix = {90: '0 1 -1 0', 180: '-1 0 0 -1', 270: '0 -1 1 0'}[rotation]
    return f'{matrix} {x} {y} Tm'


def measure_display_bounds(document):
    """Return PDF ink bounds relative to the original geometry origin."""
    metrics = document['metrics']
    unit_to_pt = 72 / float(metrics['units_per_inch'])
    width = metrics['width_mm'] * MM_TO_PT
    height = metrics['height_mm'] * MM_TO_PT
    bounds = [0.0, 0.0, width, height]
    labels = [shape for shape in document['shapes'] if shape['type'] == 'text' and shape.get('text')]
    if not labels:
        return {'min_x_pt': 0.0, 'min_y_pt': 0.0, 'max_x_pt': width,
                'max_y_pt': height, 'text_bounds_pt': []}

    # A stroke marker precedes every LB. Some controls emit no fill-text box;
    # markers preserve the label-to-ink mapping without guessing by position.
    probe_content = '\n'.join(
        'q 1 w 10 10 m 11 10 l S Q\n'
        f'BT /F1 {PLT_LABEL_FONT_SIZE_PT:g} Tf {_label_position(shape, 100, 100)} <{utf16be_hex(shape["text"])}> Tj ET'
        for shape in labels
    )
    probe = build_pdf_document([probe_content], 1000, 1000)
    with pymupdf.open(stream=probe, filetype='pdf') as measured:
        logs = measured[0].get_bboxlog()
    ink_by_label = []
    for kind, rect in logs:
        if kind == 'stroke-path':
            ink_by_label.append([])
        elif kind == 'fill-text' and ink_by_label:
            ink_by_label[-1].append(rect)
    if len(ink_by_label) != len(labels):
        raise ValueError('PLT 文字范围无法测量')

    text_bounds = []
    for shape, ink_boxes in zip(labels, ink_by_label):
        if not ink_boxes:
            text_bounds.append(None)
            continue
        ink = (
            min(rect[0] for rect in ink_boxes),
            min(rect[1] for rect in ink_boxes),
            max(rect[2] for rect in ink_boxes),
            max(rect[3] for rect in ink_boxes),
        )
        anchor_x = (shape['point']['x'] - metrics['min_x']) * unit_to_pt
        anchor_y = (shape['point']['y'] - metrics['min_y']) * unit_to_pt
        actual = [anchor_x + ink[0] - 100, anchor_y + 900 - ink[3],
                  anchor_x + ink[2] - 100, anchor_y + 900 - ink[1]]
        text_bounds.append(actual)
        bounds[0] = min(bounds[0], actual[0])
        bounds[1] = min(bounds[1], actual[1])
        bounds[2] = max(bounds[2], actual[2])
        bounds[3] = max(bounds[3], actual[3])
    return dict(zip(('min_x_pt', 'min_y_pt', 'max_x_pt', 'max_y_pt'), bounds),
                text_bounds_pt=text_bounds)


def render_pdf(document, options=None):
    options = options or {}
    metrics = document['metrics']
    shapes = document['shapes']
    margin_mm = max(0, float(options.get('margin_mm', 10)))
    line_width_pt = max(0.03, float(options.get('line_width_mm', 0.265))) * MM_TO_PT
    paper_size = str(options.get('paper_size', 'A4')).upper()
    orientation = str(options.get('orientation', 'portrait')).lower()
    single_page = bool(options.get('single_page_output', False))
    show_page_number = bool(options.get('show_page_number', True))
    enabled_pages = options.get('enabled_pages')
    disabled_pages = options.get('disabled_pages')
    maximum_pages = max(1, int(os.getenv('PLT_MAX_OUTPUT_PAGES', '80')))
    units_per_inch = float(metrics['units_per_inch'])
    unit_to_pt = 72 / units_per_inch
    display = measure_display_bounds(document)
    display_metrics = dict(metrics)
    if display['min_x_pt'] < 0:
        display_metrics['min_x'] += display['min_x_pt'] / unit_to_pt
    if display['max_y_pt'] > metrics['height_mm'] * MM_TO_PT:
        display_metrics['max_y'] = metrics['min_y'] + display['max_y_pt'] / unit_to_pt

    if paper_size not in PAPER_SIZES_MM:
        raise ValueError(f'不支持的纸张类型: {paper_size}')
    if orientation not in {'portrait', 'landscape', 'auto'}:
        orientation = 'portrait'

    drawing_width_pt = display['max_x_pt'] - display['min_x_pt']
    drawing_height_pt = display['max_y_pt'] - display['min_y_pt']
    if disabled_pages is None and enabled_pages is not None and not enabled_pages:
        raise ValueError('至少保留一个输出页面')

    short_mm, long_mm = PAPER_SIZES_MM[paper_size]
    page_width_mm, page_height_mm = short_mm, long_mm
    if orientation == 'landscape' or (orientation == 'auto' and drawing_width_pt >= drawing_height_pt):
        page_width_mm, page_height_mm = long_mm, short_mm
    page_width_pt = page_width_mm * MM_TO_PT
    page_height_pt = page_height_mm * MM_TO_PT
    margin_pt = margin_mm * MM_TO_PT
    tile_width_pt = max(1, page_width_pt - margin_pt * 2)
    tile_height_pt = max(1, page_height_pt - margin_pt * 2)
    # Match the preview at exact tile boundaries after mm/pt roundoff.
    # One HPGL unit still exceeds this tolerance by several orders of magnitude.
    columns = max(1, math.ceil(drawing_width_pt / tile_width_pt - 1e-10))
    rows = max(1, math.ceil(drawing_height_pt / tile_height_pt - 1e-10))
    if 'preview_columns' in options or 'preview_rows' in options:
        if (options.get('preview_columns'), options.get('preview_rows')) != (columns, rows):
            raise ValueError('预览与实际分页不一致，请重新排版后再试')
    elif enabled_pages is not None or disabled_pages:
        # Legacy clients number selected/deleted tiles using the old preview.
        # Labels use server display points; unlabelled drawings use local mm.
        if display['text_bounds_pt']:
            columns = max(1, math.ceil(drawing_width_pt / tile_width_pt))
            rows = max(1, math.ceil(drawing_height_pt / tile_height_pt))
        else:
            columns = max(1, math.ceil(metrics['width_mm'] / max(1, page_width_mm - 2 * margin_mm)))
            rows = max(1, math.ceil(metrics['height_mm'] / max(1, page_height_mm - 2 * margin_mm)))
    tiled_page_count = columns * rows

    def tile_clip_rect(source_index, sheet_width_pt, sheet_height_pt):
        row, column = divmod(source_index, columns)
        cell_width_pt = tile_width_pt if drawing_width_pt else sheet_width_pt
        cell_height_pt = tile_height_pt if drawing_height_pt else sheet_height_pt
        clip_x = margin_pt + column * cell_width_pt
        clip_y = margin_pt + max(
            sheet_height_pt - (row + 1) * cell_height_pt,
            0,
        )
        clip_width = min(
            cell_width_pt,
            sheet_width_pt - column * cell_width_pt,
        )
        clip_height = min(
            cell_height_pt,
            sheet_height_pt - row * cell_height_pt,
        )
        if clip_width <= 0 or clip_height <= 0:
            return None
        return clip_x, clip_y, clip_width, clip_height

    if single_page:
        # Center a zero or sub-pen-width axis in one pen width. PDF readers can treat a
        # MediaBox with either dimension under one point as a 1 × 1 pt page.
        minimum_content_pt = 1 - 2 * margin_pt
        sheet_width_pt = max(drawing_width_pt, line_width_pt, minimum_content_pt)
        sheet_height_pt = max(drawing_height_pt, line_width_pt, minimum_content_pt)
        padding_x_pt = (sheet_width_pt - drawing_width_pt) / 2
        padding_y_pt = (sheet_height_pt - drawing_height_pt) / 2
        display_metrics['min_x'] -= padding_x_pt / unit_to_pt
        display_metrics['max_y'] += padding_y_pt / unit_to_pt
        single_page_width_pt = sheet_width_pt + margin_pt * 2
        single_page_height_pt = sheet_height_pt + margin_pt * 2
        if options.get('enforce_single_page_limit') and max(
            single_page_width_pt, single_page_height_pt,
        ) > PDF_MAX_PAGE_POINTS + 1e-7:
            raise ValueError('单页 PDF 单边最多 5080mm（含页边距），请改选 A0–A4 分页输出')
        excluded_clip_rects = None
        selected_tile_count = tiled_page_count
        if disabled_pages:
            disabled = {int(value) for value in disabled_pages}
            if any(index < 0 or index >= tiled_page_count for index in disabled):
                raise ValueError('disabled_pages 参数无效')
            selected_tile_count = tiled_page_count - len(disabled)
            if selected_tile_count <= 0:
                raise ValueError('至少保留一个输出页面')
            excluded_clip_rects = [
                rect
                for rect in (
                    tile_clip_rect(index, sheet_width_pt, sheet_height_pt)
                    for index in sorted(disabled)
                )
                if rect is not None
            ] or None
        layout = {
            'type': 'single',
            'paper_size': None,
            'orientation': 'portrait',
            'page_width_pt': single_page_width_pt,
            'page_height_pt': single_page_height_pt,
            'drawing_width_mm': metrics['width_mm'],
            'drawing_height_mm': metrics['height_mm'],
            'columns': 1,
            'rows': 1,
            'tiled_columns': columns,
            'tiled_rows': rows,
            'selected_tile_count': selected_tile_count,
            'page_count': 1,
            'margin_mm': margin_mm,
        }
        content = build_page_content(
            shapes,
            display_metrics,
            {'row': 0, 'column': 0, 'source_index': 0},
            single_page_width_pt,
            single_page_height_pt,
            sheet_width_pt,
            sheet_height_pt,
            sheet_width_pt,
            sheet_height_pt,
            line_width_pt,
            show_page_number,
            1,
            1,
            margin_pt=margin_pt,
            page_label='1-1',
            paper_label='SINGLE',
            excluded_clip_rects=excluded_clip_rects,
            show_tile_border=not (padding_x_pt or padding_y_pt),
        )
        embedded_layout = build_roundtrip_layout_metadata(
            rows=1,
            columns=1,
            page_slots=[0],
            margin_mm=margin_mm,
            metrics=metrics,
            complete_layout=excluded_clip_rects is None,
        )
        layout['embedded_layout'] = embedded_layout
        return build_pdf_document(
            [content],
            single_page_width_pt,
            single_page_height_pt,
            embedded_layout,
        ), layout

    # Keep source indices global when the client selects a batch on a large grid.
    if enabled_pages is None:
        selected = range(tiled_page_count)
        # 总网格可能超出 len(range) 的整数范围，分配页面前直接校验总页数。
        page_count = tiled_page_count
    else:
        enabled = {int(value) for value in enabled_pages}
        if 'preview_columns' in options and any(i < 0 or i >= tiled_page_count for i in enabled):
            raise ValueError('选中的页码超出预览范围，请重新排版')
        selected = sorted(i for i in enabled if 0 <= i < tiled_page_count)
        if not selected:
            raise ValueError('至少保留一个输出页面')
        page_count = len(selected)
    if page_count > maximum_pages:
        raise ValueError(f'输出页数超过限制，最多 {maximum_pages} 页')
    pages = [
        {'row': index // columns, 'column': index % columns, 'source_index': index}
        for index in selected
    ]
    layout = {
        'type': 'tiled',
        'paper_size': paper_size,
        'orientation': 'landscape' if page_width_mm > page_height_mm else 'portrait',
        'page_width_pt': page_width_pt,
        'page_height_pt': page_height_pt,
        'tile_width_pt': tile_width_pt,
        'tile_height_pt': tile_height_pt,
        'drawing_width_mm': metrics['width_mm'],
        'drawing_height_mm': metrics['height_mm'],
        'columns': columns,
        'rows': rows,
        'page_count': page_count,
        'margin_mm': margin_mm,
    }
    streams, has_labels = _tiled_streams(
        shapes, display_metrics, display, pages, layout, line_width_pt, show_page_number,
    )
    if (max(rows, columns) > MAX_GRID_SIZE
            or max(metrics['width_mm'], metrics['height_mm']) > max_roundtrip_drawing_dimension_mm()):
        # 长卷可按原尺寸打印，但回转还受原图尺寸和网格上限约束。
        layout['roundtrip_unavailable'] = True
        return _assemble_pdf(streams, has_labels, page_width_pt, page_height_pt), layout

    output_index_by_source = {
        page['source_index']: output_index
        for output_index, page in enumerate(pages)
    }
    embedded_layout = build_roundtrip_layout_metadata(
        rows=rows,
        columns=columns,
        page_slots=[
            output_index_by_source.get(source_index)
            for source_index in range(tiled_page_count)
        ],
        margin_mm=margin_mm,
        metrics=metrics,
        complete_layout=page_count == tiled_page_count,
    )
    layout['embedded_layout'] = embedded_layout
    return _assemble_pdf(streams, has_labels, page_width_pt, page_height_pt, embedded_layout), layout


def _tiled_streams(shapes, metrics, display, pages, layout, line_width_pt, show_page_number):
    # The projection-only image uses the whole-sheet writer without this module.
    from .pdf_direct_tiles import TileGrid

    width, height = layout['tile_width_pt'], layout['tile_height_pt']
    margin = layout['margin_mm'] * MM_TO_PT
    grid = TileGrid(pages, width, height, margin)
    for number, page in enumerate(pages, 1):
        row, col = page['row'], page['column']
        # Underlay the guides: a stroke or dot on a shared edge can be
        # visible on just this one sheet and must not be painted over.
        header = []
        _append_marks(header, layout['page_width_pt'], layout['page_height_pt'],
                      width, height, margin, number, len(pages), layout['paper_size'],
                      f'{row + 1}-{col + 1}', show_page_number)
        _begin_ink(header, width, height, margin, line_width_pt)
        grid.tiles[row, col].ink.write('\n'.join(header) + '\n')

    multipage = layout['columns'] > 1 or layout['rows'] > 1
    scale = 72 / metrics['units_per_inch']
    origin_x, origin_y = metrics['min_x'], metrics['max_y']
    labels = iter(display['text_bounds_pt'])
    for shape in shapes:
        kind = shape['type']
        if kind == 'text' and shape.get('text'):
            box = next(labels)
            if box is not None:
                grid.add_label(shape, (box[0] - display['min_x_pt'], display['max_y_pt'] - box[3],
                                       box[2] - display['min_x_pt'], display['max_y_pt'] - box[1]))
            continue
        if kind == 'path':
            points = shape['points']
        elif kind == 'circle':
            points = shape.get('clip_points') if multipage else None
            if not points:
                points = approximate_circle(shape['center'], shape['radius'], shape.get('steps', 48))
        else:
            continue
        grid.add_path(((p['x'] - origin_x) * scale, (origin_y - p['y']) * scale) for p in points)

    streams = []
    has_labels = False
    for page in pages:
        tile = grid.tiles[page['row'], page['column']]
        suffix = []
        for shape in tile.labels:
            anchor = shape['point']
            point = ((anchor['x'] - origin_x) * scale - tile.left,
                     tile.bottom - (origin_y - anchor['y']) * scale)
            _append_label(suffix, shape, point)
        has_labels |= bool(suffix)
        suffix.append('Q')
        streams.append(tile.finish('\n'.join(suffix)))
    return streams, has_labels


def build_roundtrip_layout_metadata(
    rows,
    columns,
    page_slots,
    margin_mm,
    metrics,
    complete_layout,
):
    return {
        'version': 1,
        'rows': rows,
        'columns': columns,
        'order': 'row',
        'page_slots': page_slots,
        'crop_margins_mm': {
            'top': float(margin_mm),
            'right': float(margin_mm),
            'bottom': float(margin_mm),
            'left': float(margin_mm),
        },
        'drawing_width_mm': float(metrics['width_mm']),
        'drawing_height_mm': float(metrics['height_mm']),
        'complete_layout': bool(complete_layout),
    }


def build_page_content(
    shapes,
    metrics,
    page,
    page_width_pt,
    page_height_pt,
    drawing_width_pt,
    drawing_height_pt,
    tile_width_pt,
    tile_height_pt,
    line_width_pt,
    show_page_number,
    page_number,
    page_count,
    margin_pt=0,
    page_label='1-1',
    paper_label='A4',
    excluded_clip_rects=None,
    show_guides=True,
    clip_geometry=True,
    show_tile_border=True,
):
    content = []
    # 整张与分页一样先画辅助标记，避免比例框和虚线边框覆盖原图裁线。
    _append_marks(content, page_width_pt, page_height_pt, tile_width_pt, tile_height_pt,
                  margin_pt, page_number, page_count, paper_label, page_label, show_page_number,
                  excluded_clip_rects, show_guides, show_tile_border)
    _begin_ink(content, tile_width_pt, tile_height_pt, margin_pt, line_width_pt, excluded_clip_rects)

    if excluded_clip_rects is not None:
        clip_min_x = margin_pt
        clip_min_y = margin_pt
        clip_max_x = margin_pt + drawing_width_pt
        clip_max_y = margin_pt + drawing_height_pt
    else:
        clip_min_x = margin_pt if margin_pt > 0 else 0
        clip_min_y = margin_pt if margin_pt > 0 else 0
        clip_max_x = clip_min_x + tile_width_pt
        clip_max_y = clip_min_y + tile_height_pt

    path_content = []
    circles = []
    text_shapes = []
    for shape in shapes:
        if shape['type'] == 'path' and len(shape.get('points', [])) > 1:
            points = [
                transform_point(
                    point,
                    metrics,
                    page,
                    drawing_width_pt,
                    drawing_height_pt,
                    tile_width_pt,
                    tile_height_pt,
                    margin_pt,
                )
                for point in shape['points']
            ]
            append_clipped_paths(
                path_content,
                points,
                clip_min_x,
                clip_min_y,
                clip_max_x,
                clip_max_y,
                clip_geometry=clip_geometry,
            )
        elif shape['type'] == 'circle':
            circles.append(shape)
        elif shape['type'] == 'text':
            text_shapes.append(shape)
    if path_content:
        content.extend(path_content)
        content.append('S')

    needs_tile_intersections = clip_geometry and (
        bool(excluded_clip_rects)
        or drawing_width_pt > tile_width_pt + 1e-6
        or drawing_height_pt > tile_height_pt + 1e-6
    )
    for shape in circles:
        circle_points = shape.get('clip_points') if needs_tile_intersections else None
        if not circle_points:
            circle_points = approximate_circle(shape['center'], shape['radius'], shape.get('steps', 48))
        points = [
            transform_point(
                point,
                metrics,
                page,
                drawing_width_pt,
                drawing_height_pt,
                tile_width_pt,
                tile_height_pt,
                margin_pt,
            )
            for point in circle_points
        ]
        circle_content = []
        append_clipped_paths(
            circle_content,
            points,
            clip_min_x,
            clip_min_y,
            clip_max_x,
            clip_max_y,
            clip_geometry=clip_geometry,
        )
        if circle_content:
            content.extend(circle_content)
            content.append('S')

    for shape in text_shapes:
        point = transform_point(shape['point'], metrics, page, drawing_width_pt, drawing_height_pt, tile_width_pt, tile_height_pt, margin_pt)
        _append_label(content, shape, point)

    content.append('Q')
    return '\n'.join(content)


def _begin_ink(content, tile_width_pt, tile_height_pt, margin_pt, line_width_pt,
               excluded_clip_rects=None):
    content.append('q')
    if excluded_clip_rects is not None:
        append_exclusion_clip(
            content,
            margin_pt,
            tile_width_pt,
            tile_height_pt,
            excluded_clip_rects,
        )
    elif margin_pt > 0 and tile_width_pt > 0 and tile_height_pt > 0:
        content.extend([
            f'{fmt(margin_pt)} {fmt(margin_pt)} {fmt(tile_width_pt)} {fmt(tile_height_pt)} re',
            'W',
            'n',
        ])
    content.extend([
        f'{fmt(line_width_pt)} w',
        '1 J',
        '1 j',
        '0 0 0 RG',
        '0 0 0 rg',
    ])


def _append_label(content, shape, point):
    text = utf16be_hex(shape.get('text', ''))
    if not text:
        return
    content.extend([
        '0 0 0 rg',
        'BT',
        f'/F1 {PLT_LABEL_FONT_SIZE_PT:g} Tf',
        _label_position(shape, fmt(point[0]), fmt(point[1])),
        f'<{text}> Tj',
        'ET',
    ])


def _append_marks(content, page_width_pt, page_height_pt, tile_width_pt, tile_height_pt,
                  margin_pt, page_number, page_count, paper_label, page_label, show_page_number,
                  excluded_clip_rects=None, show_guides=True, show_tile_border=True):
    if show_guides:
        if excluded_clip_rects is not None:
            content.append('q')
            append_exclusion_clip(
                content,
                margin_pt,
                tile_width_pt,
                tile_height_pt,
                excluded_clip_rects,
            )
        if show_tile_border:
            append_page_guide(content, margin_pt, tile_width_pt, tile_height_pt)
        if page_number == 1:
            append_scale_marker(content, page_width_pt, page_height_pt, margin_pt)
        if excluded_clip_rects is not None:
            content.append('Q')
    if show_page_number:
        append_text(content, page_label, 18, page_height_pt - 78, 48, color=(0.16, 0.24, 0.27))
        footer = f'{paper_label} 100% | {page_label} | {page_number}/{page_count} | plt-guide-v1'
        append_text(content, footer, 28, 12, 8, color=(0.16, 0.24, 0.27))


def append_exclusion_clip(
    content,
    margin_pt,
    drawing_width_pt,
    drawing_height_pt,
    excluded_clip_rects,
):
    content.append(
        f'{fmt(margin_pt)} {fmt(margin_pt)} '
        f'{fmt(drawing_width_pt)} {fmt(drawing_height_pt)} re'
    )
    for clip_x, clip_y, clip_width, clip_height in excluded_clip_rects:
        content.append(
            f'{fmt(clip_x)} {fmt(clip_y)} {fmt(clip_width)} {fmt(clip_height)} re'
        )
    content.extend(['W*', 'n'])


def append_clipped_paths(content, points, min_x, min_y, max_x, max_y, *, clip_geometry=True):
    if not clip_geometry:
        if len(points) > 1:
            content.append(f'{fmt(points[0][0])} {fmt(points[0][1])} m')
            content.extend(f'{fmt(point[0])} {fmt(point[1])} l' for point in points[1:])
            content.append('')
        return
    previous_end = None
    for start, end in zip(points, points[1:]):
        clipped = clip_segment(start, end, min_x, min_y, max_x, max_y)
        if not clipped:
            previous_end = None
            continue
        clipped_start, clipped_end = clipped
        if previous_end is None or not points_equal(previous_end, clipped_start):
            content.append(f'{fmt(clipped_start[0])} {fmt(clipped_start[1])} m')
        content.append(f'{fmt(clipped_end[0])} {fmt(clipped_end[1])} l')
        previous_end = clipped_end
    if previous_end is not None:
        content.append('')


def clip_segment(start, end, min_x, min_y, max_x, max_y):
    # Roundoff can place a whole edge just outside its final tile. Snap
    # only outward drift smaller than a millionth of a PDF point.
    x1, y1 = start
    x2, y2 = end
    if min_x - 1e-6 < x1 < min_x or max_x < x1 < max_x + 1e-6:
        x1 = min(max(x1, min_x), max_x)
    if min_x - 1e-6 < x2 < min_x or max_x < x2 < max_x + 1e-6:
        x2 = min(max(x2, min_x), max_x)
    if min_y - 1e-6 < y1 < min_y or max_y < y1 < max_y + 1e-6:
        y1 = min(max(y1, min_y), max_y)
    if min_y - 1e-6 < y2 < min_y or max_y < y2 < max_y + 1e-6:
        y2 = min(max(y2, min_y), max_y)
    dx = x2 - x1
    dy = y2 - y1
    lower = 0.0
    upper = 1.0
    for direction, distance in (
        (-dx, x1 - min_x),
        (dx, max_x - x1),
        (-dy, y1 - min_y),
        (dy, max_y - y1),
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
    return (
        (x1 + lower * dx, y1 + lower * dy),
        (x1 + upper * dx, y1 + upper * dy),
    )


def point_in_rect(point, min_x, min_y, max_x, max_y):
    return min_x <= point[0] <= max_x and min_y <= point[1] <= max_y


def points_equal(first, second):
    return abs(first[0] - second[0]) < 1e-7 and abs(first[1] - second[1]) < 1e-7


def transform_point(point, metrics, page, drawing_width_pt, drawing_height_pt, tile_width_pt, tile_height_pt, margin_pt):
    scale = MM_TO_PT / 25.4
    x_pt = (point['x'] - metrics['min_x']) / metrics['units_per_inch'] * 72
    y_top_pt = (metrics['max_y'] - point['y']) / metrics['units_per_inch'] * 72
    if tile_width_pt == drawing_width_pt and tile_height_pt == drawing_height_pt:
        return margin_pt + x_pt, margin_pt + drawing_height_pt - y_top_pt
    return (
        margin_pt + x_pt - page['column'] * tile_width_pt,
        margin_pt + tile_height_pt + page['row'] * tile_height_pt - y_top_pt,
    )


def approximate_circle(center, radius, steps):
    return [
        {
            'x': center['x'] + math.cos(math.pi * 2 * index / steps) * radius,
            'y': center['y'] + math.sin(math.pi * 2 * index / steps) * radius,
        }
        for index in range(steps + 1)
    ]


def append_page_guide(content, margin_pt, tile_width_pt, tile_height_pt):
    if margin_pt <= 0 or tile_width_pt <= 0 or tile_height_pt <= 0:
        return
    content.extend([
        'q',
        '0 0.55 0.55 RG',
        '0.7 w',
        '0 J',
        '0 j',
        '[3 3] 0 d',
        f'{fmt(margin_pt)} {fmt(margin_pt)} {fmt(tile_width_pt)} {fmt(tile_height_pt)} re',
        'S',
        'Q',
    ])


def append_scale_marker(content, page_width_pt, page_height_pt, margin_pt):
    marker_size = 50 * MM_TO_PT
    x = max(12, page_width_pt - max(margin_pt, 12) - marker_size - 12)
    top_y = max(marker_size + 36, page_height_pt - max(margin_pt * 0.55, 18))
    bottom_y = top_y - marker_size
    content.extend([
        'q',
        '1 0 0 RG',
        '1 w',
        f'{fmt(x)} {fmt(bottom_y)} {fmt(marker_size)} {fmt(marker_size)} re',
        'S',
        'Q',
    ])
    text_x = x + marker_size / 2 - 31
    append_text(content, '5 cm / 50 mm', text_x, bottom_y - 18, 10, color=(1, 0, 0))


def append_text(content, text, x, y, font_size, color=(0, 0, 0)):
    encoded_text = pdf_ascii_hex(text)
    if not encoded_text:
        return
    content.extend([
        'q',
        f'{fmt(color[0])} {fmt(color[1])} {fmt(color[2])} rg',
        'BT',
        f'/F2 {fmt(font_size)} Tf',
        f'1 0 0 1 {fmt(x)} {fmt(y)} Tm',
        f'<{encoded_text}> Tj',
        'ET',
        'Q',
    ])


def build_pdf_document(page_contents, page_width_pt, page_height_pt, layout_metadata=None):
    streams = ((zlib.compress(content.encode('utf-8'), level=9),) for content in page_contents)
    has_labels = any('/F1 ' in content for content in page_contents)
    return _assemble_pdf(streams, has_labels, page_width_pt, page_height_pt, layout_metadata)


def _assemble_pdf(streams, has_labels, page_width_pt, page_height_pt, layout_metadata=None):
    objects = [None]
    text_shape_font = None
    if has_labels:
        # STSong-Light CID descriptor values from ReportLab pdfbase/_cidfontdata.py.
        descriptor = add_object(
            objects,
            '<< /Type /FontDescriptor /Ascent 752 /CapHeight 737 /Descent -271 '
            '/Flags 6 /FontBBox [-25 -254 1000 880] /FontName /STSongStd-Light '
            '/ItalicAngle 0 /Leading 148 /MaxWidth 1000 /MissingWidth 500 '
            '/StemH 91 /StemV 58 /XHeight 553 >>',
        )
        cid_font = add_object(
            objects,
            '<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light '
            f'/FontDescriptor {descriptor} 0 R '
            '/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 2 >> /DW 1000 >>',
        )
        text_shape_font = add_object(
            objects,
            f'<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light '
            f'/Encoding /UniGB-UCS2-H /DescendantFonts [{cid_font} 0 R] >>',
        )
    auxiliary_font = add_object(
        objects,
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
    )
    font_resources = f'/F2 {auxiliary_font} 0 R'
    if text_shape_font:
        font_resources += f' /F1 {text_shape_font} 0 R'
    pages_object = add_object(objects, '')
    page_objects = []
    for compressed in streams:
        content_object = add_object(objects, _stream_object(compressed))
        page_object = add_object(
            objects,
            f'<< /Type /Page /Parent {pages_object} 0 R '
            f'/MediaBox [0 0 {fmt(page_width_pt)} {fmt(page_height_pt)}] '
            f'/Resources << /Font << {font_resources} >> >> '
            f'/Contents {content_object} 0 R >>',
        )
        page_objects.append(page_object)
    objects[pages_object] = (
        f'<< /Type /Pages /Kids [{" ".join(f"{item} 0 R" for item in page_objects)}] '
        f'/Count {len(page_objects)} >>'
    )
    catalog = add_object(objects, f'<< /Type /Catalog /Pages {pages_object} 0 R >>')
    info = None
    if layout_metadata:
        subject = encode_pdf_layout_metadata(layout_metadata)
        info = add_object(
            objects,
            '<< /Producer (Fengrenjiyi PLT Converter) '
            '/Creator (Fengrenjiyi) '
            f'/Subject ({escape_pdf_string(subject)}) >>',
        )
    return build_pdf(objects, catalog, info)


def _stream_object(blocks):
    return (
        f'<< /Length {sum(map(len, blocks))} /Filter /FlateDecode >>\nstream\n'.encode('ascii'),
        *blocks,
        b'\nendstream',
    )


def add_object(objects, content):
    objects.append(content)
    return len(objects) - 1


def build_pdf(objects, catalog, info=None):
    chunks = [b'%PDF-1.4\n']
    offsets = [0]
    offset = len(chunks[0])
    for index in range(1, len(objects)):
        content = objects[index]
        # Keep compressed stream payloads as references until the final join.
        if isinstance(content, str):
            content = content.encode('utf-8')
        parts = content if isinstance(content, tuple) else (content,)
        body = (f'{index} 0 obj\n'.encode('ascii'), *parts, b'\nendobj\n')
        offsets.append(offset)
        chunks.extend(body)
        offset += sum(map(len, body))
    xref_offset = offset
    xref = f'xref\n0 {len(objects)}\n0000000000 65535 f \n'
    xref += ''.join(f'{item:010d} 00000 n \n' for item in offsets[1:])
    info_reference = f' /Info {info} 0 R' if info else ''
    trailer = (
        f'trailer\n<< /Size {len(objects)} /Root {catalog} 0 R{info_reference} >>\n'
        f'startxref\n{xref_offset}\n%%EOF\n'
    )
    return b''.join(chunks + [xref.encode('ascii'), trailer.encode('ascii')])


def utf16be_hex(text):
    return str(text).encode('utf-16-be').hex().upper()


def pdf_ascii_hex(text):
    return str(text).encode('latin-1', errors='replace').hex().upper()


def escape_pdf_string(text):
    return str(text).replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def fmt(value):
    return f'{float(value):.3f}'


def projection_source_bounds_mm(document):
    """Map the cropped projection PDF origin back to native PLT/layout mm.

    This is an offset, never a fabric size. Layout PLT uses x right/y negative
    down; an uninked cloth margin cannot be inferred from an HPGL path bbox.
    Include the same text ink / degenerate-axis expansion as the PDF renderer.
    """
    metrics = document['metrics']
    display = measure_display_bounds(document)
    bounds = [display['min_x_pt'], display['min_y_pt'], display['max_x_pt'], display['max_y_pt']]
    minimum = 0.265 * MM_TO_PT
    for axis in (0, 1):
        if bounds[axis+2] - bounds[axis] < minimum:
            center = (bounds[axis+2] + bounds[axis])/2
            bounds[axis], bounds[axis+2] = center-minimum/2, center+minimum/2
    units = metrics['units_per_inch']/25.4
    return {'x': metrics['min_x']/units + bounds[0]/MM_TO_PT,
            'y': -(metrics['min_y']/units + bounds[3]/MM_TO_PT),
            'w': (bounds[2]-bounds[0])/MM_TO_PT, 'h': (bounds[3]-bounds[1])/MM_TO_PT}


def render_projection_pdf(document):
    """Projection-only 1:1 single sheet: no print guides or roundtrip metadata."""
    metrics = document['metrics']
    display = measure_display_bounds(document)
    bounds = [display['min_x_pt'], display['min_y_pt'], display['max_x_pt'], display['max_y_pt']]
    line_width_pt = 0.265 * MM_TO_PT
    # A horizontal/vertical path or a label anchor may have a zero geometry
    # extent. Give only that axis a visible stroke-sized canvas, never rescale.
    for axis in (0, 1):
        if bounds[axis + 2] - bounds[axis] < line_width_pt:
            center = (bounds[axis + 2] + bounds[axis]) / 2
            bounds[axis], bounds[axis + 2] = center - line_width_pt / 2, center + line_width_pt / 2
    width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    maximum_mm = max(100, float(os.getenv('PLT_MAX_DIMENSION_MM', '10000')))
    if any(not math.isfinite(value) or value <= 0 for value in (width, height)):
        raise ValueError('PLT 投影页面尺寸无效')
    if max(width, height) / MM_TO_PT > maximum_mm:
        raise ValueError(f'PLT 投影单边尺寸超过 {maximum_mm:g}mm 限制')
    unit_to_pt = 72 / float(metrics['units_per_inch'])
    display_metrics = dict(metrics, min_x=metrics['min_x'] + bounds[0] / unit_to_pt,
                           max_y=metrics['min_y'] + bounds[3] / unit_to_pt)
    content = build_page_content(document['shapes'], display_metrics,
        {'row': 0, 'column': 0, 'source_index': 0}, width, height,
        # All shapes already fit this complete sheet. A second exact-boundary
        # geometry clip can drop whole edges due to unit-conversion roundoff.
        width, height, width, height, line_width_pt, False, 1, 1,
        show_guides=False, clip_geometry=False)
    return build_pdf_document([content], width, height)
