"""同处两圈与真正独立裁片的反例。全用合成坐标，不提交用户纸样。"""
import copy
import math
import unittest
from app.services.pattern_layout.source_family import source_families, union_fragments


def shape(identifier, box, edge, labels=('a','b','c','d'), *, angle=0, shared=()):
    x, y, w, h = box
    c, s = math.cos(angle), math.sin(angle)
    def turn(u, v):
        return [750 + c*u - s*v, 380 + s*u + c*v]
    points = [turn(u,v) for u,v in ((x,y),(x+w,y),(x+w,y+h),(x,y+h),(x,y))]
    return dict(id=identifier, outer=points, status='closed_shell', text_ids=[],
                fragments=[dict(path_id=p, segment_index=i, t0=0, t1=1)
                           for p in [edge,*labels] for i in range(4)],
                source_closed_path_ids=[edge,*shared])


class FamilyTests(unittest.TestCase):
    def test_two_labelled_contours_share_one_edge_without_changing_their_sources(self):
        for theta in (0, .62, 2.45, -1.57):
            larger = shape('body', (1, 0, 100, 330), 'A', angle=theta)
            smaller = shape('stitch', (11, 12, 90.02, 302), 'B', angle=theta)
            original = copy.deepcopy([smaller, larger])
            self.assertEqual(source_families([smaller,larger]), {'body':'stitch'})
            self.assertEqual(source_families([larger,smaller]), {'body':'stitch'})
            self.assertEqual([smaller,larger],original)

    def test_other_sizes_sparse_intersection_and_three_candidates_stay_separate(self):
        outer = shape('L',(0,0,100,250),'A')
        inner = shape('M',(10,10,90,230),'B')
        for other in [
            shape('separate',(5,5,90,240),'B'),
            shape('beside',(98,0,90,250),'B'),
            shape('offset',(5,0,100,250),'B'),
            shape('other marks',(10,10,90,230),'B',labels=('a','z','y','f')),
            shape('duplicate',(0,0,100,250),'B'),
            shape('short',(55,75,45,100),'B'),
            dict(inner, text_ids=['native-label']),
        ]:
            self.assertEqual(source_families([outer,other]),{},other['id'])
        self.assertEqual(source_families([outer,inner,shape('S',(18,18,82,200),'C')]),{})

    def test_union_keeps_gaps_order_pen_and_partial_endpoints(self):
        paths = [{'id':'edge','points':[[0,1],[100,1]],'segment_styles':[{'pen':2}]},
                 {'id':'text','points':[[30,4],[30,9]],'segment_styles':[{'pen':7}]}]
        def frag(p,a,b):
            return dict(path_id=p,segment_index=0,t0=a,t1=b)
        result=union_fragments({p['id']:(i,p) for i,p in enumerate(paths)},
            [frag('text',0,.4),frag('edge',0,.6),frag('edge',.2,.75),frag('edge',.8,1)],{'text'})
        self.assertEqual([(f['path_id'],f['t0'],f['t1']) for f in result],
                         [('edge',0,.75),('edge',.8,1),('text',0,1)])
        self.assertEqual((result[0]['b'],result[1]['a']),([75,1],[80,1]))
        self.assertEqual(result[-1]['style'],{'pen':7})

    def test_no_claim_when_protrusion_crosses_a_neighbour(self):
        from app.services.pattern_layout_variants import recognize_with_variants
        outer = [(0,0),(100,0),(100,250),(0,250),(0,0)]
        inner = [(10,10),(100.025,10),(100.025,145),(105,150),(100.025,155),
                 (100.025,240),(10,240),(10,10)]
        ink = [[(20+i*6,100),(21+i*6,104),(22+i*6,100),(23+i*6,104)] for i in range(4)]
        def pline(points):
            return 'PU%s;PD%s;' % (','.join(str(round(x*40)) for x in points[0]),
                                    ','.join(str(round(x*40)) for p in points[1:] for x in p))
        for x in (100.025, 102, 108):
            neighbour = [(x,120),(x+40,120),(x+40,190),(x,190),(x,120)]
            raw = ('IN;SP1;' + ''.join(map(pline,[outer,inner,neighbour,*ink]))+'PU;SP0;').encode()
            result = recognize_with_variants(raw, recognition_mode='relaxed',
                                             include_research_audits=False, include_full_support_audit=False)
            combined = [p for p in result['pieces'] if p.get('inner_candidate_id')]
            self.assertEqual(len(combined),int(x>105),x)

    def test_crossing_mark_must_not_claim_a_neighbour_with_a_small_gap(self):
        from app.services.pattern_layout_variants import recognize_with_variants
        for second in ('PU4040,0;PD8040,0,8040,4000,4040,4000,4040,3;',
                       'PU4040,0;PD8040,0,8040,3997;PU8040,4000;PD4040,4000,4040,3;'):
            raw = ('IN;SP1;PU0,0;PD4000,0,4000,4000,0,4000,0,0;' + second +
                   'PU3880,2000;PD4120,2000;PU;SP0;').encode()
            result = recognize_with_variants(raw, recognition_mode='relaxed')
            self.assertFalse(any(p.get('parent_candidate_id')=='P001'
                                 and any(i['code']=='source_crossing_mark_retained' for i in p['issues'])
                                 for p in result['pieces']))

    def test_near_closed_neighbour_blocks_both_protrusion_and_whole_arrow(self):
        from app.services.pattern_layout_variants import recognize_with_variants
        def pline(points):
            return 'PU%s;PD%s;' % (','.join(str(round(x*40)) for x in points[0]),
                                    ','.join(str(round(x*40)) for p in points[1:] for x in p))
        def select(lines):
            data = ('IN;SP1;'+''.join(map(pline, lines))+'PU;SP0;').encode()
            return recognize_with_variants(data, recognition_mode='relaxed')['pieces']
        for gap in (.075, .5):
            outer = [(0,0),(100,0),(100,250),(0,250),(0,0)]
            inner = [(10,10),(100.025,10),(100.025,145),(105,150),(100.025,155),
                     (100.025,240),(10,240),(10,10)]
            ink = [[(20+i*6,100),(21+i*6,104),(22+i*6,100),(23+i*6,104)] for i in range(8)]
            for x in (102,108):
                other = [(x,120),(x+40,120),(x+40,190),(x,190),(x,120+gap)]
                items = select([outer,inner,other,*ink,[(102.75,149.5),(103.5,150.5),(104.25,149.5)]])
                self.assertEqual(any(p.get('inner_candidate_id') for p in items),x>105)
            near = [(101,40),(110,40),(110,60),(101,60),(101,40+gap)]
            items = select([outer,near,[(50,50),(125,50)],[(115,45),(125,50),(115,55)]])
            self.assertFalse(any(p.get('parent_candidate_id')=='P001' and
                                 any(f['path_id']=='shape-4' for f in p['fragments']) for p in items))

    def test_unclosed_neighbour_is_not_an_invitation_to_cross_a_long_line(self):
        from app.services.pattern_layout_variants import recognize_with_variants
        for gap in (48,72):
            raw = ('IN;SP1;PU0,0;PD4000,0,4000,4000,0,4000,0,0;'
                   f'PU4040,0;PD8040,0,8040,4000,4040,4000,4040,{gap};'
                   'PU3880,2000;PD4120,2000;PU;SP0;').encode()
            result = recognize_with_variants(raw, recognition_mode='relaxed')
            self.assertFalse(any(p.get('parent_candidate_id')=='P001' and
                                 any(i['code']=='source_crossing_mark_retained' for i in p['issues'])
                                 for p in result['pieces']))
