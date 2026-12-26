"""Read original pixels from a verified, image-only PDF grid."""

import re
import zlib
from dataclasses import dataclass


_MAX_IMAGES = 64
_MAX_CONTENT_BYTES = 32_768
_MAX_PROFILE_BYTES = 1_048_576
_PDF_SPACE = b'\x00\t\n\x0c\r '
_SPACE = rb'[\x00\t\n\x0c\r ]+'
_NUMBER = rb'([+-]?(?:[0-9]{1,12}(?:\.[0-9]{0,12})?|\.[0-9]{1,12}))'
_IMAGE_DRAW = re.compile(
    rb'q' + _SPACE + _SPACE.join([_NUMBER] * 6) + _SPACE + rb'cm' + _SPACE
    + rb'/([A-Za-z0-9_.-]{1,127})' + _SPACE + rb'Do' + _SPACE + rb'Q'
    + rb'(?=$|[\x00\t\n\x0c\r ])'
)
_IMAGE_KEYS = frozenset(('Type', 'Subtype', 'Width', 'Height', 'BitsPerComponent', 'ColorSpace', 'Filter', 'Length'))
_CONTENT_KEYS = frozenset(('Filter', 'Length'))
_PROFILE_KEYS = frozenset(('N', 'Alternate', 'Filter', 'Length'))
_ICC_COLORSPACE = re.compile(r'\[\s*/ICCBased\s+(\d+)\s+0\s+R\s*\]')
# PDF producers round each cm separately. Require agreement to a thousandth of a source pixel.
_EDGE_TOLERANCE_PIXELS = 0.001


@dataclass(frozen=True)
class NativeImageGrid:
    samples: bytearray
    width: int
    height: int
    bounds: tuple


def _stream(document, xref, limit, *, compressed):
    if limit < 0:
        raise ValueError('PDF stream exceeds its budget')
    raw = document.xref_stream_raw(xref)
    if raw is None:
        raise ValueError('missing PDF stream')
    if not compressed:
        if len(raw) > limit:
            raise ValueError('PDF stream exceeds its budget')
        return raw
    inflater = zlib.decompressobj()
    decoded = inflater.decompress(raw, limit + 1)
    if len(decoded) > limit or not inflater.eof or inflater.unused_data:
        raise ValueError('invalid or oversized PDF Flate stream')
    return decoded


def _icc_rgb(document, definition):
    kind, value = definition
    if kind == 'xref' and value.endswith(' 0 R'):
        value = document.xref_object(int(value.split()[0])).strip()
    match = _ICC_COLORSPACE.fullmatch(value)
    if not match:
        return False
    xref = int(match[1])
    filter_type = document.xref_get_key(xref, 'Filter')
    if (not set(document.xref_get_keys(xref)) <= _PROFILE_KEYS
            or document.xref_get_key(xref, 'N') != ('int', '3')
            or document.xref_get_key(xref, 'Alternate') not in (('null', 'null'), ('name', '/DeviceRGB'))
            or filter_type not in (('null', 'null'), ('name', '/FlateDecode'))):
        return False
    profile = _stream(document, xref, _MAX_PROFILE_BYTES, compressed=filter_type[0] != 'null')
    return len(profile) >= 128 and profile[16:20] == b'RGB ' and profile[36:40] == b'acsp'


def _image_draws(page, document):
    streams = page.get_contents()
    if not streams or len(streams) > _MAX_IMAGES:
        return ()
    contents = bytearray()
    for xref in streams:
        filter_type = document.xref_get_key(xref, 'Filter')
        if (filter_type not in (('null', 'null'), ('name', '/FlateDecode'))
                or not set(document.xref_get_keys(xref)) <= _CONTENT_KEYS):
            return ()
        contents.extend(_stream(document, xref, _MAX_CONTENT_BYTES - len(contents) - 1,
                                compressed=filter_type[0] != 'null'))
        contents.append(32)
    draws = []
    end = 0
    for match in _IMAGE_DRAW.finditer(contents):
        if contents[end:match.start()].strip(_PDF_SPACE) or len(draws) == _MAX_IMAGES:
            return ()
        *matrix, name = match.groups()
        width, skew_y, skew_x, height, left, bottom = map(float, matrix)
        if width <= 0 or height <= 0 or skew_x or skew_y:
            return ()
        draws.append((name.decode('ascii'), width, height, left, bottom))
        end = match.end()
    return draws if not contents[end:].strip(_PDF_SPACE) else ()


def _same_bounds(first, second, tolerance_x, tolerance_y):
    return all(abs(a - b) <= tolerance for a, b, tolerance in zip(
        first, second, (tolerance_x, tolerance_y, tolerance_x, tolerance_y),
    ))


def _grid_geometry(draws, bboxlog, crop, tile_width, tile_height, page_top):
    # 用原始 PDF 变换保留各轴的小数坐标，同时核对实际渲染的边界和顺序。
    bounds = [(left, page_top - bottom - height, left + width, page_top - bottom)
              for _, width, height, left, bottom in draws]
    left = min(box[0] for box in bounds)
    top = min(box[1] for box in bounds)
    right = max(box[2] for box in bounds)
    bottom = max(box[3] for box in bounds)
    nominal_w, nominal_h = draws[0][1:3]
    columns = round((right - left) / nominal_w)
    rows = round((bottom - top) / nominal_h)
    if columns < 1 or rows < 1 or rows * columns != len(draws):
        return None
    stride_x, stride_y = (right - left) / columns, (bottom - top) / rows
    tol_x = stride_x / tile_width * _EDGE_TOLERANCE_PIXELS
    tol_y = stride_y / tile_height * _EDGE_TOLERANCE_PIXELS
    if (left < crop.x0 - tol_x or top < crop.y0 - tol_y
            or right > crop.x1 + tol_x or bottom > crop.y1 + tol_y):
        return None
    slots = {}
    for draw, box, (kind, displayed, *_) in zip(draws, bounds, bboxlog):
        if kind != 'fill-image' or not _same_bounds(box, displayed, tol_x, tol_y):
            return None
        column = round((box[0] - left) / stride_x)
        row = round((box[1] - top) / stride_y)
        expected = (left + column * stride_x, top + row * stride_y,
                    left + (column + 1) * stride_x, top + (row + 1) * stride_y)
        if (not (0 <= column < columns and 0 <= row < rows) or (column, row) in slots
                or not _same_bounds(box, expected, tol_x, tol_y)):
            return None
        slots[column, row] = draw[0]
    return (left, top, right, bottom), columns, rows, slots


def _read_native_grid(page, crop, fitz, max_tile_pixels, max_page_pixels, max_pixels_per_point):
    document = page.parent
    if (document.is_repaired or page.rotation or page.mediabox != page.cropbox
            or page.mediabox.x0 != 0 or page.mediabox.y0 != 0
            or any(document.xref_get_key(page.xref, key)[0] != 'null'
                   for key in ('Annots', 'Group', 'UserUnit', 'Resources/ColorSpace'))
            or any(document.xref_get_key(document.pdf_catalog(), key)[0] != 'null'
                   for key in ('OutputIntents', 'OCProperties'))):
        return None
    draws = _image_draws(page, document)
    if not 2 <= len(draws) <= _MAX_IMAGES:
        return None
    matrix = page.transformation_matrix
    if tuple(matrix)[:5] != (1, 0, 0, -1, 0):
        return None
    box_kind, box_array = document.xref_get_key(page.xref, 'MediaBox')
    if box_kind != 'array':
        return None
    x0, y0, x1, y1 = map(float, box_array[1:-1].split())
    if (x0, y0) != (0, 0) or not (x1 > 0 and y1 > 0):
        return None
    bboxlog = page.get_bboxlog()
    if len(draws) != len(bboxlog):
        return None

    images = page.get_images(full=True)
    by_name = {image[7]: image for image in images if not image[9]}
    names = {draw[0] for draw in draws}
    if not names <= by_name.keys():
        return None
    first = by_name[draws[0][0]]
    tile_width, tile_height, bpc, color_kind = first[2:6]
    channels = {'DeviceRGB': 3, 'DeviceGray': 1, 'ICCBased': 3}.get(color_kind)
    tile_pixels = tile_width * tile_height
    if (not channels or bpc != 8 or min(tile_width, tile_height) < 1
            or tile_pixels > max_tile_pixels or tile_pixels * len(draws) > max_page_pixels):
        return None
    color_definition = document.xref_get_key(first[0], 'ColorSpace')
    if ((color_kind == 'ICCBased' and not _icc_rgb(document, color_definition))
            or (color_kind != 'ICCBased' and color_definition != ('name', '/' + color_kind))):
        return None
    for name in names:
        xref, mask, *image = by_name[name]
        if (mask or image[:4] != [tile_width, tile_height, bpc, color_kind]
                or document.xref_get_key(page.xref, 'Resources/XObject/' + name)[1] != f'{xref} 0 R'
                or not set(document.xref_get_keys(xref)) <= _IMAGE_KEYS
                or document.xref_get_key(xref, 'Subtype') != ('name', '/Image')
                or document.xref_get_key(xref, 'Filter') != ('name', '/FlateDecode')
                or document.xref_get_key(xref, 'ColorSpace') != color_definition):
            return None
    geometry = _grid_geometry(draws, bboxlog, crop & page.rect, tile_width, tile_height, y1)
    if geometry is None:
        return None
    bounds, columns, rows, slots = geometry
    width, height = columns * tile_width, rows * tile_height
    left, top, right, bottom = bounds
    if max(width / (right - left), height / (bottom - top)) > max_pixels_per_point:
        return None
    samples = bytearray(width * height)
    native_colorspace = None
    decoded_size = tile_pixels * channels
    for (column, row), name in slots.items():
        xref = by_name[name][0]
        data = _stream(document, xref, decoded_size, compressed=True)
        if len(data) != decoded_size:
            return None
        if native_colorspace is None:
            # 只加载一次原 PDF 的颜色空间，再把同颜色定义的每块源像素交给相同转换器。
            native_colorspace = fitz.Pixmap(document, xref).colorspace
            if (native_colorspace is None or native_colorspace.n != channels
                    or (color_kind == 'ICCBased' and not native_colorspace.name.startswith('ICCBased('))):
                return None
        original = fitz.Pixmap(native_colorspace, tile_width, tile_height, data, False)
        grayscale = original if color_kind == 'DeviceGray' else fitz.Pixmap(fitz.csGRAY, original)
        gray = grayscale.samples_mv
        for y in range(tile_height):
            start = (row * tile_height + y) * width + column * tile_width
            samples[start:start + tile_width] = gray[y * tile_width:(y + 1) * tile_width]
    return NativeImageGrid(samples, width, height, bounds)


def read_native_image_grid(page, crop, fitz, *, max_tile_pixels, max_page_pixels, max_pixels_per_point):
    """Return shared source pixels only when the PDF itself proves each grid cell."""
    try:
        return _read_native_grid(page, crop, fitz, max_tile_pixels, max_page_pixels, max_pixels_per_point)
    except (ValueError, TypeError, RuntimeError, OverflowError, zlib.error):
        return None
