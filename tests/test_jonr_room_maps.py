import base64
import runpy
import unittest
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace as NS
from test_jonr_maps_beta import ROOT, extract


class RoomMaps(unittest.IsolatedAsyncioTestCase):
    def test_carpet_records(self):
        decode = runpy.run_path(str(ROOT / "jonr/limits.py"))["decode_carpets"]
        self.assertEqual(decode([])["status"], "missing")
        self.assertEqual(decode([None]*6+["!"])["status"], "invalid")
        data = base64.b64encode(b"1,1,1,2,4,8;2,1,1,2,4,2,4,8,1,8;3,2,1,2,4,8;bad").decode()
        report = decode([None]*6+[data, None, [dict(id=2, boost=1, prefer=9)]])
        self.assertEqual(report["skipped"], 2)
        a,b = report["areas"]
        self.assertEqual(a["points"], b["points"])
        self.assertEqual(b["settings"], {"boost":1})
        self.assertFalse(a["settings"])

    async def test_rename(self):
        import asyncio
        fn = extract("vacuum.py", "async_rename_xiaomi_room")
        payload = extract("jonr/spec/profiles/xtl.py", "xtl_room_info_payload")
        fn.__globals__["xtl_room_info_payload"] = payload
        labels = {"3":dict(name="Alt", category=7)}
        data = NS(_jonr_labels=labels, additional_parameters={"jonr_map_id":"1"})
        result = NS(last_successful_update_timestamp=1, map_data=data, status=NS(name="OK"))
        async def refresh():
            result.last_successful_update_timestamp += 1
        coord = NS(data=result, last_update_success=True, force_update_data=refresh)
        status = NS(raw_status=9, fault=0, station_error_raw=0, station_status_raw="Charging")
        def send(values):
            self.assertEqual(values,[payload(1,[dict(roomId=3,name="Neu",category=7)])])
            labels["3"] = dict(name="Neu",category=7)
        device = NS(profile=NS(profile_id="xtl.xm2216"), status=lambda:status,
                    xtl_send_room_info=Mock(side_effect=send))
        robot = NS(_host="host", _device=device, _lock=asyncio.Lock(), _stop_generation=0,
                   _last_request=-100, _read_floors=AsyncMock(), _saved_maps=[dict(id=1,cur=1)],
                   wall_busy=False, _cycle_active=False, _room_job=None, _zone_job=None,
                   async_schedule_update_ha_state=Mock(),
                   hass=NS(data={"xcme_wall_maps":{"host":coord}},
                           async_add_executor_job=AsyncMock(side_effect=lambda f,*args:f(*args))))
        for old, confirm in [("Alt",False), ("Anders",True)]:
            with self.assertRaises(ValueError):
                await fn(robot,"1",3,"Neu",old,confirm)
        device.xtl_send_room_info.assert_not_called()
        robot._map = Mock(return_value=())
        robot._backup_styles = AsyncMock(side_effect=OSError("disk full"))
        with self.assertRaises(OSError):
            await fn(robot,"1",3,"Neu","Alt",True)
        device.xtl_send_room_info.assert_not_called()
        robot._backup_styles.side_effect = None
        await fn(robot,"1",3,"Neu","Alt",True)
        device.xtl_send_room_info.assert_called_once()
        robot._last_request = -100
        profile = dict(mode="sweep", fan="turbo", water="mid", passes=2, route="fine")
        data._jonr_room_details = {"3": {"profile": {"mode": "both"}}}
        robot._room_payloads = Mock(return_value=["profile"])
        from datetime import datetime
        sync = extract("vacuum.py","_sync_profiles")
        sync.__globals__.update(dt_util=datetime,async_dispatcher_send=Mock(),
                                asyncio=NS(sleep=AsyncMock(),wait_for=asyncio.wait_for))
        robot._map = lambda:(0,[],{"3":"Neu"},None,"1")
        robot.styles = {"1":{"3":{"color":"red"}}}
        robot.style_store, robot.sync_store = AsyncMock(), AsyncMock()
        robot.sync_times = {}
        robot._attr_extra_state_attributes = {}
        robot.async_write_ha_state = Mock()
        robot.hass.data["xcme_room_styles"] = {}
        device.core = NS(fan_speeds={"turbo":3},water_levels={"mid":1},routes={"fine":2})
        device.xtl_send_customization = Mock()
        async def delayed():
            await refresh()
            if sync.__globals__["asyncio"].sleep.await_count == 3:
                data._jonr_room_details["3"]["profile"] = profile
        coord.force_update_data = delayed
        await sync(robot,"1",True,{"3":profile},"Neu")
        self.assertEqual(robot.styles["1"]["3"],dict(profile,color="red"))
        with self.assertRaises(ValueError):
            await sync(robot,"1",True,{"3":dict(profile,passes=1)})
        await sync(robot,"1",True,{"3":profile})
        device.xtl_send_customization.assert_called_once_with(["profile"])
        robot._room_payloads.assert_called_once_with("1", [3], {"3":profile})
