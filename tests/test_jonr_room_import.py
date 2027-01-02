import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from test_jonr_maps_beta import extract


class RoomImport(unittest.IsolatedAsyncioTestCase):
    async def test_backup_import_restore(self):
        manage = extract("vacuum.py", "async_manage_map")
        manage.__globals__["async_dispatcher_send"] = Mock()
        backup = extract("vacuum.py", "_backup_styles")
        backup.__globals__["dt_util"] = datetime
        attrs = extract("vacuum.py", "_map_management_attrs")
        profile = dict(mode="sweep", fan="turbo", water="mid", passes=2, route="fine")
        details = {"11": {"profile":profile}}
        data = NS(additional_parameters={"jonr_map_id":"1"}, _jonr_room_details=details)
        coord = NS(last_update_success=True,data=NS(status=NS(name="OK"),map_data=data))
        robot = NS(_host="host",_lock=asyncio.Lock(), _saved_maps=[dict(id=1)],
                   styles={"1":{"11":{"name":"Küche"}}}, _attr_extra_state_attributes={"active_floor":"1"},
                   hass=NS(data={"xcme_wall_maps":{"host":coord},"xcme_room_styles":{}}),
                   style_store=AsyncMock(),auto_store=AsyncMock(),auto_backups={},profile_backups={},
                   async_write_ha_state=Mock(),async_schedule_update_ha_state=Mock(),
                   _map=lambda:(0,[0,0,100,100],{"11":"A","12":"B"},None,"1"))
        robot._map_management_attrs=lambda:attrs(robot)
        robot._backup_styles=lambda mid,info:backup(robot,mid,info)
        with self.assertRaises(ValueError):
            await manage(robot,"import_profiles","1","IMPORT:1")
        robot.style_store.async_save.assert_not_called()
        details["12"]={"profile":profile}
        await manage(robot,"import_profiles","1","IMPORT:1")
        self.assertEqual(robot.styles["1"]["11"], {"name":"Küche",**profile})
        await manage(robot,"restore_auto","1",robot.auto_backups["1"]["date"])
        self.assertEqual(robot.styles,{"1":{"11":{"name":"Küche"}}})
        self.assertFalse(robot.profile_backups)
