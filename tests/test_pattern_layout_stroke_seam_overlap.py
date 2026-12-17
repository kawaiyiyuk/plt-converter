"""Short collinear overlaps should recover a reviewable contour and keep all source lines."""
import unittest

from app.services.pattern_layout_api import export_project, recognize_source
from app.services.plt_parser import parse_plt


JOINED_ISSUE = 'source_strokes_joined_for_recognition'
STROKE_IDS = {'shape-1', 'shape-2', 'shape-3'}


def three_stroke_outline(overlap_units=2, *, self_crossing=False, competing_endpoint=False, overlap_at_closure=False):
    """A 100 × 60 mm outline with one overlap and a separate 0.05 mm gap."""
    strokes = [
        f'PU0,0;PD{2400 + overlap_units},0;',
        'PU2400,0;PD4000,0,4000,2400;',
        'PU4000,2400;PD0,2400,0,2;',
    ]
    if self_crossing:
        strokes[2] = 'PU4000,2400;PD500,500,3600,500,0,2400,0,2;'
    if overlap_at_closure:
        strokes = strokes[1:] + strokes[:1]
    if competing_endpoint:
        strokes.append('PU2401,0;PD2401,-900;')
    return ('IN;SP1;PA;' + ''.join(strokes) + 'PU;PG;').encode()


def joined_alternatives(result):
    return [
        candidate for candidate in result['pieces']
        if any(issue['code'] == JOINED_ISSUE for issue in candidate.get('issues', []))
    ]


def original_paths(raw):
    return [
        [(point['x'], point['y']) for point in shape['points']]
        for shape in parse_plt(raw, projection=True)['shapes'] if shape['type'] == 'path'
    ]


def relative_segments(paths):
    x_min = min(x for path in paths for x, _ in path)
    y_min = min(y for path in paths for _, y in path)
    shifted = [[(round(x - x_min, 6), round(y - y_min, 6)) for x, y in path] for path in paths]
    return [tuple(sorted((a, b))) for path in shifted for a, b in zip(path, path[1:])]


class StrokeSeamOverlapTests(unittest.TestCase):
    def test_short_overlap_recovers_all_three_strokes_and_exports_the_original_segments(self):
        raw = three_stroke_outline()
        source_paths = original_paths(raw)
        self.assertEqual(len(source_paths), 3)
        for mode in ('strict', 'relaxed'):
            with self.subTest(mode=mode):
                result = recognize_source(raw, recognition_mode=mode)
                candidates = joined_alternatives(result)
                self.assertEqual(len(candidates), 1)
                candidate = candidates[0]
                self.assertEqual(candidate['status'], 'independent_source_contour_needs_review')
                self.assertEqual(set(candidate['source_closed_path_ids']), STROKE_IDS)
                self.assertFalse(candidate['semantic_piece_verified'])
                self.assertEqual([path['raw_points'] for path in result['paths']],
                                 [[list(point) for point in path] for path in source_paths])
                self.assertCountEqual(
                    [(f['path_id'], f['segment_index'], f['t0'], f['t1']) for f in candidate['fragments']],
                    [
                        (f'shape-{index}', segment, 0, 1)
                        for index, path in enumerate(source_paths, start=1)
                        for segment in range(len(path) - 1)
                    ],
                )

                exported = export_project(raw, {
                    'schema_version': 1,
                    'source_sha256': result['source']['sha256'],
                    'candidates': [candidate],
                    'placements': [{'piece_id': candidate['id'], 'x': 0, 'y': 0}],
                    'acknowledged_source_warnings': result['source']['warnings'],
                })
                self.assertCountEqual(relative_segments(original_paths(exported)), relative_segments(source_paths))

    def test_strict_threshold_also_allows_overlap_at_the_closing_join(self):
        # Four plotter units are exactly 0.1 mm.
        result = recognize_source(three_stroke_outline(4, overlap_at_closure=True), recognition_mode='strict')
        self.assertEqual([set(c['source_closed_path_ids']) for c in joined_alternatives(result)], [STROKE_IDS])

    def test_overlap_beyond_each_modes_tolerance_is_rejected(self):
        for mode, overlap_units in (('strict', 5), ('relaxed', 41)):
            with self.subTest(mode=mode, overlap_units=overlap_units):
                result = recognize_source(three_stroke_outline(overlap_units), recognition_mode=mode)
                self.assertEqual(joined_alternatives(result), [])

    def test_strict_mode_does_not_guess_at_competing_endpoints(self):
        raw = three_stroke_outline(competing_endpoint=True)
        self.assertEqual(joined_alternatives(recognize_source(raw, recognition_mode='strict')), [])

    def test_recovered_join_does_not_replace_existing_short_tip_alternative(self):
        raw = (b'IN;SP1;PA;PU0,-80;PD0,0,4000,0,4000,2400,0,2400,0,2;'
               b'PU0,4;PD0,1,-40,0,-40,-80,0,-80;PU;PG;')
        for mode in ('strict', 'relaxed'):
            with self.subTest(mode=mode):
                result = recognize_source(raw, recognition_mode=mode)
                by_id = {candidate['id']: candidate for candidate in result['pieces']}
                self.assertIn('S-shape-1', by_id)
                tip = by_id['S-shape-1']
                self.assertEqual(tip['source_closed_path_ids'], ['shape-1'])
                self.assertEqual(tip['issues'][0]['code'], 'source_short_tip_separated_for_recognition')
                self.assertEqual([(f['segment_index'], f['t0'], f['t1']) for f in tip['fragments']
                                  if f['path_id'] == 'shape-1'], [(i, 0, 1) for i in range(5)])
                self.assertEqual(set(by_id['SJ-shape-1']['source_closed_path_ids']), {'shape-1', 'shape-2'})

    def test_relaxed_does_not_straighten_a_large_overlap(self):
        self.assertEqual(joined_alternatives(recognize_source(
            three_stroke_outline(5), recognition_mode='relaxed')), [])

    def test_short_overlap_does_not_hide_a_real_self_crossing(self):
        raw = three_stroke_outline(self_crossing=True)
        for mode in ('strict', 'relaxed'):
            with self.subTest(mode=mode):
                self.assertEqual(joined_alternatives(recognize_source(raw, recognition_mode=mode)), [])


if __name__ == '__main__':
    unittest.main()
