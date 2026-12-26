"""回归说明页的填充底色、有用的浅色图形和遮挡关系。"""
from collections import Counter
import unittest

import pymupdf as fitz
from shapely import LineString, box, union_all

from app.services.pdf_to_plt import convert_pdf_to_plt
from app.services.plt_parser import parse_plt


_WIDTH, _HEIGHT = 300, 400
_BANDS = ((25, 120, 275, 150), (25, 176, 275, 206), (25, 232, 275, 262))
_LIGHT = (0.997, 0.997, 0.997)
_UNRELATED = (25, 308, 275, 338)


def _source(*, missing=''):
    """生成带同形底色、复用相同排版的原生双行说明和另页裁片的 PDF。"""
    with fitz.open() as doc:
        page = doc.new_page(width=_WIDTH, height=_HEIGHT)
        heading = 'Pattern information' if missing == 'heading' else 'Sewing instructions'
        page.insert_text((25, 32), heading, fontsize=12)
        page.insert_text((25, 57), 'Read each instruction before working.', fontsize=9)
        page.insert_text((25, 74), 'Keep your printed copy at the original scale.', fontsize=9)
        page.draw_line((25, 93), (275, 93))
        for i, (x0, y0, x1, y1) in enumerate(_BANDS):
            # 早绘穿线由填充遮住中段，后绘表格线仍应输出。
            page.draw_line((10, y0 + 5), (290, y0 + 5))
            page.draw_rect((x0, y0, x1, y1), color=(0.95,) * 3 if i == 0 and missing == 'stroke' else None,
                           fill=_LIGHT, fill_opacity=0.9 if i == 0 and missing == 'opaque' else 1)
            page.draw_rect((31, y0 + 5, 35, y0 + 9))
            page.insert_text((43, y0 + 12), 'Step', fontsize=8)
            page.insert_text((83, y0 + 12), 'Match your marked corners.', fontsize=8)
            if missing != 'second_line':
                page.insert_text((83, y0 + 24), 'Pin before sewing.', fontsize=8)
            page.draw_line((195, y0 + 23), (258, y0 + 23))
        page.draw_rect(_UNRELATED, color=None, fill=_LIGHT)
        if missing == 'neighbour_fill':
            page.draw_rect((265, 139, 280, 165), color=None, fill=(0.98,) * 3)
        if missing == 'orthogonal_page':
            page.draw_line((20, 290), (50, 280))
        pattern = doc.new_page(width=_WIDTH, height=_HEIGHT)
        vertices = [(30, 45), (48, 63), (70, 59), (85, 80), (75, 90), (30, 45)]
        pattern.draw_polyline(vertices if missing != 'pattern_page' else [(30, 45), (30, 90), (75, 90)])
        pattern.draw_rect(_UNRELATED, color=None, fill=_LIGHT)
        return doc.tobytes()


def _convert(source, *, simple_mode=True, independent=True, enabled_pages=None):
    """经过正式转换并回读实际 HPGL 落笔，将相邻重复点从路径首尾比较中去除。"""
    options = {'units_per_inch': 7200, 'columns': 2, 'simple_mode': simple_mode}
    if enabled_pages is not None:
        options['enabled_pages'] = enabled_pages
    output, layout = convert_pdf_to_plt(source, options, merge_over_limit=True,
                                       independent_tool=independent, physical_vector_paths=True)
    paths = []
    for shape in parse_plt(output)['shapes']:
        points = [(point['x'] / 100, point['y'] / 100) for point in shape['points']]
        paths.append(tuple(p for i, p in enumerate(points) if i == 0 or p != points[i - 1]))
    return Counter(paths), layout


def _span(path):
    """读取落笔在输出坐标中的上下左右界。"""
    xs, ys = zip(*path)
    return min(xs), min(ys), max(xs), max(ys)


def _plot_bounds(rect, page_offset=0):
    """把未旋转测试页的矩形换算成 HPGL 坐标方向。"""
    x0, y0, x1, y1 = rect
    return x0 + page_offset, _HEIGHT - y1, x1 + page_offset, _HEIGHT - y0


class PdfNoteBackgroundTest(unittest.TestCase):
    def test_independent_simple_conversion_only_omits_decorative_edges(self):
        source = _source()
        baseline, other_tool = _convert(source, independent=False)
        simplified, layout = _convert(source)
        ordinary, _ = _convert(source, simple_mode=False)
        self.assertEqual(layout['simplification']['by_kind'], {'note_background': 3})
        self.assertEqual(other_tool['simplification']['by_kind'], {})
        self.assertFalse(simplified - baseline)
        removed = list((baseline - simplified).elements())
        self.assertEqual(sorted(map(_span, removed)), sorted(map(_plot_bounds, _BANDS)))
        self.assertTrue(all(len(p) == 5 and p[0] == p[-1] for p in removed))
        self.assertGreater(sum(simplified.values()), sum(ordinary.values()))  # 原生正文继续输出。
        self.assertTrue(set(removed).issubset(ordinary))
        for bounds in (_plot_bounds(_UNRELATED), _plot_bounds(_UNRELATED, _WIDTH)):
            self.assertIn(bounds, [_span(path) for path in simplified])
        for x0, y0, x1, _ in _BANDS:
            self.assertIn(((10, _HEIGHT - y0 - 5), (x0, _HEIGHT - y0 - 5)), simplified)
            self.assertIn(((x1, _HEIGHT - y0 - 5), (290, _HEIGHT - y0 - 5)), simplified)
            self.assertIn(((195, _HEIGHT - y0 - 23), (258, _HEIGHT - y0 - 23)), simplified)

    def test_missing_independent_evidence_preserves_the_fill(self):
        for missing in ('heading', 'second_line', 'orthogonal_page', 'pattern_page', 'unselected',
                        'stroke', 'opaque', 'neighbour_fill'):
            with self.subTest(missing=missing):
                source = _source(missing=missing)
                paths, layout = _convert(source, enabled_pages=[0] if missing == 'unselected' else None)
                self.assertEqual(layout['simplification']['by_kind'], {})
                if missing != 'neighbour_fill':
                    self.assertTrue(set(map(_plot_bounds, _BANDS)).issubset(map(_span, paths)))
                    continue
                # 相邻色块只遮住第一块的右下角。说明背景识别仍未启用，
                # 因此第一块其余外沿和后画色块的新外沿都应保留。
                first = box(*_plot_bounds(_BANDS[0])).boundary
                neighbour = box(*_plot_bounds((265, 139, 280, 165)))
                actual = union_all([LineString(path) for path in paths if len(path) >= 2])
                expected = first.difference(neighbour).union(neighbour.boundary)
                self.assertTrue(actual.covers(expected))
                self.assertTrue(actual.disjoint(LineString([(267, 250), (274, 250)])))
                self.assertTrue(set(map(_plot_bounds, _BANDS[1:])).issubset(map(_span, paths)))
