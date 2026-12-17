import copy
import unittest

from app.services.pattern_layout.crossing_marks import crossing_mark_paths


def _path(path_id, points, pen=1):
    return {'id': path_id, 'points': points, 'pen': pen}


def _group(group_id, points, refs, boundaries=()):
    return {
        'id': group_id,
        'outer': points,
        'fragments': [
            {'path_id': path, 'segment_index': idx, 't0': start, 't1': end}
            for path, idx, start, end in refs
        ],
        'source_closed_path_ids': boundaries,
    }


RECT = [(0, 0), (100, 0), (100, 100), (0, 100)]


class CrossingMarksTests(unittest.TestCase):
    def test_crossing_mark_requires_continuous_selected_inside_support(self):
        paths = [
            _path('notch', [(10, -1.75), (10, 1.75)]),
            _path('letter', [(20, -2), (21, 2), (22, -1), (23, 2), (24, -2)]),
            _path('bare', [(26, -1), (26, 2)]),
            _path('outside_only', [(30, -2), (30, 2)]),
            _path('thin_contact', [(40, -2), (40, 0.02)]),
            _path('tangent', [(50, 0), (54, 0)]),
            _path('unrelated', [(67, -1), (70, -1)]),
            _path('long_unmarked', [(83, -13), (83, 91)]),
        ]
        group = _group('panel', RECT, [
            ('notch', 0, .5, 1), ('letter', 0, .5, 1), ('letter', 1, 0, .66),
            ('outside_only', 0, 0, .4), ('thin_contact', 0, .99, 1),
            ('tangent', 0, 0, 1), ('long_unmarked', 0, .125, 1),
        ])
        baseline = copy.deepcopy((paths, group))
        assert crossing_mark_paths(paths, [group], set()) == {'panel': {'notch', 'letter'}}
        assert (paths, group) == baseline


    def test_connected_arrow_recovers_both_heads_and_bounded_shaft_in_any_direction(self):
        # 原轴一端现在整头在轮廓外，另一头只有双翼端点在内。
        for reflect in (1, -1):
            def rotated(points):
                return [(reflect * y, x) for x, y in points]

            paths = [
                _path('shaft', rotated([(50, -26), (50, 110)])),
                _path('above', rotated([(40, -9), (50, -26), (60, -9)])),
                _path('below_left', rotated([(50, 110), (40, 93)])),
                _path('below_right', rotated([(50, 110), (60, 93)])),
                _path('stray', rotated([(49.7, -26), (47, -24)])),
                _path('same_place_different_pen', rotated([(50, -26), (42, -12)]), pen=2),
            ]
            group = _group('panel', rotated(RECT), [
                ('shaft', 0, 26 / 136, 126 / 136),
                ('below_left', 0, 10 / 17, 1), ('below_right', 0, 10 / 17, 1),
            ])
            assert crossing_mark_paths(paths, [group], set()) == {
                'panel': {'shaft', 'above', 'below_left', 'below_right'},
            }


    def test_ambiguous_and_protected_paths_stay_unassigned(self):
        paths = [
            _path('nearby_piece', [(53, 12), (53, 9)]),
            _path('same_support', [(45, -2), (45, 2)]),
            _path('frame_path', [(35, -2), (35, 2)]),
            _path('piece_source', [(25, -2), (25, 2)]),
            _path('border_only', [(60, 0), (60, 3)]),
        ]
        left = _group('left', RECT, [
            ('nearby_piece', 0, 0, 1), ('same_support', 0, .5, 1), ('frame_path', 0, .5, 1),
            ('piece_source', 0, .5, 1), ('border_only', 0, 0, 1),
        ], boundaries=['piece_source'])
        overlap = _group('overlap', [(41, -5), (46, -5), (46, 5), (41, 5)], [
            ('same_support', 0, 0, 1),
        ])
        tiny = _group('nearby', [(50, 9), (55, 9), (55, 13), (50, 13)], [
            ('nearby_piece', 0, 0, 1),
        ])
        assert crossing_mark_paths(paths, [left, overlap, tiny], {'frame_path'}) == {}


    def test_small_disconnected_letter_stroke_needs_local_selected_strokes(self):
        paths = [
            _path('stroke_left', [(20, 1), (20, -2)]),
            _path('stroke_right', [(23, -2), (23, 1)]),
            _path('bar', [(19.8, -2.4), (23.2, -2.4)]),
            _path('unrelated', [(30, -2.4), (33, -2.4)]),
            _path('wrong_pen', [(20, -3), (23, -3)], pen=2),
        ]
        group = _group('panel', RECT, [
            ('stroke_left', 0, 0, 1 / 3), ('stroke_right', 0, 2 / 3, 1),
        ])
        assert crossing_mark_paths(paths, [group], set()) == {
            'panel': {'stroke_left', 'stroke_right', 'bar'},
        }


    def test_arrow_without_confirmed_matching_geometry_cannot_restore_a_long_line(self):
        paths = [
            _path('shaft', [(50, -26), (50, 110)]),
            _path('unbalanced', [(40, -9), (50, -26), (65, -25)]),
            _path('opposite', [(40, 93), (50, 110), (60, 93)]),
        ]
        group = _group('panel', RECT, [
            ('shaft', 0, 26 / 136, 126 / 136),
            ('opposite', 0, 0, 7 / 17), ('opposite', 1, 10 / 17, 1),
        ])
        assert crossing_mark_paths(paths, [group], set()) == {}

    def test_shared_slot_and_tiny_penetration_into_neighbor_are_ambiguous(self):
        paths = [
            _path('shared_slot', [(0, 30), (0, 32), (1.5, 32)]),
            _path('penetration', [(-1.01, 40), (2, 40)]),
            _path('unrelated', [(12, 2), (12, -1)]),
        ]
        main = _group('main', RECT, [
            ('shared_slot', 0, 0, 1), ('shared_slot', 1, 0, 1),
            ('penetration', 0, 1.01 / 3.01, 1), ('unrelated', 0, 0, 2 / 3),
        ])
        edge_neighbor = _group('edge', [(0, 25), (0, 35), (-10, 35), (-10, 25)], [])
        thin_neighbor = _group('thin', [(-2, 38), (-1, 38), (-1, 42), (-2, 42)], [])
        assert crossing_mark_paths(paths, [main, edge_neighbor, thin_neighbor], set()) == {
            'main': {'unrelated'},
        }

    def test_dense_wings_at_shaft_endpoint_are_ambiguous(self):
        paths = [
            _path('shaft', [(50, -20), (50, 86)]),
            _path('head', [(40, -3), (50, -20), (60, -3)]),
        ]
        paths.extend(
            _path(f'near_tip_{index}', [(50, -20), (58 + index / 100, -4)])
            for index in range(110)
        )
        main = _group('main', RECT, [('shaft', 0, 20 / 106, 1)])
        assert crossing_mark_paths(paths, [main], set()) == {}

    def test_wholly_inside_axis_can_anchor_an_arrow_with_crossing_wing(self):
        paths = [
            _path('shaft', [(3, 22), (3, 87)]),
            _path('head', [(-7, 39), (3, 22), (13, 39)]),
        ]
        main = _group('main', RECT, [('shaft', 0, 0, 1), ('head', 0, .7, 1), ('head', 1, 0, 1)])
        assert crossing_mark_paths(paths, [main], set()) == {'main': {'head'}}

    def test_a_borrowed_outside_interval_in_another_group_stays_unchanged(self):
        paths = [_path('borrowed', [(30, -2), (30, 2)])]
        main = _group('main', RECT, [('borrowed', 0, .5, 1)])
        other = _group('other', [(110, 0), (130, 0), (130, 100), (110, 100)], [
            ('borrowed', 0, 0, .3),
        ])
        assert crossing_mark_paths(paths, [main, other], set()) == {}

    def test_short_arrow_recovers_two_narrow_wings_and_only_its_source_path(self):
        paths = [
            _path('axis', [(55, 20), (55, -6)], pen=2),
            _path('head', [(53, 0), (55, -6), (57, 0)], pen=2),
            _path('far_line', [(3, -24), (95, -24)], pen=2),
        ]
        left = _group('panel', RECT, [('axis', 0, 0, 20 / 26)])
        assert crossing_mark_paths(paths, [left], set()) == {'panel': {'axis', 'head'}}

    def test_small_v_notch_has_two_exact_joints_on_same_edge(self):
        paths = [
            _path('notch', [(20, 100), (22, 104), (24, 100)], pen=3),
            _path('off_edge', [(30, 100), (32, 104), (34, 100.01)], pen=3),
            _path('different_edges', [(0, 98), (-2, 102), (2, 100)], pen=3),
            _path('unbalanced', [(40, 100), (40.1, 104), (44, 100)], pen=3),
            _path('large', [(50, 100), (53, 111), (56, 100)], pen=3),
            _path('contested', [(65, 100), (67, 104), (69, 100)], pen=3),
            _path('fully_present', [(75, 100), (77, 104), (79, 100)], pen=3),
        ]
        owner = _group('panel', RECT, [('fully_present', 0, 0, 1), ('fully_present', 1, 0, 1)])
        neighbor = _group('neighbor', [(60, 103), (70, 103), (70, 120), (60, 120)], [])
        assert crossing_mark_paths(paths, [owner, neighbor], set()) == {'panel': {'notch'}}

    def test_v_notch_on_a_blank_piece_keeps_the_exact_original_stroke(self):
        notch = _path('notch', [(20, 100), (22, 104), (24, 100)])
        assert crossing_mark_paths([notch], [_group('panel', RECT, [])], set()) == {
            'panel': {'notch'},
        }

    def test_short_single_wing_anchors_a_small_adjacent_note(self):
        paths = [
            _path('note', [(101.7, 48.3), (101.7, 46.6), (102.3, 47.8), (102.9, 46.6), (102.9, 48.3)]),
            _path('shaft', [(51.725, 50), (102.9, 50)]),
            _path('wing', [(97.875, 49.125), (102.9, 50)]),
            _path('opposite_side', [(101.7, 51.7), (101.7, 53.4), (102.3, 52.2),
                                    (102.9, 53.4), (102.9, 51.7)]),
        ]
        main = _group('panel', RECT, [('shaft', 0, 0, 48.275 / 51.175),
                                     ('wing', 0, 0, 2.125 / 5.025)])
        assert crossing_mark_paths(paths, [main], set()) == {'panel': {'note', 'shaft', 'wing'}}

    def test_single_wing_requires_its_own_inside_source_ref(self):
        paths = [
            _path('shaft', [(51.725, 50), (102.9, 50)]),
            _path('wing', [(97.875, 49.125), (102.9, 50)]),
        ]
        main = _group('panel', RECT, [('shaft', 0, 0, 48.275 / 51.175)])
        assert crossing_mark_paths(paths, [main], set()) == {}

    def test_isolated_outside_marks_near_inside_strokes_are_not_assigned_to_nearest_piece(self):
        # Mirrors S07/S12: a small cluster just outside one edge, drawn in
        # adjacent plotter order to strokes that stay wholly inside, with no
        # crossing support, arrow pairing or continuity evidence.
        paths = [
            _path('inside_a', [(88, 20), (98, 20)]),
            _path('inside_b', [(88, 22), (98, 22)]),
            _path('outside_1', [(100.9, 20.5), (101.2, 19.6), (101.9, 18.9)]),
            _path('outside_2', [(101.1, 21.0), (101.4, 22.2)]),
            _path('outside_3', [(101.5, 19.2), (102.5, 19.5), (103.1, 20.1)]),
        ]
        # Another piece edge keeps the cluster near two outlines; neither claims it.
        neighbour = _group('neighbour', [(104, 0), (120, 0), (120, 100), (104, 100)], [])
        main = _group('panel', RECT, [('inside_a', 0, 0, 1), ('inside_b', 0, 0, 1)])
        assert crossing_mark_paths(paths, [main, neighbour], set()) == {}

    def test_crossing_support_still_anchors_nearby_outside_strokes(self):
        # Same local layout as above, but two selected strokes really cross
        # the edge with inside support; the adjacent outside note follows them.
        paths = [
            _path('crossing', [(90, 30), (102, 30)]),
            _path('crossing_two', [(90, 32), (102, 32)]),
            _path('note_a', [(101.4, 31.2), (101.4, 29.2), (102.0, 30.6)]),
            _path('note_b', [(102.4, 29.4), (102.4, 31.2), (103.0, 30.2)]),
        ]
        main = _group('panel', RECT, [('crossing', 0, 0, 10 / 12), ('crossing_two', 0, 0, 10 / 12)])
        assert crossing_mark_paths(paths, [main], set()) == {
            'panel': {'crossing', 'crossing_two', 'note_a', 'note_b'},
        }
