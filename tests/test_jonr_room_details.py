import runpy
import unittest
from test_jonr_maps_beta import ROOT


class RoomDetails(unittest.TestCase):
    def setUp(self):
        self.module = runpy.run_path(str(ROOT / "jonr/limits.py"))

    def test_xiaomi_room(self):
        rooms = {3: dict(name="Test", type="12", neibs="3,4,4,5,7,?,", neibs_size=2,
                         prefer=dict(mode=0, wind=0, water=0, count=2, drag=0, order=1))}
        row = self.module["room_details"](rooms, {3,4,5})["3"]
        self.assertEqual(row["neibs"], [4,5])
        self.assertEqual(row["prefer"]["order"], 1)
        self.assertEqual(row["profile"], dict(mode="both", fan="quiet", water="low", passes=2, route="fast"))
        self.assertEqual(self.module["room_labels"](rooms, {3})["3"]["category"], "12")

    def test_unknowns(self):
        rooms = {3: dict(name="Test", type="abc", neibs=None,
                         prefer=dict(mode=4, wind=-1, water=True, count=0, drag=99, private=111)),
                 5: dict(prefer=None)}
        data = self.module["room_details"](rooms, {3})
        self.assertNotIn("5", data)
        self.assertEqual(data["3"]["profile"], {})
        self.assertNotIn("private", data["3"]["prefer"])
        self.assertIsNone(self.module["room_labels"](rooms, {3})["3"]["category"])
