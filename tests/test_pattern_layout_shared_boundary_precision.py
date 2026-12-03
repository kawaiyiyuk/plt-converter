import unittest
from shapely.geometry import LineString
from app.services.pattern_layout.closed_loop import shared_boundary_segment
class TestSharedBoundaryNumerics(unittest.TestCase):
 def setUp(self):
  self.a=[417.8,1068.375];self.b=[433.175,1069.625]
  self.owner=LineString([self.a,self.b]);self.mid=[427.4760827864715,1069.1616733972742]
  self.candidate=LineString([self.a,self.mid,self.b]);self.eps=2.5e-9
 def test_geos_split_vertex_on_exact_original_line(self):
  self.assertEqual(self.owner.intersection(self.candidate).length,0)
  self.assertTrue(shared_boundary_segment(self.a,self.b,self.candidate,[self.owner],self.eps))
 def test_nearby_parallel_different_size_is_not_shared(self):
  nearby=LineString([[x,y+.00001] for x,y in [self.a,self.b]])
  self.assertFalse(shared_boundary_segment(self.a,self.b,self.candidate,[nearby],self.eps))
 def test_same_endpoints_and_nonshared_middle_rejected(self):
  bent=LineString([self.a,[self.mid[0],self.mid[1]+.00001],self.b])
  self.assertFalse(shared_boundary_segment(self.a,self.b,self.candidate,[bent],self.eps))
  self.assertFalse(shared_boundary_segment(self.a,self.b,bent,[self.owner],self.eps))
 def test_same_endpoints_with_missing_section_rejected(self):
  from shapely.geometry import MultiLineString
  cut=MultiLineString([[self.a,[self.mid[0]-.01,self.mid[1]-.01*1.25/15.375]],[[self.mid[0]+.01,self.mid[1]+.01*1.25/15.375],self.b]])
  self.assertFalse(shared_boundary_segment(self.a,self.b,self.candidate,[cut],self.eps))
 def test_no_owner_rejected(self):
  self.assertFalse(shared_boundary_segment(self.a,self.b,self.candidate,[],self.eps))
if __name__=='__main__':unittest.main()
