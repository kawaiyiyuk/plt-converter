import unittest

import pymupdf as fitz
from shapely import LineString, MultiLineString

from app.services.pdf_image_policy import matches_translucent_image_composite
from app.services.pdf_repeated_art import tagged_watermark_pages
from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_OUTLINE = ((30, 55), (165, 40), (310, 89), (280, 195), (115, 218), (30, 55))
_CUT = ((36, 16), (100, 36), (80, 73), (36, 16))


def _add_watermark_form(document, page, pixmap, *, tagged):
    image = page.insert_image((0, 0, 500, 248), pixmap=pixmap)
    image_content = page.get_contents()[-1]
    state = document.get_new_xref()
    document.update_object(state, '<< /Type /ExtGState /ca .38 /CA .38 >>')
    form = document.get_new_xref()
    settings = '/PieceInfo << /ADBE_CompoundType << /Private /Watermark >> >>' if tagged else ''
    document.update_object(form, f'''<< /Type /XObject /Subtype /Form /BBox [0 0 1000 300]
        {settings} /Resources << /XObject << /Mark {image} 0 R >>
        /ExtGState << /Translucent {state} 0 R >> >> >>''')
    document.update_stream(form, b'q /Translucent gs 1000 0 0 300 0 0 cm /Mark Do Q')
    resources = int(document.xref_get_key(page.xref, 'Resources')[1].split()[0])
    document.xref_set_key(resources, 'XObject', f'<< /Printed {form} 0 R >>')
    document.update_stream(image_content, b'q .42 .18 -.18 .42 100 0 cm /Printed Do Q')
    return form


def _document(*, watermark=True, tagged=True, independent_scan=False, sparse_first=False, scan_stroke=None):
    with fitz.open() as art, fitz.open() as document:
        sample = art.new_page(width=1000, height=300)
        sample.insert_text((25, 142), 'SAMPLE SHEET PRINT COPY', fontname='hebo', fontsize=61)
        sample.insert_text((47, 197), 'PRINT COPY SAMPLE SHEET', fontname='hebo', fontsize=55)
        if independent_scan:
            sample.draw_polyline(_CUT, width=6)
        if scan_stroke is not None:
            points, width = scan_stroke
            sample.draw_polyline(points, width=width)
        pixmap = sample.get_pixmap(alpha=True)
        form = None
        for index in range(2):
            page = document.new_page(width=500, height=248)
            points = _OUTLINE[:2] if sparse_first and index == 0 else _OUTLINE
            page.draw_polyline(points, width=1.1, closePath=False)
            if watermark and form is None:
                form = _add_watermark_form(document, page, pixmap, tagged=tagged)
            elif watermark:
                resources = int(document.xref_get_key(page.xref, 'Resources')[1].split()[0])
                document.xref_set_key(resources, 'XObject', f'<< /Printed {form} 0 R >>')
                extra = document.get_new_xref()
                document.update_object(extra, '<< >>')
                document.update_stream(extra, b'q .42 .18 -.18 .42 100 0 cm /Printed Do Q')
                contents = ' '.join(f'{xref} 0 R' for xref in [*page.get_contents(), extra])
                document.xref_set_key(page.xref, 'Contents', f'[{contents}]')
        return document.tobytes(deflate=True)


def _convert(pdf, *, selected=(0, 1), **options):
    return convert_pdf_to_plt(
        pdf, {'simple_mode': True, 'rows': 1, 'columns': len(selected), 'enabled_pages': list(selected), **options},
        independent_tool=True, merge_over_limit=True,
    )


def _geometry(plt):
    return [shape['points'] for shape in parse_plt(plt)['shapes']]


class PdfGridWatermarkTest(unittest.TestCase):
    def test_repeated_tagged_translucent_lettering_preserves_overlapping_native_geometry(self):
        expected, _ = _convert(_document(watermark=False))
        actual, metadata = _convert(_document())
        self.assertEqual(_geometry(actual), _geometry(expected))
        self.assertEqual([item['page_number'] for item in metadata['mixed_image_omissions']], [1, 2])
        self.assertFalse(metadata['raster_fallback'])

    def test_sparse_page_with_different_crop_uses_confirmed_watermark_only(self):
        margins = {'0': dict(top=3, right=0, bottom=0, left=0),
                   '1': dict(top=0, right=0, bottom=0, left=4)}
        expected, _ = _convert(_document(watermark=False, sparse_first=True), page_crop_margins_mm=margins)
        actual, metadata = _convert(_document(sparse_first=True), page_crop_margins_mm=margins)
        self.assertEqual(_geometry(actual), _geometry(expected))
        self.assertEqual([item['page_number'] for item in metadata['mixed_image_omissions']], [1, 2])

    def test_unselected_page_cannot_confirm_tagged_lettering(self):
        source = _document()
        with fitz.open(stream=source) as document:
            self.assertFalse(tagged_watermark_pages(document, [0], fitz))

    def test_repeat_does_not_prove_an_untagged_image_or_remove_a_separate_thin_outline(self):
        for case in ({'tagged': False}, {'independent_scan': True}):
            with self.subTest(case=case), fitz.open(stream=_document(**case)) as document:
                self.assertFalse(tagged_watermark_pages(document, [0, 1], fitz))

    def test_ink_along_the_letter_row_still_follows_scan_tracing(self):
        cases = (
            (((850, 120), (910, 120)), 2, 0.6),
            (((850, 120), (900, 120), (876, 158), (850, 120)), 3, 0.6),
            (((915, 115), (941, 115), (932, 141), (915, 115)), 4, 0.75),
            (((847, 118), (880, 118)), 2, 1.0),
            (((850, 100), (883, 100)), 2, 1.0),
            (((850, 108), (883, 108)), 2, 1.0),
        )
        for points, width, maximum_distance in cases:
            with self.subTest(points=points):
                source = _document(scan_stroke=(points, width))
                with fitz.open(stream=source) as document:
                    page = document[0]
                    matrix = fitz.Matrix(0.42, 0.18, -0.18, 0.42, 100, 0) * page.transformation_matrix
                    shown = (fitz.Point(x, 300 - y) * matrix for x, y in points)
                    expected = LineString([(x * 25.4 / 72, (page.rect.height - y) * 25.4 / 72) for x, y in shown])
                    self.assertFalse(tagged_watermark_pages(document, [0, 1], fitz))
                output, metadata = _convert(source)
                without_tag, _ = _convert(_document(tagged=False, scan_stroke=(points, width)))
                self.assertEqual(_geometry(output), _geometry(without_tag))
                self.assertTrue(metadata['raster_fallback'])
                paths = MultiLineString([[(point['x'] / 40, point['y'] / 40) for point in path]
                                         for path in _geometry(output)])
                self.assertLess(max(paths.distance(expected.interpolate(i / 20, normalized=True))
                                    for i in range(21)), maximum_distance)

    def test_watermark_must_not_lighten_the_vector_backdrop(self):
        scan = bytes((159, 189, 255))
        backdrop = bytes((90, 40, 0))
        self.assertTrue(matches_translucent_image_composite(scan, bytes((56, 30, 0)), backdrop))
        self.assertFalse(matches_translucent_image_composite(scan, bytes((56, 41, 0)), backdrop))


if __name__ == '__main__':
    unittest.main()
