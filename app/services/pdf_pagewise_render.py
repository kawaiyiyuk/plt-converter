"""Copy a source PDF to planned sheets at its original physical scale."""

import math

import pymupdf

from .pdf_renderer import MM_TO_PT
from .pdf_to_plt import open_pdf_document


_SCALE_MARKER_PT = 50 * MM_TO_PT


class PdfLayerImageLoss(ValueError):
    """Visible images were lost while preparing a layered PDF."""


def render_pagewise_pdf(source, sheets, *, marker_axis=None, split_positions=None):
    """Render one display-space source crop per output sheet, in plan order."""
    sheets = list(sheets)
    if not sheets:
        raise ValueError('PDF 没有可转换的可见内容')
    with open_pdf_document(source, pymupdf) as original:
        indexes = list(dict.fromkeys(index for index, *_ in sheets))
        if any(index < 0 or index >= original.page_count for index in indexes):
            raise ValueError('PDF 逐页转换包含无效页码')
        has_layers = _has_optional_layers(original)
        copy_native_layer = has_layers and _has_single_visible_image_layer(original)
        flatten = has_layers and not copy_native_layer
        remapped = _prepare_source_pages(original, indexes, flatten=flatten)
        sheets = [(remapped[index], *dimensions) for index, *dimensions in sheets]
        if flatten:
            # A page Form alone does not carry the document's default layer
            # settings. Redraw those pages as PDF with their visible layers.
            with open_pdf_document(original.convert_to_pdf(), pymupdf) as visible:
                check_flattened_images(original, visible)
                return _render_sheets(visible, sheets, marker_axis, split_positions=split_positions)
        return _render_sheets(original, sheets, marker_axis, copy_native_layer=copy_native_layer,
                              split_positions=split_positions)


def _has_optional_layers(document):
    return document.xref_get_key(document.pdf_catalog(), 'OCProperties')[0] in {'dict', 'xref'}


def _has_single_visible_image_layer(document):
    # The PDF redraw device can omit soft masks. Allow a native copy for a
    # single image page with one always-on layer and no alternate settings.
    if document.page_count != 1:
        return False
    catalog = document.pdf_catalog()
    layers = document.get_ocgs()
    if len(layers) != 1 or document.get_layer().get('on') != list(layers):
        return False
    if document.get_layers() or document.xref_get_key(catalog, 'OCProperties/D/AS')[0] != 'null':
        return False
    page = document[0]
    if document.xref_get_key(page.xref, 'Group/S') != ('name', '/Transparency'):
        return False
    if not any(image[1] for image in page.get_images()):
        return False
    pdf = pymupdf._as_pdf_document(document)
    mupdf = pymupdf.mupdf
    group = mupdf.pdf_load_object(pdf, next(iter(layers)))
    resources = mupdf.PdfResourceStack()
    return all(not mupdf.pdf_is_ocg_hidden(pdf, resources, usage, group)
               for usage in ('View', 'Print', 'Export'))


def check_flattened_images(original, visible):
    for source_page, drawn_page in zip(original, visible, strict=True):
        if any(image[1] for image in source_page.get_images()) and (
                len(drawn_page.get_image_info()) < len(source_page.get_image_info())):
            raise PdfLayerImageLoss('图纸的透明图片无法完整保留，请查看原 PDF 并按实际大小打印。')


def _copy_pdf_key(original, output, source_xref, output_xref, key):
    # Use the same graft map as show_pdf_page so layer references keep their identity.
    mupdf = pymupdf.mupdf
    source_object = mupdf.pdf_load_object(pymupdf._as_pdf_document(original), source_xref)
    output_object = mupdf.pdf_load_object(pymupdf._as_pdf_document(output), output_xref)
    graft_map = output.Graftmaps[original._graft_id].this
    value = mupdf.pdf_graft_mapped_object(graft_map, mupdf.pdf_dict_gets(source_object, key))
    mupdf.pdf_dict_puts(output_object, key, value)
    return value


def _render_sheets(original, sheets, marker_axis, *, copy_native_layer=False, split_positions=None):
    split_positions = split_positions or {}
    with pymupdf.open() as output:
        source_pages = {}
        has_ink = False
        for ordinal, (index, bounds, left, top, width_pt, height_pt) in enumerate(sheets):
            if any(not math.isfinite(value) for value in (*bounds, left, top, width_pt, height_pt)):
                raise ValueError('PDF 逐页转换纸张尺寸无效')
            if width_pt <= 0 or height_pt <= 0:
                raise ValueError('PDF 逐页转换纸张尺寸无效')
            if index not in source_pages:
                source_pages[index] = _read_source_geometry(original, index)
            source_page, display, rotation, to_unrotated = source_pages[index]
            page = output.new_page(width=width_pt, height=height_pt)
            requested = pymupdf.Rect(bounds)
            offset = (left - requested.x0, top - requested.y0)
            shift = (*offset, *offset)
            destination = ((requested & display) + shift) & page.rect
            if destination.is_empty:
                raise ValueError('PDF 逐页转换裁框无效')
            if source_page.get_contents():
                clip = (destination - shift) * to_unrotated
                if not has_ink:
                    has_ink = _has_visible_content(source_page, clip)
                page.show_pdf_page(destination, original, index, clip=clip, rotate=-rotation)
                if copy_native_layer:
                    # A page Form does not carry the source page transparency group.
                    _copy_pdf_key(original, output, source_page.xref, page.xref, 'Group')
            if ordinal in split_positions:
                _draw_split_guides(page, destination, split_positions[ordinal])
        if not has_ink:
            raise ValueError('PDF 没有可转换的可见内容')
        if copy_native_layer:
            layers = _copy_pdf_key(original, output, original.pdf_catalog(), output.pdf_catalog(), 'OCProperties')
            mupdf = pymupdf.mupdf
            default = mupdf.pdf_dict_gets(layers, 'D')
            # Keep conditional ink in its original state without exposing layer controls.
            mupdf.pdf_dict_dels(default, 'Order')
            mupdf.pdf_dict_puts(default, 'Locked', mupdf.pdf_dict_gets(layers, 'OCGs'))
        if marker_axis:
            _draw_scale_marker(output[0], marker_axis)
        # Clear unused entries in shared source resource dictionaries.
        return output.tobytes(garbage=4, deflate=True, clean=True)


def _draw_split_guides(page, artwork, position):
    # The dashed stroke sits entirely on the blank side of each shared cut.
    # Extend it along the paper so the cut stays visible on tiny final tiles.
    inset = 8 * MM_TO_PT
    offset = 0.5
    width, height = page.rect.width, page.rect.height
    guides = page.new_shape()
    if position.column > 1:
        x = artwork.x0 - offset
        guides.draw_line((x, inset), (x, height - inset))
    if position.column < position.columns:
        x = artwork.x1 + offset
        guides.draw_line((x, inset), (x, height - inset))
    if position.row > 1:
        y = artwork.y0 - offset
        guides.draw_line((inset, y), (width - inset, y))
    if position.row < position.rows:
        y = artwork.y1 + offset
        guides.draw_line((inset, y), (width - inset, y))
    color = (0, 0.45, 0.45)
    guides.finish(color=color, width=0.8, dashes='[5 4] 0', closePath=False)
    guides.commit()

    # Only a split axis guarantees a 10 mm margin for the label and ruler.
    horizontal = position.rows > 1
    start = 12 * MM_TO_PT
    origin = (start, 23) if horizontal else (19, height - start)
    label = (f'P{position.source_page}  R{position.row}/{position.rows}  '
             f'C{position.column}/{position.columns}  100%')
    page.insert_text(origin, label, fontsize=9, color=color, rotate=0 if horizontal else 90)
    if position.row == position.column == 1:
        half_ruler = _SCALE_MARKER_PT / 2
        center = width - start - half_ruler if horizontal else start + half_ruler
        _draw_scale_marker(page, 'horizontal' if horizontal else 'vertical', center=center)


def scale_marker_axis(width, height):
    # Keep the full marker, including its line ends, inside the margin.
    if width >= _SCALE_MARKER_PT + 8:
        return 'horizontal'
    if height >= _SCALE_MARKER_PT + 8:
        return 'vertical'
    return None


def _draw_scale_marker(page, axis, *, center=None):
    horizontal = axis == 'horizontal'
    length = page.rect.width if horizontal else page.rect.height
    centered = center is None
    center = length / 2 if centered else center
    start, end = center - _SCALE_MARKER_PT / 2, center + _SCALE_MARKER_PT / 2
    color = (1, 0, 0)

    def point(along, across):
        return (along, across) if horizontal else (across, along)

    marker = page.new_shape()
    marker.draw_line(point(start, 18), point(end, 18))
    for at in (start, end):
        marker.draw_line(point(at, 15), point(at, 21))
    marker.finish(color=color, width=1, closePath=centered)
    marker.commit()
    label = '5 cm / 50 mm'
    label_width = pymupdf.get_text_length(label, fontsize=8)
    if centered:
        origin = (center - label_width / 2, 11) if horizontal else (11, center + label_width / 2)
    else:
        origin = (start - label_width - 8, 21) if horizontal else (17, end + label_width + 8)
    page.insert_text(origin, label, fontsize=8, color=color, rotate=0 if horizontal else 90)


def _prepare_source_pages(original, indexes, *, flatten):
    hidden_flags = (pymupdf.PDF_ANNOT_IS_INVISIBLE | pymupdf.PDF_ANNOT_IS_HIDDEN
                    | pymupdf.PDF_ANNOT_IS_NO_VIEW)
    ink = [
        [annot.xref for annot in original[index].annots(types=(pymupdf.PDF_ANNOT_INK,))
         if annot.flags & pymupdf.PDF_ANNOT_IS_PRINT and not annot.flags & hidden_flags
         and _annotation_layer_visible(original, annot.xref)]
        for index in indexes
    ]
    can_bake = any(ink) and hasattr(original, 'bake')
    if not flatten and not can_bake:
        return {index: index for index in indexes}
    if indexes != list(range(original.page_count)):
        original.select(indexes)
    for page, annotation_xrefs in zip(original, ink, strict=True):
        references = ' '.join(f'{xref} 0 R' for xref in annotation_xrefs) if can_bake else ''
        original.xref_set_key(page.xref, 'Annots', f'[{references}]')
    # Only printable ink becomes page content. In particular, convert_to_pdf
    # must not redraw other annotations or copy links to its new pages.
    if can_bake:
        original.bake(annots=True, widgets=False)
    return {index: new_index for new_index, index in enumerate(indexes)}


def _annotation_layer_visible(document, xref):
    if document.xref_get_key(xref, 'OC')[0] == 'null':
        return True
    # Baking does not filter the annotation's /OC. Ask MuPDF for the
    # effective state of each group under both display and print usage.
    pdf = pymupdf._as_pdf_document(document)
    mupdf = pymupdf.mupdf
    oc = mupdf.pdf_dict_gets(mupdf.pdf_load_object(pdf, xref), 'OC')
    resources = mupdf.PdfResourceStack()
    return all(_optional_content_visible(pdf, resources, usage, oc) for usage in ('View', 'Print'))


def _optional_content_visible(pdf, resources, usage, oc):
    mupdf = pymupdf.mupdf

    def group_state(group):
        if mupdf.pdf_to_name(mupdf.pdf_dict_gets(group, 'Type')) == 'OCG':
            return not mupdf.pdf_is_ocg_hidden(pdf, resources, usage, group)
        return None

    def expression_state(node, depth=0):
        if not mupdf.pdf_is_array(node):
            return group_state(node)
        if depth >= 32:
            return None
        operator = mupdf.pdf_to_name(mupdf.pdf_array_get(node, 0))
        states = [expression_state(mupdf.pdf_array_get(node, i), depth + 1)
                  for i in range(1, mupdf.pdf_array_len(node))]
        if not states or None in states:
            return None
        if operator == 'Not' and len(states) == 1:
            return not states[0]
        if operator == 'And':
            return all(states)
        if operator == 'Or':
            return any(states)
        return None

    if mupdf.pdf_to_name(mupdf.pdf_dict_gets(oc, 'Type')) != 'OCMD':
        return group_state(oc) is True
    expression = mupdf.pdf_dict_gets(oc, 'VE')
    if mupdf.pdf_is_array(expression):
        return expression_state(expression) is True
    groups = mupdf.pdf_dict_gets(oc, 'OCGs')
    states = ([group_state(mupdf.pdf_array_get(groups, i)) for i in range(mupdf.pdf_array_len(groups))]
              if mupdf.pdf_is_array(groups) else [group_state(groups)])
    if not states or None in states:
        return False
    policy = mupdf.pdf_to_name(mupdf.pdf_dict_gets(oc, 'P')) or 'AnyOn'
    return {'AnyOn': any(states), 'AllOn': all(states),
            'AnyOff': not all(states), 'AllOff': not any(states)}.get(policy, False)


def _read_source_geometry(original, index):
    page = original[index]
    display = page.rect
    rotation = page.rotation
    if rotation:
        page.set_rotation(0)
        page = original.reload_page(page)
    to_display = pymupdf.Matrix(rotation)
    rotated = page.rect * to_display
    # Derive the translation from the physical page bounds. PyMuPDF's
    # built-in rotation matrix translates using points before /UserUnit.
    to_display.e = -rotated.x0
    to_display.f = -rotated.y0
    return page, display, rotation, ~to_display


def _has_visible_content(page, clip):
    # Probe a bounded sample only to reject blank source selections. The
    # output imports the original content streams, independent of this probe.
    scale = min(1, 2048 / max(clip.width, clip.height))
    probe = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip,
                            colorspace=pymupdf.csGRAY, annots=False)
    return probe.samples.count(b'\xff') < probe.width * probe.height
