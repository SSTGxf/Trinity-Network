import unittest
from trinity.network import choose,neighbors

class NetworkTests(unittest.TestCase):
    def test_private_neighbor_filter_and_merge(self):
        peer=dict(IPAddress="10.0.0.4",LinkLayerAddress="02:03:04:05:06:07",state="Reachable")
        rows=[dict(ip="10.0.0.54",prefix=24,alias="Network Bridge",peers=[
            dict(peer,state="Stale"),peer,dict(peer,IPAddress="10.0.1.3"),
            dict(peer,LinkLayerAddress="FF-FF-FF-FF-FF-FF"),dict(peer,IPAddress="10.0.0.54")])]
        self.assertEqual([p["state"] for p in neighbors(rows)],["Reachable"])
    def test_routes(self):
        conf=dict(host_endpoint="direct",endpoint="direct",fallback="gateway")
        def probe(url,conf):
            if url=="direct":raise OSError()
            return {"url":url}
        self.assertEqual(choose(conf,probe)[0],"gateway")
        self.assertEqual(choose(conf,lambda url,c:dict(url=url))[0],"direct")
        self.assertIsNone(choose(conf,lambda url,c:1/0)[0])
