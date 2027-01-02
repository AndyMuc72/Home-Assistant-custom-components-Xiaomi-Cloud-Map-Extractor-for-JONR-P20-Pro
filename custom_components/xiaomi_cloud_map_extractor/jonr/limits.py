"""Read XTL restrictions without exposing unrelated map or account data."""
import base64
import re
from collections import Counter


def describe_map(fields, rooms, pixels):
    """Report shapes and a histogram only, never raw metadata or coordinates."""
    def describe(index, value):
        types = {}
        if isinstance(value, list):
            for row in value[:64]:
                if isinstance(row, dict):
                    for key, item in row.items():
                        if len(types) < 40 and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,39}", str(key)):
                            types.setdefault(key, set()).add(type(item).__name__)
        return dict(source=type(fields[index]).__name__ if len(fields)>index else "missing",
                    count=len(value) if isinstance(value, (list,str)) else None,
                    keys={k:sorted(v) for k,v in types.items()})

    return {"3": describe(3, rooms), "6": describe(6, fields[6] if len(fields)>6 else None),
            "8": describe(8, fields[8] if len(fields)>8 else None),
            "pixel_counts": {str(k):v for k,v in sorted(Counter(pixels).items())}}


def index_rooms(rooms):
    result = {}
    for row in rooms if isinstance(rooms, list) else []:
        if not isinstance(row, dict):
            continue
        key = row.get("room_id", row.get("id", row.get("roomId")))
        if re.fullmatch(r"[0-9]{1,6}", str(key)):
            result[int(key)] = row
    return result


def room_details(rooms_by_id, visible):
    """Keep Xiaomi values separate from HA overrides and omit unsupported codes."""
    fields = {
        "mode": ("mode", ("both", "sweep", "mop")),
        "wind": ("fan", ("quiet", "standard", "strong", "turbo")),
        "water": ("water", ("low", "mid", "high")),
        "drag": ("route", ("fast", "daily", "fine")),
    }
    result = {}
    for rid, room in rooms_by_id.items():
        if rid not in visible:
            continue
        raw = room.get("prefer")
        pref = {k: v for k, v in raw.items()
                if k in (*fields, "order", "count") and type(v) is int} if isinstance(raw, dict) else {}
        profile = {target: options[pref[key]] for key, (target, options) in fields.items()
                   if key in pref and 0 <= pref[key] < len(options)}
        if pref.get("count") in (1, 2):
            profile["passes"] = pref["count"]
        neighbors = room.get("neibs")
        if isinstance(neighbors, str):
            neighbors = neighbors.split(",")
        adjacent = sorted({int(str(n).strip()) for n in neighbors
                           if re.fullmatch(r"[0-9]{1,6}", str(n).strip())
                           and int(str(n).strip()) in visible and int(str(n).strip()) != rid}
                          ) if isinstance(neighbors, list) else []
        kind = room.get("type")
        result[str(rid)] = dict(type=kind[:40] if isinstance(kind, str) else None,
                                prefer=pref, profile=profile, neibs=adjacent,
                                neibs_size=room.get("neibs_size") if type(room.get("neibs_size")) is int else None)
    return result


def _category(room):
    value = room.get("category")
    if type(value) is int:
        return value
    value = room.get("type")
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value) else None


def room_labels(rooms_by_id, visible):
    return {str(key): {"name": room["name"],
                       "category": _category(room)}
            for key, room in rooms_by_id.items() if key in visible and isinstance(room.get("name"), str)}


def decode_carpets(fields):
    """Virtual carpets (6) and optional per-carpet preferences (8), never restrictions."""
    data = fields[6] if len(fields) > 6 else None
    if not isinstance(data, str) or len(data) > 32768:
        return {"status": "missing" if data is None else "invalid", "areas": []}
    try:
        raw = base64.b64decode("".join(data.split()), validate=True).decode("ascii")
    except ValueError:
        return {"status": "invalid", "areas": []}
    prefs = fields[8] if len(fields) > 8 else None
    by_id = {p["id"]: p for p in prefs if isinstance(p, dict)
             and type(p.get("id")) is int} if isinstance(prefs, list) else {}
    areas = []
    records = [r for r in raw.split(";") if r.strip()]
    for record in records[:128]:
        try:
            cid, shape, *coords = map(int, record.split(","))
        except ValueError:
            continue
        if cid < 0 or shape != 1 or len(coords) not in (4, 8) or any(abs(c)>100000 for c in coords):
            continue
        points = list(zip(coords[::2], coords[1::2]))
        if len(points) == 2:
            (x,y),(u,v) = points
            points = [(x,y),(u,y),(u,v),(x,v)]
        if len(set(points)) != 4:
            continue
        pref = by_id.get(cid, {})
        settings = {k: pref[k] for k in ("prefer", "first", "boost", "twice")
                    if type(pref.get(k)) is int and pref[k] in range(4 if k=="prefer" else 2)}
        areas.append(dict(id=cid, points=[list(p) for p in points], settings=settings))
    return {"areas": areas, "status": "ok" if len(areas)==len(records) else "partial",
            "skipped": len(records)-len(areas)}


def decode_limits(fields):
    overlays = []
    report = {"counts": {"wall": 0, "no_go": 0, "no_mop": 0}, "fields": {}, "areas": []}
    for index, kind in ((4, "vacuum"), (5, "mop")):
        source = report["fields"][str(index)] = {"status": "missing"}
        if len(fields) <= index or fields[index] is None:
            continue
        value = fields[index]
        source["status"] = "invalid"
        if not isinstance(value, str):
            continue
        try:
            raw = base64.b64decode("".join(value.split()), validate=True).decode("ascii")
        except ValueError:
            continue
        if not raw.strip(" ;\r\n\t"):
            source["status"] = "empty"
            continue
        if len(raw) <= 4096 and re.fullmatch(r"[0-9.,; +\-\r\n\t]+", raw):
            source["raw"] = raw
        records = raw.split(";")
        skipped = sum(bool(r.strip()) for r in records[128:])
        for record in records[:128]:
            if not record.strip():
                continue
            try:
                rid, shape, *coords = [int(float(x)) for x in record.split(",") if x.strip()]
                if len(coords) not in (4, 8) or any(abs(x) > 100000 for x in coords):
                    raise ValueError
            except (ValueError, OverflowError):
                skipped += 1
                continue
            mode = "wall" if shape == 1 and kind == "vacuum" else kind
            points = list(zip(coords[::2], coords[1::2]))
            overlays.append((mode, points))
            label = {"wall": "wall", "vacuum": "no_go", "mop": "no_mop"}[mode]
            report["counts"][label] += 1
            report["areas"].append({"field": index, "id": rid, "type": shape,
                                    "kind": label, "points": [list(p) for p in points]})
        source.update(status="partial" if skipped else "ok", skipped=skipped)
    return overlays, report
