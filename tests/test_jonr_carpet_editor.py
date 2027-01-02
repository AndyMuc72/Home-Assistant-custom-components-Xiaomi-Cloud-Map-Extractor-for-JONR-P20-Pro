import asyncio
import runpy
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from test_jonr_maps_beta import ROOT, extract


class CarpetEditor(unittest.IsolatedAsyncioTestCase):
    def test_diagnostics(self):
        module = runpy.run_path(str(ROOT / "jonr/limits.py"))
        rooms = [dict(roomId="3", name="private"), dict(id=4, category=0, name="B"), None]
        labels = module["room_labels"](module["index_rooms"](rooms), {3,4})
        self.assertEqual(labels["3"], {"name":"private", "category":None})
        self.assertEqual(labels["4"]["category"], 0)
        report = module["describe_map"]([None]*8 + [[dict(boost=True)]], rooms, bytes([2,2,7]))
        self.assertNotIn("private", str(report))
        self.assertEqual(report["pixel_counts"]["2"], 2)
        self.assertEqual(report["8"]["keys"]["boost"], ["bool"])

    async def test_revision(self):
        save = extract("vacuum.py", "async_save_carpet_draft")
        frame = [0,0,500,500,0]
        data = NS(_jonr_zone_frame=frame, _jonr_carpets=dict(status="ok",areas=[]),
                  additional_parameters={"jonr_map_id":"1"})
        coord = NS(last_update_success=True, data=NS(map_data=data,status=NS(name="OK")))
        robot = NS(_draft_lock=asyncio.Lock(), _host="h", carpet_drafts={}, carpet_store=AsyncMock(),
                   _attr_extra_state_attributes={}, async_write_ha_state=Mock(),
                   hass=NS(data={"xcme_wall_maps":{"h":coord}}))
        zones = [dict(kind="carpet", points=[[1,1],[9,1],[9,9],[1,9]])]
        await save(robot,"1",0,frame,[],zones,False)
        for key,rev in [("1",0),("2",1)]:
            with self.assertRaises(ValueError):
                await save(robot,key,rev,frame,[],[],True)
        self.assertEqual(robot.carpet_drafts["1"]["zones"], zones)
        await save(robot,"1",1,frame,[],[],True)
        self.assertEqual(robot.carpet_drafts["1"], dict(map_id="1",revision=2))
