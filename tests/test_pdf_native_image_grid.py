import unittest
from unittest.mock import patch

import pymupdf as fitz

from app.services import pdf_mixed_visibility
from app.services.pdf_mixed_visibility import MixedPageImages
from app.services.pdf_native_image_grid import read_native_image_grid


TILE_WIDTH = 24
TILE_HEIGHT = 20


def make_grid(*, move=0, overlap=False, missing=False, extra_command=b'', image_key=''):
    """Build tiles in a non-spatial drawing order from a single red rectangular stroke."""
    document = fitz.open()
    page = document.new_page(width=40, height=52)
    resources = []
    contents = []
    for index in (3, 1, 2, 0):
        if missing and index == 2:
            continue
        row, column = divmod(index, 2)
        samples = bytearray()
        for tile_y in range(TILE_HEIGHT):
            y = row * TILE_HEIGHT + tile_y
            for tile_x in range(TILE_WIDTH):
                x = column * TILE_WIDTH + tile_x
                on_outline = ((x in (7, 41) and 7 <= y <= 32) or (y in (7, 32) and 7 <= x <= 41))
                samples.extend((200, 10, 30) if on_outline else (255, 255, 255))
        xref = document.get_new_xref()
        document.update_object(xref, f'<< /Type /XObject /Subtype /Image /Width {TILE_WIDTH} '
                               f'/Height {TILE_HEIGHT} /BitsPerComponent 8 /ColorSpace /DeviceRGB {image_key} >>')
        document.update_stream(xref, bytes(samples))
        resources.append(f'/Tile{index} {xref} 0 R')
        x = 5 + column * 14
        y = 29 - row * 16
        if index == 1:
            x = 5 if overlap else x + move
        contents.append(f'q 14 0 0 16 {x} {y} cm /Tile{index} Do Q\n'.encode('ascii'))
    document.xref_set_key(page.xref, 'Resources', f'<< /XObject << {" ".join(resources)} >> >>')
    stream = document.get_new_xref()
    document.update_object(stream, '<< >>')
    document.update_stream(stream, b''.join(contents) + extra_command)
    document.xref_set_key(page.xref, 'Contents', f'{stream} 0 R')
    return document


class NativeImageGridTests(unittest.TestCase):
    def read(self, page, crop=None, *, tile_limit=500, page_limit=4_000, scale_limit=4):
        return read_native_image_grid(
            page, page.rect if crop is None else crop, fitz, max_tile_pixels=tile_limit,
            max_page_pixels=page_limit, max_pixels_per_point=scale_limit,
        )

    def test_native_samples_join_exactly_across_both_axes(self):
        with make_grid() as document:
            grid = self.read(document[0])
            self.assertEqual((48, 40), (grid.width, grid.height))
            self.assertEqual((5, 7, 33, 39), grid.bounds)
            red = fitz.Pixmap(fitz.csGRAY, fitz.Pixmap(fitz.csRGB, 1, 1, b'\xc8\x0a\x1e', False)).samples[0]
            expected = bytearray([255] * (48 * 40))
            for y in range(7, 33):
                expected[y * 48 + 7] = expected[y * 48 + 41] = red
            for y in (7, 32):
                expected[y * 48 + 7:y * 48 + 42] = bytes([red] * 35)
            self.assertEqual(expected, grid.samples)

    def test_trace_compares_one_closed_shape_in_physical_coordinates(self):
        with make_grid() as document:
            page = document[0]
            with patch.object(pdf_mixed_visibility, '_MAX_TRACE_PIXELS', 500):
                tracer = MixedPageImages(document.tobytes(), fitz)
                self.addCleanup(tracer.close)
                with patch.object(tracer, '_sample_windows', side_effect=AssertionError('used rendered windows')):
                    paths, warnings = tracer.trace(page, page.rect, 72, 500, page.rotation_matrix, [])
            self.assertEqual([], warnings)
            self.assertEqual(1, len(paths))
            self.assertEqual(paths[0][0], paths[0][-1])
            self.assertAlmostEqual(5 + 7.5 * 14 / 24, min(p['x'] for p in paths[0]))
            self.assertAlmostEqual(5 + 41.5 * 14 / 24, max(p['x'] for p in paths[0]))
            self.assertAlmostEqual(52 - (7 + 32.5 * 16 / 20), min(p['y'] for p in paths[0]))
            self.assertAlmostEqual(52 - (7 + 7.5 * 16 / 20), max(p['y'] for p in paths[0]))

    def test_uncertain_geometry_or_non_grid_paint_is_rejected(self):
        for options in (
            {'move': 0.01}, {'overlap': True}, {'missing': True},
            {'extra_command': b'0 0 3 3 re f'},
            {'extra_command': b'q 0 0 3 3 re W n Q'},
            {'image_key': '/Interpolate true'}, {'image_key': '/Decode [1 0 1 0 1 0]'},
        ):
            with self.subTest(options=options), make_grid(**options) as document:
                self.assertIsNone(self.read(document[0]))

    def test_unsupported_crop_annotation_rotation_and_budgets_are_rejected(self):
        with make_grid() as document:
            page = document[0]
            self.assertIsNone(self.read(page, fitz.Rect(5.1, 0, 40, 52)))
            self.assertIsNone(self.read(page, tile_limit=479))
            self.assertIsNone(self.read(page, page_limit=1919))
            self.assertIsNone(self.read(page, scale_limit=1.7))
            page.set_rotation(90)
            self.assertIsNone(self.read(page))
            page.set_rotation(0)
            page.add_rect_annot(fitz.Rect(5, 7, 10, 12))
            self.assertIsNone(self.read(page))
        with make_grid() as document:
            page = document[0]
            page.set_mediabox(fitz.Rect(0, 0, 30, 52))
            self.assertIsNone(self.read(page, fitz.Rect(0, 0, 40, 52)))

    def test_invalid_flate_cannot_allocate_more_than_the_declared_tile(self):
        with make_grid() as document:
            page = document[0]
            image = page.get_images()[0][0]
            document.update_stream(image, b'\xff' * (TILE_WIDTH * TILE_HEIGHT * 3 + 1))
            self.assertIsNone(self.read(page))

    def test_rejected_geometry_keeps_the_render_window_failure(self):
        with make_grid(move=0.01) as document:
            page = document[0]
            tracer = MixedPageImages(document.tobytes(), fitz)
            self.addCleanup(tracer.close)
            with patch.object(pdf_mixed_visibility, '_MAX_TRACE_PIXELS', 500), patch.object(
                tracer, '_sample_windows', side_effect=ValueError('分块边缘的采样不一致'),
            ) as render:
                with self.assertRaisesRegex(ValueError, '分块边缘的采样不一致'):
                    tracer.trace(page, page.rect, 72, 500, page.rotation_matrix, [])
                render.assert_called_once()


if __name__ == '__main__':
    unittest.main()
