"""Repaginate known patterns or place uncertain source pages directly at 1:1."""

import logging

from .pdf_cover_filter import detect_leading_cover_pages
from .pdf_dash_geometry import PdfDashError
from .pdf_plot_text import TextOutlineLimit
from .pdf_layout_optimizer import optimize_pdf_layout
from .pdf_renderer import render_pdf
from .pdf_to_plt import (MAX_PDF_PAGES, GeneratedPltCapacityLimit, PdfNativeClipError,
                         convert_pdf_to_plt, load_fitz, open_pdf_document)
from .plt_conversion_parser import parse_conversion_plt


SUPPORTED_PAPER_SIZES = {'A0', 'A1', 'A2', 'A3', 'A4'}
SINGLE_PAGE_PAPER_SIZE = 'SINGLE'

logger = logging.getLogger(__name__)


def pdf_page_count(source):
    if not source:
        raise ValueError('PDF 文件为空')
    fitz = load_fitz()
    document = open_pdf_document(source, fitz)
    try:
        page_count = int(document.page_count)
        if page_count == 0:
            raise ValueError('PDF 没有可用页面')
        if page_count > MAX_PDF_PAGES:
            raise ValueError(f'PDF 页数过多，最多支持 {MAX_PDF_PAGES} 页')
        format_errors = (ValueError, fitz.FileDataError) + tuple(
            error_type for name in ('FzErrorArgument', 'FzErrorFormat', 'FzErrorSyntax')
            if (error_type := getattr(getattr(fitz, 'mupdf', None), name, None)) is not None
        )
        for index in range(page_count):
            try:
                document.load_page(index)
            except format_errors as error:
                raise ValueError(f'第 {index + 1} 页无法读取，请检查 PDF 是否完整') from error
        return page_count
    finally:
        document.close()


def _original_pages_suggestion(page_count):
    return {
        'confidence': 'high' if page_count == 1 else 'low',
        'source': 'source_page' if page_count == 1 else 'pagewise',
        'skipped_page_indexes': [],
    }


def _skipped_cover_page_indexes(document, fitz):
    """Best-effort verified cover detection; errors leave the page selected."""
    try:
        return detect_leading_cover_pages(document, fitz)
    except Exception as error:
        logger.warning('leading cover detection failed: %r', error)
        return []


def _has_source_images(document, skipped_page_indexes, fitz):
    """Detect drawn photos/scans, excluding unused resources and hidden layers."""
    for index, page in enumerate(document):
        if index in skipped_page_indexes:
            continue
        width, height = page.rect.width, page.rect.height
        if page.rotation in (90, 270):
            width, height = height, width
        bounds = fitz.Rect(0, 0, width, height)
        if any(kind == 'fill-image' and fitz.Rect(box).intersects(bounds)
               for kind, box in page.get_bboxlog()):
            return True
    return False


def automatic_layout_suggestion(source, source_page_count=None, metadata_mode=None, *, allow_pagewise_fallback=False):
    from .pdf_registered_layout import registered_suggestion
    from .pdf_shared_layout import registered_conversion_layout
    from .pdf_to_plt import read_pdf_layout_metadata_from_document, validate_pdf_complexity

    fitz = load_fitz()
    with open_pdf_document(source, fitz) as document:
        page_count = int(document.page_count)
        if page_count == 0:
            raise ValueError('PDF 没有可用页面')
        if page_count > MAX_PDF_PAGES:
            raise ValueError(f'PDF 页数过多，最多支持 {MAX_PDF_PAGES} 页')
        if source_page_count is not None and source_page_count != page_count:
            raise ValueError('PDF 实际页数与预检结果不一致，请重新选择文件')
        embedded_layout = (read_pdf_layout_metadata_from_document(document)
                           if metadata_mode == 'original' else None)
        original_layout = embedded_layout and embedded_layout.get('complete_layout')

        # A registered assembly map proves that its calibration page can be
        # excluded and its remaining tiles carry only vector geometry.
        if not original_layout and page_count >= 5:
            reference = registered_suggestion(document, list(range(page_count)), fitz)
            if reference is not None:
                return {**registered_conversion_layout(document, reference), 'skipped_page_indexes': [0]}

        skipped_page_indexes = (
            _skipped_cover_page_indexes(document, fitz)
            if page_count > 1 and not original_layout else []
        )
        if _has_source_images(document, skipped_page_indexes, fitz):
            # The PLT intermediate cannot reproduce bitmap graphics mixed with
            # PDF drawings and text. Keep the original visible page streams.
            if page_count > 1 and not allow_pagewise_fallback:
                raise ValueError('原 PDF 含图片，无法可靠自动拼版，请更新小程序后逐页转换')
            validate_pdf_complexity(document)
            return _original_pages_suggestion(page_count)

    if original_layout:
        return optimize_pdf_layout(source, metadata_mode=metadata_mode)
    if page_count == 1:
        return {
            'confidence': 'high',
            'rows': 1,
            'columns': 1,
            'order': 'row',
            'page_slots': [0],
            'crop_margins_mm': {'top': 0, 'right': 0, 'bottom': 0, 'left': 0},
            'output_rotation': 0,
            'source': 'single_page',
        }
    page_indexes = (
        [index for index in range(page_count) if index not in skipped_page_indexes]
        if skipped_page_indexes else None
    )
    suggestion = optimize_pdf_layout(
        source,
        metadata_mode=metadata_mode,
        page_indexes=page_indexes, exact_clips=True,
        **({'shared_layout': True} if allow_pagewise_fallback else {}),
    )
    suggestion['skipped_page_indexes'] = skipped_page_indexes
    if suggestion.get('confidence') not in {'high', 'medium'}:
        if allow_pagewise_fallback and suggestion.get('confidence') == 'low':
            # The rejected grid and cover guesses must not leak into output.
            return _original_pages_suggestion(page_count)
        reason = suggestion.get('reason') or '接缝证据不足'
        raise ValueError(
            f'无法可靠识别原 PDF 的页面拼版：{reason}。'
            '请改用“PDF 转 PLT”工作台手动调整后再转换。'
        )
    return suggestion


def source_conversion_options(suggestion):
    crop = suggestion.get('crop_margins_mm') or {}
    page_slots = list(suggestion.get('page_slots') or [])
    enabled_pages = [int(index) for index in page_slots if index is not None]
    return {
        'units_per_inch': 1016,
        'rows': int(suggestion['rows']),
        'columns': int(suggestion['columns']),
        'order': suggestion.get('order', 'row'),
        'page_slots': page_slots,
        'enabled_pages': enabled_pages,
        'crop_left_mm': float(crop.get('left', 0)),
        'crop_right_mm': float(crop.get('right', 0)),
        'crop_top_mm': float(crop.get('top', 0)),
        'crop_bottom_mm': float(crop.get('bottom', 0)),
        'output_rotation': int(suggestion.get('output_rotation', 0)),
        'preserve_outer_edges': suggestion.get('preserve_outer_edges', False),
        **({'page_crop_margins_mm': suggestion['page_crop_margins_mm']}
           if suggestion.get('page_crop_margins_mm') else {}),
        **({'fit_cropped_cells': True} if suggestion.get('fit_cropped_cells') else {}),
        'line_width_mm': 0.265,
    }


def target_conversion_options(paper_size):
    normalized_paper_size = str(paper_size or '').upper()
    single_page = normalized_paper_size == SINGLE_PAGE_PAPER_SIZE
    if not single_page and normalized_paper_size not in SUPPORTED_PAPER_SIZES:
        raise ValueError('目标纸张只支持整张单页或 A0、A1、A2、A3、A4')
    return {
        'units_per_inch': 1016,
        # A0 is used only by the shared renderer's tile math. SINGLE always
        # sizes the actual PDF page from the complete drawing, not from A0.
        'paper_size': 'A0' if single_page else normalized_paper_size,
        'orientation': 'auto',
        'margin_mm': 10,
        'line_width_mm': 0.265,
        'single_page_output': single_page,
        'enforce_single_page_limit': single_page,
        'show_page_number': not single_page,
    }


def convert_pdf_to_pdf(source, options=None):
    options = options or {}
    target_options = target_conversion_options(options.get('paper_size'))
    source_page_count = int(options.get('source_page_count') or pdf_page_count(source))
    if source_page_count < 1 or source_page_count > MAX_PDF_PAGES:
        raise ValueError(f'PDF 页数必须在 1 到 {MAX_PDF_PAGES} 页之间')
    from .pdf_to_plt import read_pdf_layout_metadata, validate_metadata_mode
    metadata = read_pdf_layout_metadata(source)
    metadata_mode = validate_metadata_mode(options.get('metadata_mode'), metadata)
    pagewise_allowed = options.get('allow_pagewise_fallback') is True
    analysis_source = source
    if pagewise_allowed:
        from .pdf_pagewise_layout import physical_page_coordinates
        from .pdf_pagewise_render import PdfLayerImageLoss
        try:
            analysis_source = physical_page_coordinates(source, verify_layer_images=True)
        except PdfLayerImageLoss:
            # Infer neither cuts nor placement from a damaged analysis copy.
            from .pdf_to_plt import validate_pdf_complexity
            with open_pdf_document(source, load_fitz()) as original:
                if original.page_count != source_page_count:
                    raise ValueError('PDF 实际页数与预检结果不一致，请重新选择文件')
                validate_pdf_complexity(original)
            return _render_original_pages(source, options, target_options, source_page_count,
                                          _original_pages_suggestion(source_page_count))
    suggestion = automatic_layout_suggestion(
        analysis_source, source_page_count, metadata_mode, allow_pagewise_fallback=pagewise_allowed)
    if suggestion.get('source') in {'source_page', 'pagewise'}:
        return _render_original_pages(source, options, target_options, source_page_count, suggestion)

    source_options = {**source_conversion_options(suggestion), 'metadata_mode': metadata_mode}
    if pagewise_allowed and suggestion.get('source') == 'numbered_pattern_seams':
        source_options['simple_mode'] = True
    try:
        plt, source_layout = convert_pdf_to_plt(
            # Preserve the paper tool's native image fallback while using
            # the same physical vector paths as the standalone PLT tool.
            analysis_source, source_options, respect_pdf_clips=True, physical_vector_paths=True,
            **({'merge_over_limit': True} if pagewise_allowed else {}),
        )
    except (PdfNativeClipError, GeneratedPltCapacityLimit, PdfDashError, TextOutlineLimit) as error:
        if not pagewise_allowed and (source_page_count > 1 or not isinstance(error, PdfNativeClipError)):
            raise
        # Copy the native artwork and clipping through PDF Forms. Keeping
        # every source page avoids applying a grid built on incomplete lines.
        return _render_original_pages(
            source, options, target_options, source_page_count, _original_pages_suggestion(source_page_count),
        )
    drawing = parse_conversion_plt(plt, 1016)
    pdf, target_layout = render_pdf(drawing, target_options)
    result = {
        'paper_size': str(options.get('paper_size') or '').upper(),
        'source_page_count': source_page_count,
        'output_page_count': int(target_layout.get('page_count', 0)),
        'source_layout': source_layout,
        'target_layout': target_layout,
        'layout_source': suggestion.get('source'),
        'layout_confidence': suggestion.get('confidence'),
        'skipped_page_indexes': list(suggestion.get('skipped_page_indexes') or []),
    }
    if target_layout.get('page_width_pt') and target_layout.get('page_height_pt'):
        result['output_width_mm'] = round(target_layout['page_width_pt'] * 25.4 / 72, 2)
        result['output_height_mm'] = round(target_layout['page_height_pt'] * 25.4 / 72, 2)
    return pdf, result


def _render_original_pages(source, options, target, source_page_count, suggestion):
    from .pdf_pagewise_layout import pagewise_sheets, split_sheet_positions
    from .pdf_pagewise_render import render_pagewise_pdf, scale_marker_axis
    from .pdf_renderer import MM_TO_PT

    single_source = suggestion['source'] == 'source_page'
    add_single_margin = single_source and target['single_page_output']
    # Multi-page fallback always includes covers and intentional blanks.
    sheets = pagewise_sheets(source, target, add_single_margin=add_single_margin)
    marker_axis = scale_marker_axis(*sheets[0][-2:]) if add_single_margin else None
    positions = split_sheet_positions(sheets)
    pdf = render_pagewise_pdf(source, sheets, marker_axis=marker_axis, split_positions=positions)
    target_layout = {'type': 'single' if add_single_margin else 'pagewise', 'page_count': len(sheets)}
    result = {
        'paper_size': str(options.get('paper_size') or '').upper(),
        'source_page_count': source_page_count,
        'output_page_count': len(sheets),
        'source_layout': {'page_count': source_page_count, 'selected_count': source_page_count},
        'target_layout': target_layout,
        'layout_source': suggestion['source'],
        'layout_confidence': suggestion['confidence'],
        'skipped_page_indexes': [],
    }
    if positions:
        result['has_split_guides'] = True
    if not single_source:
        result['layout_fallback'] = 'pagewise'
    if add_single_margin:
        width_pt, height_pt = sheets[0][-2:]
        target_layout.update(page_width_pt=width_pt, page_height_pt=height_pt,
                             margin_mm=target['margin_mm'], scale_marker_mm=50 if marker_axis else 0)
        result['output_width_mm'] = round(width_pt / MM_TO_PT, 2)
        result['output_height_mm'] = round(height_pt / MM_TO_PT, 2)
    return pdf, result
