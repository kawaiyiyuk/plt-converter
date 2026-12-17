"""Recovered outlines preserve the drawing and remain reviewable alternatives."""
import unittest

from shapely.geometry import Polygon

from app.services.pattern_layout_api import export_project, recognize_source, source_paths


RECOVERED = 'source_outer_boundary_recovered'
NESTED_CHAINS = (
    b'PU0,1;PD0,100,0,2400,2000,2400;'
    b'PU2001,2400;PD4000,2400,4000,100,4000,1;'
    b'PU0,1;PD0,150,200,1800,2000,1800;'
    b'PU2001,1800;PD3800,1800,4000,150,4000,1;'
    b'PU0,0;PD1800,0,4000,0;'
)


def recovered(result):
    return [piece for piece in result['pieces']
            if any(issue['code'] == RECOVERED for issue in piece.get('issues', []))]


def recognize(strokes, mode):
    return recognize_source(b'IN;SP1;PA;' + strokes + b'PU;PG;', recognition_mode=mode)


class OuterRecoveryTests(unittest.TestCase):
    def test_returns_to_same_vertex_over_a_nearly_retraced_mark(self):
        strokes = (
            b'PU0,0;PD4000,0,4000,1200,3800,1200,3800,1100,3799,1300,3800,1200,'
            b'4000,1200,4000,2400,0,2400,0,0;PU1000,600;PD1800,600;'
        )
        strict = recognize(strokes, 'strict')
        relaxed = recognize(strokes, 'relaxed')
        self.assertEqual(recovered(strict), [])
        self.assertEqual([p['source_closed_path_ids'] for p in recovered(relaxed)], [['shape-1']])
        candidate = recovered(relaxed)[0]
        self.assertEqual(Polygon(candidate['outer']).area, 6000)
        self.assertEqual([p for p in relaxed['pieces'] if p is not candidate], strict['pieces'])
        self.assertEqual(relaxed['paths'], strict['paths'])
        self.assertEqual(relaxed['auxiliary'], strict['auxiliary'])
        self.assertCountEqual(
            [(f['path_id'], f['segment_index'], f['t0'], f['t1']) for f in candidate['fragments']],
            [(p['id'], i, 0.0, 1.0) for p in strict['paths'] for i in range(len(p['points']) - 1)],
        )

    def test_repairs_a_local_seam_when_only_one_end_lies_on_the_next_segment(self):
        strokes = (
            b'PU0,0;PD2000,1;'
            b'PU1999,1;PD4000,1,4000,2400;'
            b'PU4000,2400;PD0,2400,0,1;'
        )
        self.assertEqual(recovered(recognize(strokes, 'strict')), [])
        candidates = recovered(recognize(strokes, 'relaxed'))
        self.assertEqual(len(candidates), 1)
        self.assertTrue(Polygon(candidates[0]['outer']).is_valid)
        self.assertEqual(set(candidates[0]['source_closed_path_ids']), {'shape-1', 'shape-2', 'shape-3'})
        self.assertEqual(len(candidates[0]['fragments']), 5)

    def test_a_real_loop_or_crossing_is_not_treated_as_a_retraced_mark(self):
        for strokes in (
            b'PU0,0;PD4000,0,4000,1200,3800,1100,3800,1300,4000,1200,4000,2400,0,2400,0,0;',
            b'PU0,0;PD2000,1;PU1999,1;PD4000,1,4000,2400;PU4000,2400;PD400,400,3600,450,0,2400,0,1;',
        ):
            with self.subTest(strokes=strokes):
                self.assertEqual(recovered(recognize(strokes, 'relaxed')), [])

    def test_two_nested_chains_can_use_the_same_proven_source_edge(self):
        strokes = NESTED_CHAINS + b'PU0,0;PD2200,0,4000,0;PU1200,600;LBmark\x03;'
        raw = b'IN;SP1;PA;' + strokes + b'PU;PG;'
        result = recognize_source(raw, recognition_mode='relaxed')
        outer, inner = sorted(recovered(result), key=lambda c: -Polygon(c['outer']).area)
        self.assertEqual(Polygon(outer['outer']).area, 6000)
        self.assertTrue(Polygon(outer['outer']).covers(Polygon(inner['outer'])))
        self.assertEqual([p['id'] for p in result['non_path_shapes']], outer['text_ids'])
        self.assertCountEqual(
            [(f['path_id'], f['segment_index'], f['t0'], f['t1']) for f in outer['fragments']],
            [(p['id'], i, 0.0, 1.0) for p in result['paths'] for i in range(len(p['points']) - 1)],
        )
        exported = export_project(raw, {
            'schema_version': 1, 'source_sha256': result['source']['sha256'], 'candidates': [outer],
            'placements': [{'piece_id': outer['id'], 'x': 0, 'y': 0}],
            'acknowledged_source_warnings': result['source']['warnings'],
        })
        parsed, exported_paths = source_paths(exported)
        self.assertEqual([s['text'] for s in parsed['shapes'] if s['type'] == 'text'], ['mark'])
        self.assertCountEqual(
            [tuple(sorted((tuple(a), tuple(b)))) for p in exported_paths
             for a, b in zip(p['points'], p['points'][1:])],
            [tuple(sorted((tuple(a), tuple(b)))) for p in result['paths']
             for a, b in zip(p['points'], p['points'][1:])],
        )

    def test_shared_edge_recovery_rejects_a_diverging_branch_or_different_base(self):
        for strokes in (
            NESTED_CHAINS + b'PU0,0;PD2200,0,4000,0;PU0,1;PD-500,800;',
            NESTED_CHAINS + b'PU0,0;PD2200,0,4000,0;PU0,1;PD0,140,-500,800;',
            NESTED_CHAINS + b'PU0,0;PD2200,0,4000,0;PU0,1;PD-600,801;',
            NESTED_CHAINS + b'PU0,0;PD2200,0,4000,0;PU0,1;PD-3,5,-600,801;',
            NESTED_CHAINS + b'PU0,0;PD2200,-100,4000,0;',
        ):
            with self.subTest(strokes=strokes):
                self.assertEqual(recovered(recognize(strokes, 'relaxed')), [])

    def test_recovered_frame_filter_is_independent_of_drawing_order(self):
        def rect(x, y, w, h):
            return (
                f'PU{x},{y};PD{x + w // 2},{y + 1};'
                f'PU{x + w // 2 - 1},{y + 1};PD{x + w},{y + 1},{x + w},{y + h};'
                f'PU{x + w},{y + h};PD{x},{y + h},{x},{y + 1};'
            ).encode()

        frame = rect(0, 0, 12000, 7000)
        first = rect(500, 500, 4000, 2400)
        second = rect(5500, 500, 5000, 5600)
        forward = recognize(frame + first + second, 'relaxed')
        reverse = recognize(second + first + frame, 'relaxed')
        for result in (forward, reverse):
            self.assertEqual(len(result['pieces']), 2)
        self.assertCountEqual(
            [p['bounds'] for p in recovered(forward)],
            [p['bounds'] for p in recovered(reverse)],
        )

    def test_only_supported_paths_within_one_plotter_unit_are_retained_in_full(self):
        strokes = (
            b'PU0,0;PD2000,1;PU1999,1;PD4000,1,4000,2400;PU4000,2400;PD0,2400,0,1;'
            b'PU100,400;PD100,500,-1,600;'
            b'PU-1,800;PD-1,900;'
            b'PU100,1000;PD100,1100,-2,1200;'
            b'PU-1,1400;PD1,1500;'
        )
        outer, = recovered(recognize(strokes, 'relaxed'))
        intervals = {}
        for fragment in outer['fragments']:
            key = (fragment['path_id'], fragment['segment_index'])
            intervals.setdefault(key, []).append((fragment['t0'], fragment['t1']))
        self.assertEqual(intervals['shape-4', 1], [(0.0, 1.0)])
        self.assertNotIn(('shape-5', 0), intervals)
        self.assertLess(intervals['shape-6', 1][0][1], 1.0)
        self.assertGreater(intervals['shape-7', 0][0][0], 0.0)


if __name__ == '__main__':
    unittest.main()
