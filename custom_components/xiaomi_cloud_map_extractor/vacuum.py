"""Optional local JONR P20 Pro control for YAML installations."""
import asyncio
import logging
from .jonr.spec.profiles.xtl import xtl_parse_map_infos_catalog, xtl_preference_payloads, xtl_room_info_payload
from threading import Event
from pathlib import Path
from homeassistant.components.http import StaticPathConfig
from homeassistant.components import persistent_notification
from functools import partial
from time import monotonic
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_change
from .jonr.schedules import due, next_run, blocked
from homeassistant.util import dt as dt_util
from homeassistant.helpers.dispatcher import async_dispatcher_send
from hashlib import sha256
from .const import DOMAIN
from datetime import timedelta
import re

import voluptuous as vol
from homeassistant.components.vacuum import (
    PLATFORM_SCHEMA as BASE_SCHEMA, StateVacuumEntity, VacuumActivity,
    VacuumEntityFeature as Feature,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.exceptions import HomeAssistantError

from .jonr.device import XtlVacuumDevice
from .jonr.telemetry import Telemetry
from .jonr.stop import stop_actions, start_cycle, stop_cycle, prepare_job
from .jonr.spec.profiles.xtl import xtl_dnd_label, xtl_dnd_merged, xtl_parse_dnd
from .jonr.settings import SETTINGS, read_settings, setting_command
from .jonr.resource import schedule_resource, VERSION
from .jonr.wall import wall_request, confirmed

SCAN_INTERVAL = timedelta(seconds=30)
PLATFORM_SCHEMA = BASE_SCHEMA.extend({
    vol.Required("host"): cv.string,
    vol.Optional("status_entity"): cv.entity_id,
    vol.Optional("room_names", default=dict): {vol.Coerce(int): cv.string},
    vol.Optional("room_labels", default=dict): {
        vol.Optional("enabled", default=True): cv.boolean,
        vol.Optional("interactive", default=True): cv.boolean,
        vol.Optional("show_id", default=True): cv.boolean,
        vol.Optional("show_name", default=True): cv.boolean,
        vol.Optional("font_size", default=9): vol.All(vol.Coerce(int), vol.Range(min=6, max=32)),
        vol.Optional("color"): vol.Match(r"^#[0-9a-fA-F]{6}\Z"),
        vol.Optional("background_color"): vol.Match(r"^#[0-9a-fA-F]{6}\Z"),
        vol.Optional("highlight_color"): vol.Match(r"^#[0-9a-fA-F]{6}\Z"),
        vol.Optional("highlight_current_room", default=True): cv.boolean,
    },
    vol.Optional("target_area_m2"): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=10000)),
    vol.Required("token"): vol.All(cv.string, vol.Match(re.compile(r"^[0-9a-fA-F]{32}\Z"))),
    vol.Optional("name", default="JONR P20 Pro"): cv.string,
})


async def async_setup_entry(hass, entry, async_add_entities):
    config = PLATFORM_SCHEMA({"platform": DOMAIN, "host": entry.data["host"],
                              "token": entry.data["token"]})
    await _setup(hass, config, async_add_entities, entry.entry_id)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    await _setup(hass, config, async_add_entities)


async def _setup(hass, config, async_add_entities, entry_id=None):
    async with hass.data.setdefault("xcme_card_lock", asyncio.Lock()):
        if not hass.data.get("xcme_card_registered"):
            await hass.http.async_register_static_paths([
                StaticPathConfig("/xcme-jonr.js", str(Path(__file__).with_name("jonr-card.js")), False)
            ])
            hass.data["xcme_card_registered"] = True
            schedule_resource(hass)
    device = await hass.async_add_executor_job(
        XtlVacuumDevice, config["host"], config["token"], "xtl.vacuum.xm2216"
    )
    hass.data.setdefault("xcme_jonr_labels", {})[config["host"]] = (
        config["room_labels"], config["room_names"]
    )
    if "status_entity" in config:
        hass.data.setdefault("xcme_jonr_sources", {})[config["host"]] = config["status_entity"]
    for action, schema in (
        ("save_carpet_draft", {
            vol.Required("map_id"): cv.string,
            vol.Required("revision"): vol.All(int, vol.Range(min=0)),
            vol.Required("frame"): vol.All([int], vol.Length(min=5, max=5)),
            vol.Required("baseline"): vol.All(list, vol.Length(max=128)),
            vol.Required("zones"): vol.All([{
                vol.Required("kind"): "carpet",
                vol.Optional("id"): int,
                vol.Required("points"): vol.All([vol.ExactSequence([int, int])], vol.Length(min=4, max=4)),
            }], vol.Length(max=128)),
            vol.Required("discard"): cv.boolean,
        }),
        ("save_limit_draft", {
            vol.Required("map_id"): cv.string,
            vol.Required("revision"): vol.All(int, vol.Range(min=0)),
            vol.Required("baseline"): dict,
            vol.Required("frame"): vol.All([int], vol.Length(min=5, max=5)),
            vol.Required("zones"): vol.All([{
                vol.Required("kind"): vol.In(["wall", "no_go", "no_mop"]),
                vol.Optional("id"): int,
                vol.Optional("field"): vol.In([4, 5]),
                vol.Optional("type"): vol.In([1, 2]),
                vol.Required("points"): vol.All([vol.All([vol.All(int, vol.Range(min=-100000, max=100000))],
                                                         vol.Length(min=2, max=2))], vol.Length(min=2, max=4)),
            }], vol.Length(max=256)),
            vol.Required("discard"): bool,
        }),
        ("edit_restricted_zone", {
            vol.Required("map_id"): cv.string,
            vol.Required("frame"): vol.All([int], vol.Length(min=5, max=5)),
            vol.Required("baseline"): dict,
            vol.Required("points"): vol.All([int], vol.Length(min=8, max=8)),
            vol.Required("kind"): vol.In(["no_go","no_mop"]),
            vol.Optional("zone_id"): vol.All(int, vol.Range(min=0)),
            vol.Required("draft_revision"): int,
            vol.Required("confirm_zone"): vol.In(["ADD_ZONE","MOVE_ZONE","DELETE_ZONE"]),
        }),
        ("edit_virtual_wall", {
            vol.Optional("draft_revision"): int,
            vol.Required("map_id"): cv.string,
            vol.Required("frame"): vol.All([int], vol.Length(min=5, max=5)),
            vol.Required("baseline"): dict,
            vol.Required("points"): vol.All([int], vol.Length(min=4, max=4)),
            vol.Required("wall_id"): vol.All(int, vol.Range(min=0)),
            vol.Required("confirm_edit"): vol.In(["MOVE_ONE_WALL", "DELETE_ONE_WALL"]),
        }),
        ("add_virtual_wall", {
            vol.Optional("draft_revision"): int,
            vol.Required("map_id"): cv.string,
            vol.Required("frame"): vol.All([int], vol.Length(min=5, max=5)),
            vol.Required("baseline"): dict,
            vol.Required("points"): vol.All([int], vol.Length(min=4, max=4)),
            vol.Required("confirm_add"): vol.In(["ADD_ONE_WALL"]),
        }),
        ("set_notifications", {vol.Required("enabled"): cv.boolean}),
        ("start_mapping", {
            vol.Required("mode"): vol.In(["fast", "clean"]),
            vol.Required("confirm"): vol.In(["START_MAPPING"]),
        }),
        ("name_floor", {vol.Required("map_id"): cv.string, vol.Required("name"): vol.All(cv.string, vol.Length(max=40))}),
        ("remote_step", {vol.Required("direction"): vol.In(
            ["forward", "left", "right", "stop", "exit", "spot", "undock", "refresh", "keep", "release"]),
            vol.Optional("session"): vol.All(cv.string, vol.Length(min=8, max=64))}),
        ("send_xiaomi_profiles", {
            vol.Required("map_id"): cv.string,
            vol.Required("confirm"): cv.boolean,
            vol.Required("profiles"): vol.All(dict, vol.Length(min=1, max=61)),
        }),
        ("send_xiaomi_profile", {
            vol.Required("map_id"): cv.string,
            vol.Required("room_id"): vol.All(int, vol.Range(min=3, max=63)),
            vol.Required("previous_name"): str,
            vol.Required("confirm"): cv.boolean,
            vol.Required("mode"): vol.In(["sweep","mop","both"]),
            vol.Required("fan"): vol.In(list(device.core.fan_speeds)),
            vol.Required("water"): vol.In(list(device.core.water_levels)),
            vol.Required("route"): vol.In(["fast","daily","fine"]),
            vol.Required("passes"): vol.In([1,2]),
        }),
        ("rename_xiaomi_room", {
            vol.Optional("category"): vol.In(["1","2","4","6","9","11","15","16"]),
            vol.Required("map_id"): cv.string,
            vol.Required("room_id"): vol.All(int, vol.Range(min=3, max=63)),
            vol.Required("name"): vol.All(str, vol.Length(min=1, max=16)),
            vol.Required("previous_name"): str,
            vol.Required("confirm"): cv.boolean,
        }),
        ("set_room_style", {
            vol.Optional("copy_to"): vol.All([vol.All(int, vol.Range(min=3, max=63))], vol.Length(max=60)),
            vol.Optional("route"): vol.In(["fast", "daily", "fine"]),
            vol.Optional("mode"): vol.In(["", "sweep", "mop", "both", "sweep_then_mop"]),
            vol.Optional("passes"): vol.In([1, 2]),
            vol.Optional("fan"): vol.In(["", *device.core.fan_speeds]),
            vol.Optional("water"): vol.In(["", *device.core.water_levels]),
            vol.Required("map_id"): cv.string,
            vol.Required("room_id"): vol.All(int, vol.Range(min=3, max=63)),
            vol.Optional("name", default=""): vol.All(str, str.strip, vol.Length(max=40)),
            vol.Optional("category", default=""): vol.All(str, vol.Length(max=32)),
            vol.Optional("icon", default=""): vol.Match(r"^(?:[a-z0-9-]{1,40})?\Z"),
            vol.Optional("color", default=""): vol.Match(r"^(?:#[0-9a-fA-F]{6})?\Z"),
        }),
        ("reset_consumable", {vol.Required("consumable"): vol.In(
            ["filter", "rollBrush", "sideBrush", "mop", "dustbag"])}),
        ("start_station", {vol.Required("cycle"): vol.In(["empty", "dry", "wash"])}),
        ("stop_station", {vol.Required("cycle"): vol.In(["empty", "dry", "wash"])}),
        ("set_quiet_hours", {vol.Required(k): vol.Match(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
                             for k in ("start", "end")}),
        ("configure_robot", {vol.Required("setting"): vol.In(list(SETTINGS)),
                             vol.Required("value"): vol.Coerce(str)}),
        ("save_schedule", {
            vol.Required("schedule_id"): vol.Match(r"^[A-Za-z0-9_-]{1,48}$"),
            vol.Required("name"): vol.All(str, str.strip, vol.Length(min=1, max=48)),
            vol.Required("enabled"): bool,
            vol.Required("time"): vol.Match(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"),
            vol.Required("days"): vol.All([vol.All(int, vol.Range(min=0, max=6))], vol.Length(min=1, max=7), vol.Unique()),
            vol.Required("room_ids"): vol.All([vol.All(int, vol.Range(min=3, max=63))], vol.Length(min=1, max=61), vol.Unique()),
            vol.Required("map_id"): cv.string,
            vol.Required("mode"): vol.In(["sweep", "mop", "both", "sweep_then_mop", "profiles"]),
            vol.Required("passes"): vol.In([1, 2]),
        }),
        ("delete_schedule", {vol.Required("schedule_id"): cv.string}),
        ("manage_map", {
            vol.Required("operation"): vol.In(["refresh", "backup", "restore_profiles", "restore_auto", "import_profiles", "switch"]),
            vol.Optional("map_id", default=""): cv.string,
            vol.Optional("confirm", default=""): cv.string,
        }),
        ("run_schedule", {vol.Required("schedule_id"): cv.string}),
        ("clean_rooms", {
            vol.Optional("use_profiles"): bool,
            vol.Optional("fan"): vol.In(list(device.core.fan_speeds)),
            vol.Optional("water"): vol.In(list(device.core.water_levels)),
            vol.Required("room_ids"): vol.All([vol.All(int, vol.Range(min=3, max=63))],
                                               vol.Length(min=1, max=61), vol.Unique()),
            vol.Required("mode"): vol.In(["sweep", "mop", "both", "sweep_then_mop"]),
            vol.Required("map_id"): cv.string,
            vol.Optional("passes"): vol.In([1, 2]),
        }),
        ("clean_room", {vol.Required("room_id"): vol.All(vol.Coerce(int), vol.Range(min=1))}),
        ("clean_zone", {
            **{vol.Required(key): vol.Coerce(int) for key in ("x1","y1","x2","y2")},
            vol.Optional("map_id"): cv.string,
            vol.Optional("mode"): vol.In(["sweep", "mop", "both", "sweep_then_mop"]),
            vol.Optional("passes"): vol.In([1, 2]),
        }),
        ("set_water_level", {vol.Required("level"): vol.In(list(device.core.water_levels))}),
    ):
        if not hass.services.has_service(DOMAIN, action):
            async_register_platform_entity_service(
                hass, DOMAIN, action, entity_domain="vacuum", schema=schema, func="async_"+action
            )
    entity = JonrVacuum(device, config["name"], config["host"],
                        config["room_names"], config.get("target_area_m2"))
    if entry_id:
        entity._attr_unique_id = f"{entry_id}_jonr_control"
    key = entry_id or sha256(config["token"].lower().encode()).hexdigest()[:24]
    entity.style_store = Store(hass, 1, f"{DOMAIN}.rooms.{key}")
    entity.preference_store = Store(hass, 1, f"{DOMAIN}.preferences.{key}")
    entity.preferences = await entity.preference_store.async_load() or {"enabled": True, "floors": {}}
    entity.schedule_store = Store(hass, 1, f"{DOMAIN}.schedules.{key}")
    entity.schedules = await entity.schedule_store.async_load() or {}
    entity.wall_store = Store(hass, 1, f"{DOMAIN}.wall_backup.{key}")
    entity.draft_store = Store(hass, 1, f"{DOMAIN}.limit_drafts.{key}")
    entity.drafts = await entity.draft_store.async_load() or {}
    entity.carpet_store = Store(hass, 1, f"{DOMAIN}.carpet_drafts.{key}")
    entity.carpet_drafts = await entity.carpet_store.async_load() or {}
    entity.wall_busy = False
    entity.styles = await entity.style_store.async_load() or {}
    entity.profile_backup_store = Store(hass, 1, f"{DOMAIN}.profile_backups.{key}")
    entity.profile_backups = await entity.profile_backup_store.async_load() or {}
    entity.auto_store = Store(hass, 1, f"{DOMAIN}.profile_auto.{key}")
    entity.auto_backups = await entity.auto_store.async_load() or {}
    entity.sync_store = Store(hass, 1, f"{DOMAIN}.profile_sync.{key}")
    entity.sync_times = await entity.sync_store.async_load() or {}
    hass.data.setdefault("xcme_room_styles", {})[config["host"]] = entity.styles
    async_dispatcher_send(hass, f"xcme_styles_{config['host']}")
    async_add_entities([entity], True)


class JonrVacuum(StateVacuumEntity):
    _entity_component_unrecorded_attributes = frozenset({"limit_draft", "carpet_draft"})
    _attr_supported_features = (
        Feature.START | Feature.PAUSE | Feature.STOP | Feature.STATE
        | Feature.RETURN_HOME | Feature.LOCATE | Feature.FAN_SPEED
    )

    def __init__(self, device, name, host, names=None, target=None):
        self._telemetry = Telemetry(names or {}, target)
        self._host = host
        self._attr_fan_speed_list = list(device.core.fan_speeds)
        self._device = device
        self._attr_name = name
        self._lock = asyncio.Lock()
        self._motion_lock = asyncio.Lock()
        self._polling = False
        self._draft_lock = asyncio.Lock()
        self._station_timers = []
        self._drive_cancel = Event()
        self._remote_stop_lock = asyncio.Lock()
        self._hold = None
        self._drive_trace = []
        self._remote_refresh_at = 0
        self._cycle_count = None
        self._cycle_active = self._cycle_wet = False
        self._last_request = float("-inf")
        self._room_job = None
        self._zone_job = None
        self._stop_generation = 0
        self._dnd = None
        self._catalog = []
        self._saved_maps = []
        self._catalog_map = None
        self._refresh_at = 0

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        local = self.hass.data.setdefault("xcme_jonr_local", {})
        local[self._host] = self.entity_id
        self.async_on_remove(lambda: local.pop(self._host, None))
        self.async_on_remove(self._cancel_station_refresh)
        self.async_on_remove(self._drive_cancel.set)
        self.async_on_remove(async_track_time_change(self.hass, self._schedule_tick, second=0))

    def _schedule_attrs(self):
        now = dt_util.now()
        return [dict(plan, schedule_id=key, next_run=next_run(plan, now))
                for key, plan in self.schedules.items()]

    async def _store_schedules(self, plans):
        await self.schedule_store.async_save(plans)
        self.schedules = plans
        self._attr_extra_state_attributes = {**(self._attr_extra_state_attributes or {}),
                                             "schedules": self._schedule_attrs()}
        self.async_write_ha_state()

    async def async_save_schedule(self, schedule_id, **plan):
        async with self._lock:
            old = self.schedules.get(schedule_id, {})
            if not old and len(self.schedules) >= 20:
                raise HomeAssistantError("Maximal 20 Zeitpläne")
            if plan["enabled"] or not old:
                info = self._map()
                if plan["map_id"] != info[4] or any(str(i) not in info[2] for i in plan["room_ids"]):
                    raise HomeAssistantError("Karte oder Raumauswahl nicht mehr gültig")
                if plan["mode"] == "profiles":
                    self._room_payloads(plan["map_id"], plan["room_ids"])
            if plan["enabled"] and any(k != schedule_id and p["enabled"] and p["time"] == plan["time"]
                                       and set(p["days"]).intersection(plan["days"]) for k, p in self.schedules.items()):
                raise HomeAssistantError("Zeitpunkt bereits belegt")
            await self._store_schedules({**self.schedules, schedule_id: {**old, **plan}})

    async def async_delete_schedule(self, schedule_id):
        async with self._lock:
            await self._store_schedules({k: p for k, p in self.schedules.items() if k != schedule_id})

    async def async_run_schedule(self, schedule_id):
        plan = self.schedules.get(schedule_id)
        if not plan:
            raise HomeAssistantError("Zeitplan nicht mehr verfügbar")
        profiles = plan["mode"] == "profiles"
        await self._start_selection(plan["room_ids"], "both" if profiles else plan["mode"],
                                    plan["map_id"], plan["passes"], use_profiles=profiles,
                                    scheduled=(schedule_id, plan, self._stop_generation), manual=True)

    async def _schedule_tick(self, _now):
        now = dt_util.now()
        generation = self._stop_generation
        for key, plan in self.schedules.items():
            if not due(plan, now):
                continue
            async with self._lock:
                if self.schedules.get(key) is not plan or generation != self._stop_generation:
                    return
                # Claim before any robot command, including across restart or a repeated DST hour.
                claimed = dict(plan, last=now.strftime("%Y-%m-%d %H:%M"), result="Start unbestätigt")
                await self._store_schedules({**self.schedules, key: claimed})
            profiles = plan["mode"] == "profiles"
            try:
                await self._start_selection(plan["room_ids"], "both" if profiles else plan["mode"],
                                            plan["map_id"], plan["passes"], use_profiles=profiles,
                                            scheduled=(key, claimed, generation))
                result = "Start gesendet"
            except HomeAssistantError as exc:
                result = str(exc)[:160]
            except Exception:
                result = "Start unbestätigt"
            async with self._lock:
                if self.schedules.get(key) is claimed:
                    await self._store_schedules({**self.schedules, key: dict(claimed, result=result)})
            return

    async def async_name_floor(self, map_id, name):
        async with self._lock:
            if map_id not in self.preferences["floors"]:
                raise ValueError("Unbekannte Karte")
            self.preferences["floors"][map_id] = name.strip()
            await self.preference_store.async_save(self.preferences)

    async def async_set_notifications(self, enabled):
        async with self._lock:
            updated = {**self.preferences, "enabled": enabled}
            if not enabled:
                updated.pop("pending", None)
            await self.preference_store.async_save(updated)
            self.preferences = updated
            if not enabled:
                persistent_notification.async_dismiss(self.hass, f"jonr_finished_{self.entity_id}")

    def _track_completion(self, status):
        raw, count = status.raw_status, status.total_clean_count
        if raw in (4, 5, 7):
            if not self._cycle_active:
                self._cycle_count = count if count is not None else self._cycle_count
            self._cycle_active = True
            self._cycle_wet |= raw in (4, 5) or status.mode_raw in (0, 2)
        elif getattr(status, "station_status_raw", None) == "WashMop" or raw in (12, 21):
            return
        elif raw in (1, 8, 14, 16):
            self._cycle_active = self._cycle_wet = False
        elif self._cycle_active and raw in (9, 13, 18):
            # Dock visits for mop washing or charging are not necessarily final.
            if count is None or self._cycle_count is None or count <= self._cycle_count:
                return
            if self.preferences["enabled"]:
                self.preferences["pending"] = self._cycle_wet or self.preferences.get("pending", False)
            self._cycle_active = self._cycle_wet = False
        if not self._cycle_active and count is not None:
            self._cycle_count = count
        if "pending" not in self.preferences:
            return
        attrs = self._attr_extra_state_attributes
        if attrs["jonr_settings"].get("disturb") != "off":
            hours = attrs["quiet_hours"]
            if not hours or " - " not in hours:
                return
            start, end = hours.split(" - ")
            now = dt_util.now().strftime("%H:%M")
            if (start <= now < end if start < end else now >= start or now < end):
                return
        message = "Reinigung abgeschlossen."
        if self.preferences["pending"]:
            message += " Bitte den Schmutzwassertank leeren."
        persistent_notification.async_create(self.hass, message, title=self._attr_name,
                                             notification_id=f"jonr_finished_{self.entity_id}")
        del self.preferences["pending"]

    async def _read_floors(self, live, force=False):
        if live != self._catalog_map:
            self._catalog_map, self._catalog, self._refresh_at = live, [], 0
        if not force and monotonic() < self._refresh_at:
            return
        if force:
            self._catalog = []
        self._saved_maps = []
        coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
        if not coord:
            return
        self._refresh_at = monotonic() + 120
        try:
            self._device.last_map_infos_file = None
            rows = await self.hass.async_add_executor_job(self._device.map_list)
            path = self._device.last_map_infos_file
            if path:
                # The driver's placeholder ID is the account ID, never a floor.
                data = await asyncio.wait_for(coord.connector.jonr_catalog(path), 6)
                rows = xtl_parse_map_infos_catalog(data)
                self._saved_maps = xtl_parse_map_infos_catalog(data, strict=True)
            self._catalog = [r for r in rows if str(r.get("id", "")).isdigit() and int(r["id"]) > 0]
            if self._catalog:
                self._refresh_at = monotonic() + 600
        except Exception as exc:
            logging.getLogger(__name__).debug("JONR map list unavailable: %s", type(exc).__name__)

    def _map_management_attrs(self):
        return {
            "saved_map_ids": [str(row["id"]) for row in self._saved_maps],
            "profile_backups": {key: value["date"] for key, value in self.profile_backups.items()},
            "auto_backups": {key: value["date"] for key, value in self.auto_backups.items()},
        }

    async def _backup_styles(self, map_id, info):
        if map_id != info[4] or not info[2]:
            raise HomeAssistantError("Karte geändert")
        entry = dict(date=dt_util.now().isoformat(), rooms=sorted(info[2]),
                     bounds=list(info[1]), styles=dict(self.styles.get(map_id, {})))
        updated = {**self.auto_backups, map_id: entry}
        await self.auto_store.async_save(updated)
        self.auto_backups = updated
        self._attr_extra_state_attributes.update(self._map_management_attrs())
        self.async_write_ha_state()

    async def async_manage_map(self, operation, map_id="", confirm=""):
        async with self._lock:
            live = (self._attr_extra_state_attributes or {}).get("jonr_map_id") or ""
            if operation in ("refresh", "switch"):
                await self._read_floors(live, force=True)
                if operation == "switch":
                    await self._switch_saved_map(map_id, confirm)
                elif not self._catalog:
                    raise HomeAssistantError("Keine Kartenliste verfügbar")
                else:
                    self._attr_extra_state_attributes["xiaomi_floors"] = {
                        str(row["id"]): row.get("name") or "" for row in self._catalog}
            elif operation in ("backup", "restore_profiles", "restore_auto", "import_profiles"):
                info = self._map()
                if (map_id != info[4] or (operation != "restore_auto" and map_id not in self._map_management_attrs()["saved_map_ids"])
                        or not info[2] or self._attr_extra_state_attributes.get("active_floor") != map_id):
                    raise HomeAssistantError("Gespeicherte Karte nicht aktiv")
                rooms = sorted(info[2])
                if operation == "backup":
                    entry = dict(date=dt_util.now().isoformat(timespec="seconds"), rooms=rooms,
                                 bounds=list(info[1]), styles=dict(self.styles.get(map_id, {})))
                    backups = {**self.profile_backups, map_id: entry}
                    await self.profile_backup_store.async_save(backups)
                    self.profile_backups = backups
                else:
                    if operation == "import_profiles":
                        coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
                        data = coord.data.map_data if coord and coord.last_update_success and coord.data.status.name == "OK" else None
                        if not data or data.additional_parameters.get("jonr_map_id") != map_id or confirm != "IMPORT:"+map_id:
                            raise HomeAssistantError("Keine aktuelle Karte")
                        details = getattr(data, "_jonr_room_details", {})
                        target = dict(self.styles.get(map_id, {}))
                        for rid in rooms:
                            p = details.get(rid, {}).get("profile", {})
                            if not all(k in p for k in ("mode","fan","water","passes","route")):
                                raise HomeAssistantError("Unvollständiges Xiaomi-Profil: "+rid)
                            target[rid] = {**target.get(rid, {}), **p}
                    else:
                        source = self.auto_backups if operation == "restore_auto" else self.profile_backups
                        entry = source.get(map_id)
                        if (not entry or confirm != entry["date"] or entry["rooms"] != rooms
                                or entry["bounds"] != list(info[1])):
                            raise HomeAssistantError("Sicherung passt nicht zur Karte")
                        target = entry["styles"]
                    await self._backup_styles(map_id, info)
                    updated = {**self.styles, map_id: target}
                    await self.style_store.async_save(updated)
                    self.styles = updated
                    self.hass.data["xcme_room_styles"][self._host] = updated
                    self._attr_extra_state_attributes["room_styles"] = updated[map_id]
                    async_dispatcher_send(self.hass, f"xcme_styles_{self._host}")
            self._attr_extra_state_attributes.update(self._map_management_attrs())
            self.async_write_ha_state()
        self.async_schedule_update_ha_state(True)

    async def _switch_saved_map(self, map_id, confirm):
        ids = [str(row["id"]) for row in self._saved_maps]
        coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
        if (not coord or confirm != "SWITCH:" + map_id or ids.count(map_id) != 1
                or self._device.profile.profile_id != "xtl.xm2216"):
            raise HomeAssistantError("Keine bestätigte gespeicherte Zielkarte")
        generation = self._stop_generation
        status = await self.hass.async_add_executor_job(self._device.status)
        if (status.raw_status not in (9, 13) or status.station_status_raw not in ("Charging", "Charged", "ChargeAsleep")
                or status.fault != 0 or status.station_error_raw != 0 or (status.battery or 0) < 20
                or self._cycle_active or self._room_job or self._zone_job or self.wall_busy
                or generation != self._stop_generation or monotonic() - self._last_request < 30):
            raise HomeAssistantError("Kartenwechsel nur an freier Station mit mindestens 20 % Akku")
        self._last_request = monotonic()
        try:
            previous = getattr(coord.data, "last_successful_update_timestamp", None)
            await self.hass.async_add_executor_job(self._device.set_current_map, int(map_id))
            for delay in (2, 4):
                await asyncio.sleep(delay)
                await coord.force_update_data()
                result = coord.data
                if (coord.last_update_success and result.status.name == "OK" and result.map_data
                        and result.last_successful_update_timestamp is not None
                        and result.last_successful_update_timestamp != previous
                        and result.map_data.additional_parameters.get("jonr_map_id") == map_id):
                    await self._read_floors(map_id, force=True)
                    if [str(r["id"]) for r in self._saved_maps if r["cur"]] == [map_id]:
                        return
        except Exception as exc:
            raise HomeAssistantError("Kartenwechsel unbestätigt. Xiaomi Home prüfen.") from exc
        raise HomeAssistantError("Kartenwechsel unbestätigt. Xiaomi Home prüfen.")

    async def async_update(self):
        async with self._lock:
            self._polling = True
            try:
                await self._poll_status()
            finally:
                self._polling = False
                # Keep other commands excluded until a concurrent pulse ends.
                async with self._motion_lock:
                    pass

    async def _poll_status(self):
        try:
            status = await self.hass.async_add_executor_job(self._device.status)
        except Exception:
            self._attr_available = False
            raise
        self._attr_available = True
        self._attr_fan_speed = next((name for name, value in self._device.core.fan_speeds.items()
                                     if value == status.fan_speed_raw), None)
        self._attr_activity = (
            VacuumActivity.CLEANING if status.activity == "localizing"
            else next((a for a in VacuumActivity if a.value == status.activity), None)
        )
        self._attr_extra_state_attributes = {
            key: value for key, value in vars(status).items()
            if key in ("battery", "fault", "clean_area", "clean_time",
                       "total_clean_time", "total_clean_area", "total_clean_count",
                       "station_status_raw", "station_error_raw", "raw_status", "mode_raw")
            or key.endswith("_life") or key in ("water_level_raw", "consumable_types")
        }
        info = self.hass.data.get("xcme_jonr_maps", {}).get(self._host)
        self._attr_extra_state_attributes.update(self._telemetry.update(status, info, monotonic()))
        self._attr_extra_state_attributes["jonr_settings"] = read_settings(status, self._device.core)
        # No positive mount signal: 17.54 describes the wash tray, not the pads.
        self._attr_extra_state_attributes["mop_holder_status"] = {
            "4021": "missing", "4020": "blocked"
        }.get(str(status.fault), "unknown")
        self._attr_extra_state_attributes["integration_version"] = VERSION
        self._attr_extra_state_attributes["schedules"] = self._schedule_attrs()
        self._attr_extra_state_attributes["drive_trace"] = self._drive_trace
        self._dnd = xtl_parse_dnd(status.disturb_time_raw)
        self._attr_extra_state_attributes["quiet_hours"] = xtl_dnd_label(self._dnd)
        prefs = self.preferences
        previous = prefs.get("pending")
        self._track_completion(status)
        if self._zone_job:
            if status.activity in ("cleaning", "paused") or status.raw_status in (4, 5, 7):
                self._zone_job["started"] = True
            elif status.raw_status in (12, 21) or status.station_status_raw == "WashMop":
                pass
            elif self._zone_job["started"] or monotonic() - self._last_request > 90:
                self._zone_job = None
        self._attr_extra_state_attributes["zone_job"] = dict(self._zone_job) if self._zone_job else None
        progress_changed = False
        if info:
            attrs = self._attr_extra_state_attributes
            attrs["last_room_job"] = prefs.get("last_jobs", {}).get(str(info[4]))
            job = self._room_job
            if job and job["map"] == info[4]:
                if status.raw_status in (4, 5, 7):
                    rid = str(attrs.get("current_room_id"))
                    seen = job["seen"]
                    self._room_job = {**job, "started": True,
                                      "seen": seen + [rid] if rid in job["ids"] and rid not in seen else seen}
                    if seen != self._room_job["seen"]:
                        progress_changed = True
                        saved = {**attrs["last_room_job"], "seen": self._room_job["seen"]}
                        prefs["last_jobs"][str(info[4])] = attrs["last_room_job"] = saved
                elif job["started"] and status.raw_status in (1, 8, 14, 16, 9, 13) and not self._cycle_active:
                    self._room_job = None
                attrs["room_job"] = self._room_job
        floors = prefs["floors"]
        live = str(info[4]) if info else ""
        if live:
            await self._read_floors(live)
        names = {str(r["id"]): (r.get("name") or "") for r in self._catalog}
        current = [str(r["id"]) for r in self._catalog if r.get("cur") == 1]
        active = current[0] if len(current) == 1 else live
        if not current and len(names) == 1:
            active = next(iter(names))
        before = len(floors)
        for key in [*names, active]:
            if key.isdigit() and int(key) > 0:
                floors.setdefault(key, "")
        if progress_changed or before != len(floors) or previous != prefs.get("pending"):
            await self.preference_store.async_save(prefs)
        self._attr_extra_state_attributes.update(xiaomi_floors=names, active_floor=active)
        self._attr_extra_state_attributes.update(self._map_management_attrs())
        self._attr_extra_state_attributes["known_floors"] = dict(floors)
        self._attr_extra_state_attributes["jonr_settings"]["notify"] = "on" if prefs["enabled"] else "off"
        if info:
            self._attr_extra_state_attributes["limit_draft"] = self.drafts.get(info[4])
            self._attr_extra_state_attributes["carpet_draft"] = self.carpet_drafts.get(info[4])
            self._attr_extra_state_attributes["room_styles"] = self.styles.get(info[4], {})
            self._attr_extra_state_attributes["profile_sync"] = self.sync_times.get(info[4], {})
            self._attr_extra_state_attributes.update(
                zone_bounds=info[1], room_ids={**info[2], **{k: v for k,v in self._telemetry.names.items() if k in info[2]}},
                jonr_map_id=info[4])

    def _drive_step(self, command, deadline, hold=None, log=lambda message: None, undock=False):
        # Stop in the same worker even if the dashboard disconnects.
        client = self._device.xtl_drive_client()
        if command:
            if (not self._device.xtl_drive_ready(client, command, log, undock)
                    or self._drive_cancel.is_set() or monotonic() > deadline):
                raise HomeAssistantError("Roboter nicht bereit oder Befehl veraltet")
        try:
            if command:
                # Count transport time toward the pulse; never replay a movement.
                started = monotonic()
                if hold and started >= hold["until"]:
                    raise HomeAssistantError("Fahrfreigabe abgelaufen")
                log(f"Richtung {command} gesendet")
                self._device.xtl_manual_control(command, client)
                if not hold:
                    aborted = self._drive_cancel.wait(max(0, started + 0.8 - monotonic()))
                    log("Stopp: Abbruch" if aborted else "Stopp: Impulsende")
                else:
                    log("Fahrbefehl bestätigt")
                    while not self._drive_cancel.is_set():
                        remaining = min(started + 3, hold["until"]) - monotonic()
                        if remaining <= 0 or self._drive_cancel.wait(remaining):
                            break
                    log("Stopp: " + ("Losgelassen / Abbruch" if self._drive_cancel.is_set()
                                    else "3 s erreicht" if monotonic() >= started + 3 else "Freigabe abgelaufen"))
        finally:
            for attempt in range(3):
                try:
                    self._device.xtl_manual_control(0, client)
                    log("Stopp bestätigt")
                    break
                except Exception as exc:
                    if attempt == 2:
                        raise HomeAssistantError("Stopp nicht bestätigt! Am Gerät stoppen.") from exc

        if command:
            try:
                self._device.xtl_drive_ready(client, command, log, after=True)
            except Exception:
                log("Status nach Stopp nicht verfügbar")

    async def async_start_mapping(self, mode, confirm):
        if confirm != "START_MAPPING" or mode not in ("fast", "clean"):
            raise HomeAssistantError("Kartierung nicht bestätigt")
        if (self._lock.locked() or self._remote_stop_lock.locked() or self.wall_busy
                or monotonic() - self._last_request < 15):
            raise HomeAssistantError("Roboter beschäftigt")
        async with self._lock:
            status = await self.hass.async_add_executor_job(self._device.status)
            if (self._device.profile.profile_id != "xtl.xm2216"
                    or status.raw_status not in (9, 13)
                    or status.station_status_raw not in ("Charging", "Charged", "ChargeAsleep")
                    or status.fault != 0 or status.station_error_raw != 0
                    or (status.battery or 0) < 20 or self._remote_stop_lock.locked()):
                raise HomeAssistantError("Kartierung nur angedockt, fehlerfrei und mit mindestens 20 % Akku")
            self._last_request = monotonic()
            try:
                await self.hass.async_add_executor_job(self._device.xtl_mapping_once, mode)
            except Exception as exc:
                raise HomeAssistantError("Kartierung nicht bestätigt. Xiaomi Home prüfen, nicht erneut senden.") from exc
            finally:
                self.async_schedule_update_ha_state(True)

    async def async_remote_step(self, direction, session=None):
        if direction == "refresh":
            coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
            now = monotonic()
            if coord and coord.is_auto_updating() and now >= self._remote_refresh_at:
                self._remote_refresh_at = now + 1.8
                coord.connector.force_refresh()
                await coord.async_refresh()
            return
        if direction in ("keep", "release"):
            hold = self._hold
            if hold and hold["id"] == session:
                if direction == "release":
                    self._drive_cancel.set()
                elif monotonic() < hold["until"]:
                    hold["until"] = monotonic() + 0.8
            return
        if direction in ("stop", "exit"):
            self._drive_cancel.set()
        trace = []
        started = monotonic()

        def log(message):
            if len(trace) < 40:
                trace.append(f"{monotonic()-started:.2f} s  {message}")

        try:
            await self._run_remote(direction, session, log)
        except Exception as exc:
            log(str(exc) if isinstance(exc, HomeAssistantError) else type(exc).__name__)
            raise
        finally:
            if trace:
                self._drive_trace = trace.copy()
                self._attr_extra_state_attributes = {**(self._attr_extra_state_attributes or {}),
                                                     "drive_trace": self._drive_trace}
                self.async_write_ha_state()

    async def _run_remote(self, direction, session, log):
        if direction == "stop":
            # A dedicated local client can stop motion while telemetry holds _lock.
            self._drive_cancel.set()
            async with self._remote_stop_lock:
                try:
                    log("Bewegungsstopp angefordert")
                    await self.hass.async_add_executor_job(self._drive_step, 0, monotonic()+3, None, log)
                    await self.hass.async_add_executor_job(self._device.xtl_remote_action)
                    log("Fernsteuerung beendet · bestätigt")
                finally:
                    self.async_schedule_update_ha_state(True)
            return
        if direction != "exit" and self._remote_stop_lock.locked():
            raise HomeAssistantError("Stopp läuft")
        if direction in ("exit", "spot"):
            spot = direction == "spot"
            if spot and self._lock.locked():
                raise HomeAssistantError("Roboter beschäftigt")
            async with self._lock:
                try:
                    run = self.hass.async_add_executor_job
                    if spot:
                        self._drive_cancel.clear()
                        if not await run(self._spot_ready, log) or self._drive_cancel.is_set():
                            raise HomeAssistantError("Spot nur außerhalb der Station im Standby")
                    await run(self._device.xtl_remote_action)
                    log("Fernsteuerung beendet · bestätigt")
                    if spot:
                        await asyncio.sleep(1)
                        if self._drive_cancel.is_set() or not await run(self._spot_ready, log) or self._drive_cancel.is_set():
                            raise HomeAssistantError("Spot abgebrochen")
                        await run(self._device.xtl_remote_action, True)
                        log("Punktreinigung angefordert")
                finally:
                    self.async_schedule_update_ha_state(True)
            return
        undock = direction == "undock"
        if undock:
            log("Ausparken · Vorwärtsimpuls")
            session = None
        command = {"forward": 1, "undock": 1, "left": 2, "right": 3}[direction]
        if monotonic() - self._last_request < 15:
            raise HomeAssistantError("Kartenschutz aktiv (15 s)")
        if self._motion_lock.locked() or (self._lock.locked() and not self._polling):
            raise HomeAssistantError("Roboter beschäftigt")
        # The drive client is independent of the status and floor-list client.
        async with (self._motion_lock if self._polling else self._lock):
            if command:
                self._drive_cancel.clear()
            self._hold = {"id": session, "until": monotonic()+0.8} if command and session else None
            try:
                await self.hass.async_add_executor_job(
                    self._drive_step, command, monotonic()+3, self._hold, log, undock
                )
            finally:
                self._hold = None
                if command:
                    self.async_schedule_update_ha_state(True)

    def _spot_ready(self, log):
        return self._device.xtl_drive_ready(self._device.xtl_drive_client(), 0, log, spot=True)

    async def _store_draft(self, map_id, revision, **values):
        # Keep a revision even after discard so a stale tab cannot recreate the draft.
        if self.drafts.get(map_id, {}).get("revision", 0) != revision:
            raise HomeAssistantError("Entwurf auf anderem Gerät geändert. Editor neu öffnen.")
        entry = dict(map_id=map_id, revision=revision+1, **values)
        updated = {**self.drafts, map_id: entry}
        await self.draft_store.async_save(updated)
        self.drafts = updated
        if self._attr_extra_state_attributes.get("jonr_map_id") == map_id:
            self._attr_extra_state_attributes = {**self._attr_extra_state_attributes, "limit_draft": entry}
            self.async_write_ha_state()

    async def async_save_carpet_draft(self, map_id, revision, frame, baseline, zones, discard):
        async with self._draft_lock:
            coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
            data = coord.data.map_data if coord and coord.data else None
            report = getattr(data, "_jonr_carpets", {})
            if (not data or not coord.last_update_success or coord.data.status.name != "OK"
                    or map_id in ("", "None", "0") or data.additional_parameters.get("jonr_map_id") != map_id
                    or getattr(data, "_jonr_zone_frame", None) != frame
                    or report.get("status") != "ok" or report.get("areas") != baseline
                    or self.carpet_drafts.get(map_id, {}).get("revision", 0) != revision):
                raise HomeAssistantError("Karte oder Entwurf geändert. Editor neu öffnen.")
            entry = dict(map_id=map_id, revision=revision+1)
            if not discard:
                entry.update(frame=frame, baseline=baseline, zones=zones)
            updated = {**self.carpet_drafts, map_id: entry}
            await self.carpet_store.async_save(updated)
            self.carpet_drafts = updated
            self._attr_extra_state_attributes["carpet_draft"] = entry
            self.async_write_ha_state()

    async def async_save_limit_draft(self, map_id, revision, frame, baseline, zones, discard):
        async with self._draft_lock:
            if self.wall_busy:
                raise HomeAssistantError("Kartenabgleich läuft. Bitte danach erneut speichern.")
            coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
            data = coord.data.map_data if coord and coord.data else None
            if (not data or not coord.last_update_success or coord.data.status.name != "OK"
                    or data.additional_parameters.get("jonr_map_id") != map_id
                    or getattr(data, "_jonr_zone_frame", None) != frame
                    or getattr(data, "_jonr_limit_report", {}).get("fields") != baseline):
                raise HomeAssistantError("Karte geändert oder veraltet. Editor neu öffnen.")
            if any(len(z["points"]) != (2 if z["kind"] == "wall" else 4) for z in zones):
                raise HomeAssistantError("Ungültige Sperrzonengeometrie.")
            values = {} if discard else dict(frame=frame, baseline=baseline, zones=zones)
            await self._store_draft(map_id, revision, **values)

    async def async_add_virtual_wall(self, map_id, frame, baseline, points, confirm_add, draft_revision=None):
        await self._write_wall(map_id, frame, baseline, points, "add", None, draft_revision)

    async def async_edit_virtual_wall(self, map_id, frame, baseline, points, wall_id, confirm_edit, draft_revision=None):
        action = {"MOVE_ONE_WALL": "mod", "DELETE_ONE_WALL": "del"}[confirm_edit]
        await self._write_wall(map_id, frame, baseline, points, action, wall_id, draft_revision)

    async def async_edit_restricted_zone(self, map_id, frame, baseline, points, kind,
                                         confirm_zone, draft_revision, zone_id=None):
        action = {"ADD_ZONE":"add","MOVE_ZONE":"mod","DELETE_ZONE":"del"}[confirm_zone]
        if (action == "add") != (zone_id is None):
            raise HomeAssistantError("Zonen-ID passt nicht zur Aktion.")
        await self._write_wall(map_id, frame, baseline, points, action, zone_id, draft_revision, kind)

    async def _write_wall(self, map_id, frame, baseline, points, action, wall_id, draft_revision=None, kind="wall"):
        maps = self.hass.data.get("xcme_wall_maps", {})
        coord = maps.get(self._host)
        if not coord or self.wall_busy or self._lock.locked() or monotonic()-self._last_request < 15:
            raise HomeAssistantError("Karte fehlt oder Roboter beschäftigt.")

        def current(previous):
            result = coord.data
            if (maps.get(self._host) is not coord or not coord.last_update_success
                    or result.status.name != "OK" or not result.map_data
                    or previous == result.last_successful_update_timestamp
                    or result.map_data.additional_parameters.get("jonr_map_id") != map_id
                    or getattr(result.map_data, "_jonr_zone_frame", None) != frame):
                raise HomeAssistantError("Keine frische, passende Karte verfügbar.")
            return result.map_data

        async def refresh():
            previous = coord.data.last_successful_update_timestamp
            await coord.force_update_data()
            return current(previous)

        self.wall_busy = True
        try:
            async with self._lock:
                if draft_revision is not None and self.drafts.get(map_id, {}).get("revision") != draft_revision:
                    raise HomeAssistantError("Entwurf geändert. Nicht gesendet.")
                model, fw = await self.hass.async_add_executor_job(self._device.wall_device_info)
                version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)_(\d+)", fw or "")
                if (model != "xtl.vacuum.xm2216" or not version
                        or tuple(map(int, version.groups())) <= (4,3,9,632)):
                    raise HomeAssistantError("Modell oder Firmware nicht für den Wandtest freigegeben.")
                status = await self.hass.async_add_executor_job(self._device.status)
                if (status.raw_status not in (9,13) or status.fault != 0 or status.station_error_raw != 0
                        or status.station_status_raw not in ("Charging","ChargeAsleep","Charged")):
                    raise HomeAssistantError("Nur angedockt bei ruhender Station möglich.")
                data = await refresh()
                try:
                    payload = wall_request(data, map_id, frame, baseline, points, action, wall_id, kind)
                except ValueError as exc:
                    raise HomeAssistantError(str(exc)) from exc
                before = data._jonr_limit_report
                backup = await self.wall_store.async_load() or {}
                if (backup.get("map_id") == map_id and backup.get("baseline") == baseline
                        and backup.get("pending")):
                    raise HomeAssistantError("Vorherige Änderung noch nicht bestätigt. Xiaomi Home prüfen.")
                backup = dict(map_id=map_id, frame=frame, baseline=baseline, points=points,
                              action=action, kind=kind, wall_id=wall_id, pending=True)
                await self.wall_store.async_save(backup)
                self._last_request = monotonic()
                sent_at = coord.data.last_successful_update_timestamp
                try:
                    reply = await self.hass.async_add_executor_job(self._device.xtl_add_wall_once, payload)
                except Exception:
                    reply = None  # Lost acknowledgements must not cause another add.
                if isinstance(reply, dict) and reply.get("code",0) != 0:
                    backup["pending"] = False
                    await self.wall_store.async_save(backup)
                    raise HomeAssistantError(f"Roboter meldet Fehler {reply['code']}. Xiaomi Home prüfen.")
            # Use live updates as soon as available, including during the device ACK.
            # Reading the coordinator locally does not trigger a cloud request.
            def matches(data):
                return data is not None and confirmed(
                    before, data._jonr_limit_report, points, action, wall_id, kind)

            for second in range(101):
                if second:
                    await asyncio.sleep(1)
                try:
                    updated = current(sent_at)
                except HomeAssistantError:
                    updated = None
                if not matches(updated) and second in (4, 10, 16, 25, 40, 60, 80, 100):
                    try:
                        updated = await refresh()
                    except HomeAssistantError:
                        continue
                if matches(updated):
                    backup["pending"] = False
                    await self.wall_store.async_save(backup)
                    if draft_revision is not None:
                        async with self._draft_lock:
                            if self.drafts.get(map_id, {}).get("revision") == draft_revision:
                                await self._store_draft(map_id, draft_revision)
                    return
            raise HomeAssistantError("Kartenabgleich noch offen. Nicht erneut senden. Xiaomi Home prüfen.")
        finally:
            self.wall_busy = False

    async def async_send_xiaomi_profile(self, map_id, room_id, previous_name, confirm, **profile):
        await self._sync_profiles(map_id, confirm, {str(room_id): profile}, previous_name)

    async def async_send_xiaomi_profiles(self, map_id, confirm, profiles):
        await self._sync_profiles(map_id, confirm, profiles)

    async def _sync_profiles(self, map_id, confirm, profiles, previous_name=None):
        coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
        if (not coord or not confirm or not map_id.isdigit() or int(map_id) <= 0
                or self._lock.locked() or self.wall_busy or self._device.profile.profile_id != "xtl.xm2216"):
            raise HomeAssistantError("Karte oder Roboter nicht bereit")

        async def read():
            before = coord.data.last_successful_update_timestamp
            await coord.force_update_data()
            result = coord.data
            data = result.map_data
            if (not coord.last_update_success or result.status.name != "OK" or not data
                    or not result.last_successful_update_timestamp
                    or before == result.last_successful_update_timestamp
                    or data.additional_parameters.get("jonr_map_id") != map_id):
                return None
            return data

        async with self._lock:
            generation = self._stop_generation
            keys = ("mode", "fan", "water", "passes", "route")
            styles = self.styles.get(map_id, {})
            if previous_name is None:
                # Require the exact reviewed snapshot, never fill missing rooms with defaults.
                saved = {rid: {k: style.get(k) for k in keys}
                         for rid, style in styles.items() if style.get("mode")}
                if saved != profiles:
                    raise HomeAssistantError("HA-Profile geändert. Bitte neu öffnen.")
                profiles = saved
            await self._read_floors(map_id, force=True)
            data = await read()
            info = self._map()
            if (not data or info[4] != map_id or not profiles
                    or [str(r["id"]) for r in self._saved_maps if r["cur"]] != [map_id]):
                raise HomeAssistantError("Keine aktuelle aktive Karte")
            labels = getattr(data, "_jonr_labels", {})
            details = getattr(data, "_jonr_room_details", {})
            changed = []
            core = self._device.core
            for rid, p in profiles.items():
                if (rid not in info[2] or rid not in labels or not details.get(rid, {}).get("profile")
                        or (previous_name is not None and labels[rid]["name"] != previous_name)
                        or p["mode"] not in ("both", "mop", "sweep") or p["passes"] not in (1, 2)
                        or p["fan"] not in core.fan_speeds or p["water"] not in core.water_levels
                        or p["route"] not in core.routes):
                    raise HomeAssistantError(f"Raum {rid}: Profil unvollständig oder nicht unterstützt")
                if details[rid]["profile"] != p:
                    changed.append(int(rid))
            payloads = self._room_payloads(map_id, changed, profiles) if changed else []
            status = await self.hass.async_add_executor_job(self._device.status)
            if (status.raw_status not in (9, 13) or status.fault != 0 or status.station_error_raw != 0
                    or status.station_status_raw not in ("Charging", "ChargeAsleep", "Charged")
                    or self._cycle_active or self._room_job or self._zone_job or self.wall_busy
                    or generation != self._stop_generation or (changed and monotonic()-self._last_request < 15)):
                raise HomeAssistantError("Nur an freier Station möglich")
            if changed or previous_name is not None:
                await self._backup_styles(map_id, info)
            if changed:
                self._last_request = monotonic()
                for i, payload in enumerate(payloads):
                    if i:
                        await asyncio.sleep(.5)
                    if generation != self._stop_generation or self._map()[4] != map_id:
                        raise HomeAssistantError("Übertragung abgebrochen. Xiaomi Home prüfen.")
                    try:
                        await self.hass.async_add_executor_job(self._device.xtl_send_customization, [payload])
                    except Exception:
                        # A lost response need not mean a lost write. Only read from here.
                        break
                deadline = monotonic() + 30
                data = None
                for delay in (2, 3, 4, 4, 5, 5, 5, 1):
                    remaining = deadline - monotonic()
                    if remaining <= 0 or generation != self._stop_generation:
                        break
                    await asyncio.sleep(min(delay, remaining))
                    try:
                        fresh = await asyncio.wait_for(read(), max(.01, deadline-monotonic()))
                    except Exception:
                        continue
                    if fresh:
                        data = fresh
                        if all(data._jonr_room_details.get(k, {}).get("profile") == p for k,p in profiles.items()):
                            break
            confirmed = {k:p for k,p in profiles.items() if data
                         and data._jonr_labels.get(k) == labels[k]
                         and data._jonr_room_details.get(k, {}).get("profile") == p}
            if confirmed and self._map()[4] == map_id and generation == self._stop_generation:
                if previous_name is not None:
                    rooms = {**styles, **{k:{**styles.get(k, {}), **p} for k,p in confirmed.items()}}
                    updated = {**self.styles, map_id:rooms}
                    await self.style_store.async_save(updated)
                    self.styles = updated
                    self.hass.data["xcme_room_styles"][self._host] = updated
                    self._attr_extra_state_attributes["room_styles"] = rooms
                    async_dispatcher_send(self.hass, f"xcme_styles_{self._host}")
                stamp = dt_util.now().isoformat(timespec="seconds")
                times = {**self.sync_times.get(map_id, {}), **dict.fromkeys(confirmed, stamp)}
                updated = {**self.sync_times, map_id:times}
                await self.sync_store.async_save(updated)
                self.sync_times = updated
                self._attr_extra_state_attributes["profile_sync"] = times
                self.async_write_ha_state()
            else:
                confirmed = {}
            if len(confirmed) != len(profiles):
                missing = ", ".join(sorted(set(profiles)-set(confirmed)))
                raise HomeAssistantError("Nicht bestätigt: "+missing+". Xiaomi Home prüfen, nicht erneut senden.")

    async def async_rename_xiaomi_room(self, map_id, room_id, name, previous_name, confirm, category=None):
        coord = self.hass.data.get("xcme_wall_maps", {}).get(self._host)
        rid = str(room_id)
        if (not coord or not confirm or not map_id.isdigit() or int(map_id) <= 0
                or not name.isprintable() or name.strip() != name or (name == previous_name and category is None)
                or self._lock.locked() or self.wall_busy
                or self._device.profile.profile_id != "xtl.xm2216"):
            raise HomeAssistantError("Name oder Kartenstatus ungültig")

        async def read_label():
            before = coord.data.last_successful_update_timestamp
            await coord.force_update_data()
            result = coord.data
            data = result.map_data
            if (not coord.last_update_success or result.status.name != "OK" or not data
                    or not result.last_successful_update_timestamp
                    or before == result.last_successful_update_timestamp
                    or data.additional_parameters.get("jonr_map_id") != map_id):
                return None
            label = getattr(data, "_jonr_labels", {}).get(rid)
            return label

        async with self._lock:
            generation = self._stop_generation
            await self._read_floors(map_id, force=True)
            label = await read_label()
            if ([str(r["id"]) for r in self._saved_maps if r["cur"]] != [map_id]
                    or not label or label["name"] != previous_name or label.get("category") is None):
                raise HomeAssistantError("Karte oder Raum geändert. Bitte neu laden.")
            expected = {**label, "name": name, "category": category or label["category"]}
            payload = xtl_room_info_payload(int(map_id), [dict(roomId=room_id, **expected)])
            send = self._device.xtl_send_room_info
            await self._backup_styles(map_id, self._map())
            status = await self.hass.async_add_executor_job(self._device.status)
            if (status.raw_status not in (9, 13) or status.fault != 0 or status.station_error_raw != 0
                    or status.station_status_raw not in ("Charging", "ChargeAsleep", "Charged")
                    or self._cycle_active or self._room_job or self._zone_job or self.wall_busy
                    or generation != self._stop_generation or monotonic()-self._last_request < 15):
                raise HomeAssistantError("Nur an freier Station möglich")
            self._last_request = monotonic()
            try:
                await self.hass.async_add_executor_job(send, [payload])
                for delay in (2, 4):
                    await asyncio.sleep(delay)
                    if await read_label() == expected:
                        self.async_schedule_update_ha_state(True)
                        return
            except Exception as exc:
                raise HomeAssistantError("Änderung unbestätigt. Xiaomi Home prüfen.") from exc
            raise HomeAssistantError("Änderung unbestätigt. Xiaomi Home prüfen.")

    async def async_set_room_style(self, map_id, room_id, **fields):
        async with self._lock:
            info = self.hass.data.get("xcme_jonr_maps", {}).get(self._host)
            rid = str(room_id)
            if not info or map_id in ("", "None", "0") or info[4] != map_id or rid not in info[2]:
                raise HomeAssistantError("Karte oder Raum nicht mehr verfügbar")
            rooms = dict(self.styles.get(map_id, {}))
            targets = {str(n) for n in fields.get("copy_to", [])} - {rid}
            if targets and (not fields.get("mode") or not targets.issubset(info[2])):
                raise HomeAssistantError("Ungültiges Profil oder Zielraum nicht mehr verfügbar")
            style = {k: fields[k] for k in ("name", "category", "icon", "color") if fields.get(k)}
            if fields.get("mode"):
                profile = {k: fields[k] for k in ("mode", "passes", "fan", "water", "route") if fields.get(k)}
                style.update(profile)
                for target in targets:
                    rooms[target] = {**rooms.get(target, {}), **profile}
            if style:
                rooms[rid] = style
            else:
                rooms.pop(rid, None)
            updated = {**self.styles, map_id: rooms}
            await self._backup_styles(map_id, info)
            await self.style_store.async_save(updated)
            self.styles = updated
            self.hass.data["xcme_room_styles"][self._host] = updated
            self._attr_extra_state_attributes = {**self._attr_extra_state_attributes, "room_styles": rooms}
            self.async_write_ha_state()
            async_dispatcher_send(self.hass, f"xcme_styles_{self._host}")

    async def async_clean_rooms(self, room_ids, mode, map_id, passes=None, fan=None, water=None, use_profiles=False):
        await self._start_selection(room_ids, mode, map_id, passes, fan=fan, water=water, use_profiles=use_profiles)

    def _room_payloads(self, map_id, room_ids, profiles=None):
        core = self._device.core
        if not str(map_id).isdigit() or int(map_id) <= 0 or not core.customization_rooms:
            raise HomeAssistantError("Raumprofile für diese Karte nicht verfügbar")
        if profiles is None:
            profiles = self.styles.get(map_id, {})
        params = []
        for rid in room_ids:
            profile = profiles.get(str(rid), {})
            mode = profile.get("mode", "both")
            if mode not in ("both", "sweep", "mop"):
                raise HomeAssistantError("Erst saugen, dann wischen nur als gemeinsamer Auftrag möglich")
            params.append(dict(R=int(rid), K=core.modes[mode],
                               F=core.fan_speeds[profile.get("fan", "standard")],
                               W=core.water_levels[profile.get("water", "mid")],
                               C=profile.get("passes", 1), D=core.routes[profile.get("route", "daily")]))
        return xtl_preference_payloads(int(map_id), params)

    async def _start_selection(self, room_ids, mode, map_id, passes, zone=None, fan=None, water=None, use_profiles=False, scheduled=None, manual=False):
        generation = self._stop_generation
        async with self._lock:
            if scheduled:
                key, claim, expected = scheduled
                if (self._attr_extra_state_attributes or {}).get("active_floor") != map_id:
                    raise HomeAssistantError("Andere Karte aktiv")
                if (self.schedules.get(key) is not claim or generation != expected or self._cycle_active
                        or self._room_job or monotonic() - self._last_request < 15):
                    raise HomeAssistantError("Roboter beschäftigt")
                status = await self.hass.async_add_executor_job(self._device.status)
                now = dt_util.now()
                if not manual and claim["last"] != now.strftime("%Y-%m-%d %H:%M"):
                    raise HomeAssistantError("Termin verpasst")
                reason = blocked(status, read_settings(status, self._device.core).get("disturb"),
                                 xtl_dnd_label(xtl_parse_dnd(status.disturb_time_raw)), now)
                if reason:
                    raise HomeAssistantError(reason)
            info = self._map()
            if zone:
                l, t, r, b = info[1]
                x1, y1, x2, y2 = zone
                if map_id != info[4] or not (l <= x1 < x2 <= r and t <= y1 < y2 <= b):
                    raise HomeAssistantError("Karte oder Zone nicht mehr gültig")
            elif (not room_ids or len(set(room_ids)) != len(room_ids) or map_id != info[4]
                  or any(str(i) not in info[2] for i in room_ids)):
                raise HomeAssistantError("Karte oder Raumauswahl nicht mehr gültig")
            payloads = self._room_payloads(map_id, room_ids) if use_profiles else []
            if generation != self._stop_generation or self._remote_stop_lock.locked() or self.wall_busy:
                raise HomeAssistantError("Auftrag abgebrochen oder Kartenabgleich läuft")
            if monotonic() - self._last_request < 15 and (not self._room_job or not self._room_job["started"]):
                raise HomeAssistantError("Bitte auf die Rückmeldung des Roboters warten")
            self._last_request = monotonic()
            try:
                if not scheduled:
                    await self.hass.async_add_executor_job(prepare_job, self._device)
                self._room_job = None
                self._zone_job = None
                if payloads:
                    fan = water = None
                    for index, payload in enumerate(payloads):
                        if index:
                            await asyncio.sleep(0.5)
                        if generation != self._stop_generation or self._map()[4] != map_id:
                            raise ValueError("Profilübertragung abgebrochen")
                        await self.hass.async_add_executor_job(self._device.xtl_send_customization, [payload])
                for setter, level in ((self._device.set_fan_speed, fan), (self._device.set_water_level, water)):
                    if level and generation == self._stop_generation:
                        await self.hass.async_add_executor_job(setter, level)
                if generation != self._stop_generation or self._map()[4] != map_id:
                    raise ValueError("Start abgebrochen")
                await self.hass.async_add_executor_job(
                    partial(self._device.start_rooms, room_ids, "custom" if payloads else mode,
                            None if payloads else passes, zone=zone))
            except Exception as exc:
                raise HomeAssistantError(f"JONR: {exc}") from exc
            if zone:
                self._zone_job = dict(map=map_id, bounds=list(zone), mode=mode, started=False)
                self._attr_extra_state_attributes = {**self._attr_extra_state_attributes,
                                                     "zone_job": dict(self._zone_job), "room_job": None}
                self.async_write_ha_state()
            if room_ids:
                attrs = self._attr_extra_state_attributes
                settings = dict(ids=list(map(str, room_ids)), mode=mode, map=map_id, passes=passes or 1,
                                use_profiles=bool(payloads), fan=fan or self._attr_fan_speed,
                                water=water or {0:"low", 1:"mid", 2:"high"}.get(attrs.get("water_level_raw")))
                self._room_job = dict(settings, seen=[], started=False, job_id=str(monotonic()))
                self.preferences.setdefault("last_jobs", {})[str(map_id)] = settings
                self._attr_extra_state_attributes = {**attrs, "room_job": self._room_job, "last_room_job": settings,
                                                     "zone_job": None}
                self.async_write_ha_state()
                try:
                    await self.preference_store.async_save(self.preferences)
                except OSError as exc:
                    raise HomeAssistantError("Auftrag gesendet, Verlauf nicht gespeichert") from exc
        self.async_schedule_update_ha_state(True)

    def _map(self):
        info = self.hass.data.get("xcme_jonr_maps", {}).get(self._host)
        if not info or monotonic() - info[0] > 120:
            raise HomeAssistantError("No current JONR map for this host")
        return info

    async def async_clean_room(self, room_id):
        if str(room_id) not in self._map()[2]:
            raise HomeAssistantError("Unknown room_id")
        await self._command(partial(self._device.clean_segments, [room_id]))

    async def async_clean_zone(self, x1, y1, x2, y2, map_id=None, mode=None, passes=None):
        if any(value is not None for value in (map_id, mode, passes)):
            if not mode or not map_id:
                raise HomeAssistantError("Modus und Karten-ID erforderlich")
            return await self._start_selection([], mode, map_id, passes, (x1,y1,x2,y2))
        left, top, right, bottom = self._map()[1]
        if not (left <= x1 < x2 <= right and top <= y1 < y2 <= bottom):
            raise HomeAssistantError("Invalid zone: check zone_bounds")
        await self._command(partial(self._device.start_zone_clean, [(x1,y1,x2,y2)]))

    async def async_start_station(self, cycle):
        generation = self._stop_generation
        def replace_cycle():
            prepare_job(self._device, station=True)
            if generation == self._stop_generation:
                start_cycle(self._device, cycle)
        await self._command(replace_cycle)
        self._refresh_station()

    async def async_stop_station(self, cycle):
        await self._command(partial(stop_cycle, self._device, cycle))
        self._refresh_station()

    def _cancel_station_refresh(self):
        for timer in self._station_timers:
            timer.cancel()
        self._station_timers.clear()

    def _refresh_station(self):
        # The device can acknowledge before its station status changes.
        def refresh():
            if self.hass:
                self.async_schedule_update_ha_state(True)

        self._cancel_station_refresh()
        for delay in (2, 8):
            self._station_timers.append(self.hass.loop.call_later(delay, refresh))

    async def async_set_quiet_hours(self, start, end):
        if start == end or not xtl_dnd_label(self._dnd):
            raise HomeAssistantError("Ruhezeit fehlt oder Anfang und Ende sind gleich")
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
        payload = xtl_dnd_merged(self._dnd, start_hour=sh, start_min=sm, end_hour=eh, end_min=em)
        await self._command(partial(self._device.xtl_send_dnd_time, [payload]))

    async def async_reset_consumable(self, consumable):
        attrs = self._attr_extra_state_attributes or {}
        if not self.available or consumable not in (attrs.get("consumable_types") or ()):
            raise HomeAssistantError("Verbrauchsmaterial nicht verfügbar")
        await self._command(partial(self._device.reset_consumable, consumable))

    async def async_configure_robot(self, setting, value):
        try:
            command = setting_command(self._device, setting, value)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
        await self._command(command)

    async def async_set_water_level(self, level):
        await self._command(partial(self._device.set_water_level, level))

    async def async_set_fan_speed(self, fan_speed, **kwargs):
        if fan_speed not in self._attr_fan_speed_list:
            raise HomeAssistantError("Unknown JONR fan speed")
        await self._command(partial(self._device.set_fan_speed, fan_speed))

    async def _command(self, method):
        async with self._lock:
            try:
                await self.hass.async_add_executor_job(method)
            except Exception as exc:
                raise HomeAssistantError("JONR command failed") from exc
        self.async_schedule_update_ha_state(True)

    async def async_start(self):
        generation = self._stop_generation

        def start_or_resume():
            core = self._device.core
            raw = self._device._batch_get([core.status]).get(core.status)
            if raw == 6:
                if generation == self._stop_generation:
                    self._device.start(activity="paused")
                return
            if raw is None or self._attr_activity == VacuumActivity.PAUSED:
                raise ValueError("Pause nicht bestätigt")
            prepare_job(self._device)
            if generation == self._stop_generation:
                self._device.start()

        await self._command(start_or_resume)

    async def async_pause(self):
        await self._command(self._device.pause)

    async def async_stop(self, **kwargs):
        self._stop_generation += 1
        self._drive_cancel.set()
        await self._command(partial(stop_actions, self._device))
        self._zone_job = None
        self._room_job = None
        self._cycle_active = self._cycle_wet = False
        self._refresh_station()

    async def async_return_to_base(self, **kwargs):
        generation = self._stop_generation
        def return_after_stop():
            prepare_job(self._device)
            if generation == self._stop_generation:
                self._device.return_home()
        await self._command(return_after_stop)
        self._room_job = None
        self._zone_job = None

    async def async_locate(self, **kwargs):
        await self._command(self._device.locate)
