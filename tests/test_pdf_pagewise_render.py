import unittest
from unittest.mock import patch

import pymupdf

from app.services.pdf_pagewise_render import render_pagewise_pdf
from app.services.pdf_to_pdf import convert_pdf_to_pdf
from app.services.pdf_to_plt import read_pdf_layout_metadata


PT_PER_MM = 72 / 25.4
MARGIN = 10 * PT_PER_MM
BLUE = (0, 0, 1)
GREEN = (0, 1, 0)


def _box(page, color, field='fill'):
    return next(path['rect'] for path in page.get_drawings() if path[field] == color)


def _pixel(page, x, y):
    return page.get_pixmap(clip=pymupdf.Rect(x, y, x + 1, y + 1)).pixel(0, 0)


class TestPagewisePdfRender(unittest.TestCase):
    def assert_coordinates(self, actual, expected):
        for value, target in zip(actual, expected, strict=True):
            self.assertAlmostEqual(value, target, delta=0.002)

    def test_rotated_nonzero_cropbox_with_physical_user_unit(self):
        expected_ink = {
            0: (74, 92, 154, 212),
            90: (288, 74, 408, 154),
            180: (216, 288, 296, 408),
            270: (92, 216, 212, 296),
        }
        for rotation, ink in expected_ink.items():
            with self.subTest(rotation=rotation), pymupdf.open() as original:
                page = original.new_page(width=240, height=320)
                page.draw_rect((57, 86, 97, 146), color=None, fill=BLUE)
                page.set_cropbox(pymupdf.Rect(20, 40, 205, 290))
                page.set_rotation(rotation)
                original.xref_set_key(page.xref, 'UserUnit', '2')
                x0, y0, x1, y1 = ink
                crop = (x0 - 13, y0 - 23, x1 + 21, y1 + 34)
                content = render_pagewise_pdf(
                    original.tobytes(), [(0, crop, MARGIN + 10, MARGIN + 16, 310, 330)],
                )
                with pymupdf.open(stream=content, filetype='pdf') as output:
                    self.assertEqual(output[0].rotation, 0)
                    self.assert_coordinates(output[0].rect, (0, 0, 310, 330))
                    self.assert_coordinates(
                        _box(output[0], BLUE),
                        (MARGIN + 23, MARGIN + 39, MARGIN + 23 + x1 - x0, MARGIN + 39 + y1 - y0),
                    )

    def test_scanned_image_and_original_text_without_other_pages_or_marks(self):
        with pymupdf.open() as original:
            cover = original.new_page(width=300, height=400)
            cover.insert_text((50, 100), 'UNSELECTED_COVER')
            page = original.new_page(width=300, height=400)
            scan = pymupdf.Pixmap(pymupdf.csRGB, 5, 5, bytes([0, 0, 255]) * 25, False)
            page.insert_image((50, 60, 155, 180), pixmap=scan, keep_proportion=False)
            page.insert_text((55, 230), 'ORIGINAL_PATTERN_LABEL')
            original.set_metadata({'subject': 'PRIVATE SOURCE SUBJECT'})
            content = render_pagewise_pdf(
                original.tobytes(), [(1, (20, 30, 290, 390), MARGIN, MARGIN, 330, 420)],
            )
        with pymupdf.open(stream=content, filetype='pdf') as output:
            self.assertEqual(output.page_count, 1)
            page = output[0]
            self.assertEqual(len(page.get_image_info()), 1)
            self.assert_coordinates(
                page.get_image_info()[0]['bbox'],
                (MARGIN + 30, MARGIN + 30, MARGIN + 135, MARGIN + 150),
            )
            self.assertEqual(_pixel(page, 85, 95), (0, 0, 255))
            self.assertEqual(page.get_text().strip(), 'ORIGINAL_PATTERN_LABEL')
            self.assertEqual(page.get_drawings(), [])
            self.assertEqual(output.metadata['subject'], '')
        self.assertIsNone(read_pdf_layout_metadata(content))

    def test_image_only_page_drops_unused_images_from_shared_resources(self):
        with pymupdf.open() as original:
            cover = original.new_page(width=300, height=400)
            unselected_art = pymupdf.Pixmap(pymupdf.csRGB, 3, 3, bytes([255, 0, 0]) * 9, False)
            unselected_xref = cover.insert_image((20, 30, 45, 55), pixmap=unselected_art)
            page = original.new_page(width=300, height=400)
            photo = pymupdf.Pixmap(pymupdf.csRGB, 5, 5, bytes([0, 0, 255]) * 25, False)
            page.insert_image((50, 60, 155, 180), pixmap=photo, keep_proportion=False)
            resource_type, resource_ref = original.xref_get_key(page.xref, 'Resources')
            self.assertEqual(resource_type, 'xref')
            original.xref_set_key(int(resource_ref.split()[0]), 'XObject/UnusedCover', f'{unselected_xref} 0 R')
            content = render_pagewise_pdf(
                original.tobytes(), [(1, tuple(page.rect), MARGIN, MARGIN, 360, 460)],
            )
        with pymupdf.open(stream=content, filetype='pdf') as output:
            self.assertEqual(len(output[0].get_images(full=True)), 1)
            self.assertEqual(_pixel(output[0], 85, 95), (0, 0, 255))

    def test_single_source_page_split_at_both_edges_still_covers_the_ink(self):
        tile_width = 190 * PT_PER_MM
        tile_height = 277 * PT_PER_MM
        with pymupdf.open() as original:
            page = original.new_page(width=800, height=1050)
            page.draw_rect((tile_width - 20, 250, tile_width + 30, 265), color=None, fill=BLUE)
            page.draw_rect((200, tile_height - 25, 220, tile_height + 19), color=None, fill=GREEN)
            photo = pymupdf.Pixmap(pymupdf.csRGB, 5, 5, bytes([255, 0, 255]) * 25, False)
            page.insert_image((tile_width - 20, tile_height - 20, tile_width + 20, tile_height + 20),
                              pixmap=photo)
            page = original.new_page(width=200, height=170)
            page.insert_text((50, 100), 'SECOND PAGE')
            clips = ((0, 0, tile_width, tile_height), (tile_width, 0, 800, tile_height),
                     (0, tile_height, tile_width, 1050), (tile_width, tile_height, 800, 1050))
            page_width, page_height = 210 * PT_PER_MM, 297 * PT_PER_MM
            sheets = [(0, clip, MARGIN, MARGIN, page_width, page_height) for clip in clips]
            sheets.append((1, tuple(page.rect), MARGIN, MARGIN, page_width, page_height))
            content = render_pagewise_pdf(original.tobytes(), sheets)
        with pymupdf.open(stream=content, filetype='pdf') as output:
            self.assertEqual(output.page_count, 5)
            for page in output:
                self.assert_coordinates(page.rect, (0, 0, page_width, page_height))
            self.assertEqual(_pixel(output[0], int(MARGIN + tile_width - 3), 285), (0, 0, 255))
            self.assertEqual(_pixel(output[1], int(MARGIN + 3), 285), (0, 0, 255))
            self.assertEqual(_pixel(output[1], int(MARGIN - 3), 285), (255, 255, 255))
            self.assertEqual(_pixel(output[1], int(MARGIN + 33), 285), (255, 255, 255))
            self.assertEqual(_pixel(output[0], 235, int(MARGIN + tile_height - 3)), (0, 255, 0))
            self.assertEqual(_pixel(output[2], 235, int(MARGIN + 3)), (0, 255, 0))
            self.assertEqual(_pixel(output[2], 235, int(MARGIN - 3)), (255, 255, 255))
            self.assertEqual(_pixel(output[2], 235, int(MARGIN + 22)), (255, 255, 255))
            for index, x, y in ((0, tile_width - 3, tile_height - 3), (1, 3, tile_height - 3),
                                (2, tile_width - 3, 3), (3, 3, 3)):
                self.assertEqual(_pixel(output[index], int(MARGIN + x), int(MARGIN + y)), (255, 0, 255))
                self.assertEqual(output[index].get_text(), '')
            self.assertEqual(output[4].get_text().strip(), 'SECOND PAGE')
            self.assertEqual(output[4].get_image_info(), [])

    def test_preserves_empty_pages_and_per_sheet_size_in_order(self):
        page_sizes = ((300, 200), (185, 210), (220, 260), (270, 120), (205, 190))
        labels = ('', 'VISIBLE SECOND PAGE', '', 'VISIBLE FOURTH PAGE', '')
        with pymupdf.open() as original:
            for (width, height), label in zip(page_sizes, labels, strict=True):
                page = original.new_page(width=width, height=height)
                if label:
                    page.insert_text((25, 55), label)
            sheets = [(index, (0, 0, width, height), 0, 0, width, height)
                      for index, (width, height) in enumerate(page_sizes)]
            content = render_pagewise_pdf(original.tobytes(), sheets)
        with pymupdf.open(stream=content, filetype='pdf') as output:
            self.assertEqual(output.page_count, len(page_sizes))
            for page, (width, height), label in zip(output, page_sizes, labels, strict=True):
                self.assert_coordinates(page.rect, (0, 0, width, height))
                self.assertEqual(page.get_text().strip(), label)

    def test_default_visible_layers_keep_rotated_geometry_text_ink_and_blank_page(self):
        with pymupdf.open() as original:
            visible = original.add_ocg('selected size', on=True)
            hidden = original.add_ocg('other size', on=False)
            page = original.new_page(width=240, height=320)
            page.draw_rect((57, 86, 97, 146), color=None, fill=BLUE, oc=visible)
            page.draw_rect((130, 86, 160, 146), color=None, fill=(1, 0, 0), oc=hidden)
            page.insert_text((70, 180), 'VISIBLE TEXT', oc=visible)
            page.insert_text((70, 200), 'HIDDEN TEXT', oc=hidden)
            ink = page.add_ink_annot([[(50, 220), (110, 220)]])
            ink.set_colors(stroke=GREEN)
            ink.update()
            note = page.add_text_annot((100, 250), 'PRIVATE NOTE')
            note.set_flags(pymupdf.PDF_ANNOT_IS_PRINT)
            page.set_cropbox(pymupdf.Rect(20, 40, 205, 290))
            page.set_rotation(90)
            original.xref_set_key(page.xref, 'UserUnit', '2')
            page = original.new_page(width=260, height=300)
            page.set_rotation(270)
            content = render_pagewise_pdf(
                original.tobytes(), [(0, (0, 0, 500, 370), 0, 0, 500, 370),
                                     (1, (0, 0, 300, 260), 0, 0, 300, 260)],
            )
        with pymupdf.open(stream=content, filetype='pdf') as output:
            self.assertEqual(output.page_count, 2)
            self.assertEqual(output.get_ocgs(), {})
            self.assert_coordinates(output[0].rect, (0, 0, 500, 370))
            self.assert_coordinates(output[1].rect, (0, 0, 300, 260))
            self.assert_coordinates(_box(output[0], BLUE), (288, 74, 408, 154))
            self.assertEqual(_pixel(output[0], 340, 110), (0, 0, 255))
            self.assertEqual(_pixel(output[0], 340, 260), (255, 255, 255))
            self.assertEqual(_pixel(output[1], 100, 100), (255, 255, 255))
            self.assertEqual(output[0].get_text().strip(), 'VISIBLE TEXT')
            self.assertEqual(output[0].annot_xrefs(), [])
            self.assert_coordinates(_box(output[0], GREEN, 'color'), (140, 60, 140, 180))
            self.assertEqual(output[1].get_drawings(), [])

    def test_visible_layer_preserves_masked_image_and_page_transparency_across_sheets(self):
        with pymupdf.open() as original:
            layer = original.add_ocg('visible print artwork', on=True)
            page = original.new_page(width=320, height=260)
            original.xref_set_key(page.xref, 'Group', '<</S/Transparency/CS/DeviceRGB>>')
            page.draw_rect(page.rect, color=None, fill=(1, 1, 0))
            image = pymupdf.Pixmap(pymupdf.csRGB, 4, 4, bytes([0, 0, 255]) * 16, False)
            mask = pymupdf.Pixmap(pymupdf.csGRAY, 4, 4, bytes([20, 80, 180, 255]) * 4, False)
            mask_ref = page.insert_image((100, 50, 220, 200), stream=image.tobytes(),
                                         mask=mask.tobytes(), oc=layer, keep_proportion=False)
            self.assertTrue(any(xref == mask_ref and smask for xref, smask, *_ in page.get_images()))
            # Conditional content hidden while this one layer is on must also stay hidden.
            stream = original.get_new_xref()
            original.update_object(stream, '<<>>')
            original.update_stream(stream, (
                f'/OC <</Type/OCMD/OCGs[{layer} 0 R]/P/AllOff>> BDC '
                '1 0 0 rg 20 20 60 60 re f EMC'
            ).encode('ascii'))
            contents = ' '.join(f'{xref} 0 R' for xref in [*page.get_contents(), stream])
            original.xref_set_key(page.xref, 'Contents', f'[{contents}]')
            expected = [_pixel(page, x, 120) for x in (40, 110, 144, 175, 210, 270)]
            self.assertEqual(expected[0], (255, 255, 0))
            self.assertNotEqual(expected[1], expected[0])
            self.assertNotEqual(expected[3], expected[4])
            pdf = render_pagewise_pdf(original.tobytes(), [
                (0, (0, 0, 160, 260), 8, 12, 176, 284),
                (0, (160, 0, 320, 260), 8, 12, 176, 284),
            ])
        with pymupdf.open(stream=pdf, filetype='pdf') as output:
            self.assertEqual(output.page_count, 2)
            self.assertEqual(output.layer_ui_configs(), [])
            for sheet in output:
                self.assert_coordinates(sheet.rect, (0, 0, 176, 284))
                self.assertEqual(output.xref_get_key(sheet.xref, 'Group/S'), ('name', '/Transparency'))
            for i, x in enumerate((40, 110, 144, 175, 210, 270)):
                sheet = output[x // 160]
                self.assertEqual(_pixel(sheet, x % 160 + 8, 132), expected[i])
            self.assertEqual(_pixel(output[0], 48, 232), (255, 255, 0))

    def test_rotated_masked_image_keeps_original_size_even_when_analysis_loses_image(self):
        with pymupdf.open() as original, pymupdf.open() as artwork, pymupdf.open() as partial:
            layer = original.add_ocg('print layer', on=True)
            page = original.new_page(width=300, height=400)
            page.draw_rect((20, 20, 280, 380), color=(0, 0, 0))
            original.xref_set_key(page.xref, 'Group', '<</S/Transparency/CS/DeviceRGB>>')
            photo = artwork.new_page(width=240, height=180)
            image = pymupdf.Pixmap(pymupdf.csRGB, 2, 2, bytes([0, 0, 255]) * 4, False)
            mask = pymupdf.Pixmap(pymupdf.csGRAY, 2, 2, bytes([60, 100, 170, 240]), False)
            photo.insert_image(photo.rect, stream=image.tobytes(), mask=mask.tobytes())
            page.show_pdf_page(pymupdf.Rect(30, 30, 270, 210), artwork, oc=layer)
            page.set_rotation(90)
            original.xref_set_key(page.xref, 'UserUnit', '2')
            partial.new_page(width=800, height=600).insert_text((25, 50), 'Only the label remains')
            with patch.object(pymupdf.Document, 'convert_to_pdf', return_value=partial.tobytes()):
                output_pdf, layout = convert_pdf_to_pdf(original.tobytes(), {
                    'paper_size': 'SINGLE', 'allow_pagewise_fallback': True,
                })
        self.assertEqual(layout['layout_source'], 'source_page')
        with pymupdf.open(stream=output_pdf, filetype='pdf') as output:
            self.assert_coordinates(output[0].rect, (0, 0, 800 + 2 * MARGIN, 600 + 2 * MARGIN))
            self.assertEqual(len(output[0].get_image_info()), 1)
            self.assertEqual(output.layer_ui_configs(), [])

    def test_incomplete_masked_image_redraw_reports_failure(self):
        with pymupdf.open() as original, pymupdf.open() as partial:
            layer = original.add_ocg('visible layer', on=True)
            original.add_ocg('hidden variant', on=False)
            page = original.new_page(width=300, height=320)
            image = pymupdf.Pixmap(pymupdf.csRGB, 2, 2, bytes([0, 0, 255]) * 4, False)
            mask = pymupdf.Pixmap(pymupdf.csGRAY, 2, 2, bytes([60, 100, 170, 240]), False)
            page.insert_image((30, 60, 230, 260), stream=image.tobytes(), mask=mask.tobytes(), oc=layer)
            partial.new_page(width=300, height=320).insert_text((25, 50), 'Only the label remains')
            with patch.object(pymupdf.Document, 'convert_to_pdf', return_value=partial.tobytes()):
                with self.assertRaisesRegex(ValueError, '透明图片无法完整保留'):
                    render_pagewise_pdf(original.tobytes(), [(0, (0, 0, 300, 320), 0, 0, 300, 320)])

    def test_default_hidden_layer_alone_does_not_make_a_page_nonblank(self):
        with pymupdf.open() as original:
            hidden = original.add_ocg('unselected size', on=False)
            page = original.new_page(width=240, height=320)
            page.draw_rect((30, 40, 180, 220), color=None, fill=BLUE, oc=hidden)
            with self.assertRaisesRegex(ValueError, '没有可转换的可见内容'):
                render_pagewise_pdf(original.tobytes(), [(0, (0, 0, 240, 320), 0, 0, 240, 320)])

    def test_rejects_blank_crop_even_if_unselected_area_or_page_has_ink(self):
        with pymupdf.open() as original:
            page = original.new_page(width=300, height=400)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
            page.draw_rect((150, 160, 170, 180), color=None, fill=BLUE)
            page = original.new_page(width=300, height=400)
            page.draw_rect((10, 10, 30, 30), color=None, fill=BLUE)
            with self.assertRaisesRegex(ValueError, '没有可转换的可见内容'):
                render_pagewise_pdf(original.tobytes(), [(0, (0, 0, 100, 100), 0, 0, 100, 100)])

    def test_ink_only_page_bakes_printable_ink_without_other_annotations(self):
        with pymupdf.open() as original:
            original.new_page(width=300, height=400)
            page = original.new_page(width=300, height=400)
            for y, color, flags in (
                (30, BLUE, pymupdf.PDF_ANNOT_IS_PRINT),
                (60, GREEN, pymupdf.PDF_ANNOT_IS_PRINT | pymupdf.PDF_ANNOT_IS_HIDDEN),
                (90, GREEN, 0),
                (120, GREEN, pymupdf.PDF_ANNOT_IS_PRINT | pymupdf.PDF_ANNOT_IS_NO_VIEW),
            ):
                ink = page.add_ink_annot([[(30, y), (120, y)]])
                ink.set_flags(flags)
                ink.set_colors(stroke=color)
                ink.update()
            note = page.add_text_annot((155, 90), 'PRIVATE NOTE')
            note.set_flags(pymupdf.PDF_ANNOT_IS_PRINT)
            page.insert_link({'kind': pymupdf.LINK_URI, 'from': pymupdf.Rect(50, 20, 100, 40),
                              'uri': 'https://example.com/'})
            self.assertFalse(page.get_contents())
            output = render_pagewise_pdf(original.tobytes(), [(1, (0, 0, 300, 400), MARGIN, MARGIN, 360, 460)])
        with pymupdf.open(stream=output, filetype='pdf') as document:
            self.assertEqual(document[0].annot_xrefs(), [])
            self.assertEqual(document[0].get_links(), [])
            self.assert_coordinates(_box(document[0], BLUE, 'color'),
                                    (MARGIN + 30, MARGIN + 30, MARGIN + 120, MARGIN + 30))
            self.assertFalse(any(path['color'] == GREEN for path in document[0].get_drawings()))


if __name__ == '__main__':
    unittest.main()
