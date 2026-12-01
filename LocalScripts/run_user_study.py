#!/usr/bin/env python3
"""
Runs the Harokopio (HUA) emergency scenario of the user study against the
local server, one task at a time.

The script seeds the scenario (safe zone, citizen, realistic fire and debris,
a misplaced fire detection), then walks the researcher through the
five tasks. For each task it prints what to tell the participant, times the
task between two presses of Enter, reads back what the participant changed on
the server and records it. Task 5 drops a new debris pile at BLOCKAGE.
T4 and T5 are scored against two reference safe routes (see --record-routes).

Before running:
  1. python LocalScripts/local_geojson_server.py
  2. Open the TRIFFID scene with the Harokopio reconstruction, the app pointed
     at the local server, and press Play (or start the headset build).
     The realistic fire and debris are objects placed by hand under Map Origin,
     inactive in the scene. JsonSpawner > Scenario Objects shows each one while
     the server has a feature of its class (scene_fire, scene_debris,
     scene_blockage).

Once, to record the safe zone and the two reference safe routes:
    python LocalScripts/run_user_study.py --setup-only
    (draw the safe zone in the AR)
    python LocalScripts/run_user_study.py --record-safe-zone
    (draw an Unsafe polygon around the fire: where the Task 2 fire icon belongs)
    python LocalScripts/run_user_study.py --record-fire-zone
    (draw the unsafe zone in the AR: the expected Task 3 restricted area)
    python LocalScripts/run_user_study.py --record-unsafe-zone
    (draw the two safe routes from the safe zone to the citizen in the AR)
    python LocalScripts/run_user_study.py --record-routes

Then, per participant:
    python LocalScripts/run_user_study.py --participant P01
    python LocalScripts/run_user_study.py --setup-only      (seed the scene, e.g. for a pilot)
    python LocalScripts/run_user_study.py --cleanup         (remove the study features)

Results go to LocalScripts/study_runs/<participant>_<time>/ (session.json and a
server snapshot after each task) and one row per task is appended to
LocalScripts/study_runs/study_summary.csv.
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

FEATURES = "/wp-json/map-manager/v1/features"
STATUS = "/wp-json/observer-sync/v1/status"
MQTT_LATEST = "/wp-json/mqtt/v1/latest"

HERE = os.path.dirname(os.path.abspath(__file__))
STUDY_PREFIX = "study_"
SOURCE = "UGV detection"

# ---------------------------------------------------------------- scenario --
# Coordinates are [longitude, latitude] or [longitude, latitude, altitude].
# Without an altitude the app puts the feature on the reconstructed surface.

# Zones drawn by the researcher in the AR. The safe zone (--record-safe-zone)
# is shown to participants; SAFE_ZONE is used until one is recorded. The unsafe
# zone (--record-unsafe-zone) is a hidden answer key for the restricted area
# participants draw in Task 3.
SAFE_ZONE_FILE = os.path.join(HERE, "study_safe_zone.json")
UNSAFE_ZONE_FILE = os.path.join(HERE, "study_unsafe_zone.json")
# Task 2 answer key: the area around the fire, drawn as an Unsafe polygon and
# saved with --record-fire-zone. The fire icon counts as correctly placed inside it.
FIRE_ZONE_FILE = os.path.join(HERE, "study_fire_zone.json")
# "draw": the polygon class drawn in the AR. Only the safe zone is shown to participants.
ZONES = {
    "safe": {"id": "study_safe_zone", "file": lambda: SAFE_ZONE_FILE, "color": "#4ADE80", "draw": "safe"},
    "unsafe": {"id": "study_unsafe_zone", "file": lambda: UNSAFE_ZONE_FILE, "color": "#FF5C4C", "draw": "unsafe"},
    "fire": {"id": "study_fire_zone", "file": lambda: FIRE_ZONE_FILE, "color": "#FF5C4C", "draw": "unsafe"},
}
SAFE_ZONE = [
    [23.7086236, 37.9607055],
    [23.7085278, 37.9607965],
    [23.7086451, 37.9608782],
    [23.7087410, 37.9607857],
    [23.7086236, 37.9607055],
]
CITIZEN = [23.7071164, 37.9610947]


def recorded_zone(kind: str) -> Optional[List[List[float]]]:
    path = ZONES[kind]["file"]()
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)["coordinates"]


def safe_zone_ring() -> List[List[float]]:
    return recorded_zone("safe") or SAFE_ZONE


def zone_feature(kind: str, ring: List[List[float]]) -> Dict[str, Any]:
    zone = ZONES[kind]
    return {"type": "Feature", "id": zone["id"],
            "properties": {"class": kind, "id": zone["id"], "confidence": 1.0, "category": "navigation",
                           "source": "Ground Station", "altitude_m": None, "marker-color": zone["color"],
                           "fill": zone["color"], "fill-opacity": 0.25},
            "geometry": {"type": "Polygon", "coordinates": [copy.deepcopy(ring)]}}
# Realistic pack objects placed by hand under Map Origin in TRIFFID.unity. The
# app only switches them on; these coordinates (their scene positions converted
# with Scenes/Harokopio/harokopio.json) are used for scoring.
FIRE = [23.70787812, 37.96061527, 75.482]
DEBRIS = [23.70814758, 37.96100801, 73.705]

# Task 2: detections the UGV reported in the wrong place. The participant
# moves each onto the object it describes ("target").
MISPLACED = {
    "study_poi_fire": {"class": "fire", "at": [23.7087875, 37.961307], "target": FIRE, "confidence": 0.62, "zone": "fire"},
}

# Task 5: the new blockage (a realistic debris pile and its detection).
BLOCKAGE = [23.7081712, 37.96163173, 71.648]

# Ground truth: the two safe routes from the citizen to the safe zone, drawn
# once by the researcher in the AR and saved with --record-routes. The shorter
# is the expected Task 4 route ("T4"), the longer the expected detour after
# the blockage ("T5"). Never shown to participants.
REFERENCE_ROUTES = os.path.join(HERE, "study_reference_routes.json")

OBSTACLE_CLASSES = {"debris", "barrier", "barrel", "hole", "mud", "water", "building"}
ROUTE_CLASSES = {"responder_path", "responders_path", "ugv_path"}

# Distances, metres.
ENDPOINT_TOLERANCE = 10.0   # route end counts as reaching the safe zone / the citizen end of the ground truth
CITIZEN_TOLERANCE = 25.0    # without ground truth: route end counts as reaching the citizen icon
ON_TARGET = 3.0             # a moved POI counts as correctly placed
HAZARD_CLEARANCE = 4.0      # reported only: how close the route passes the fire and debris


def point(fid: str, cls: str, lonlat: List[float], confidence: float, category: Optional[str] = None,
          source: str = SOURCE, color: Optional[str] = None) -> Dict[str, Any]:
    props: Dict[str, Any] = {"class": cls, "id": fid, "confidence": confidence,
                             "category": category or cls, "source": source, "altitude_m": None}
    if color:
        props["marker-color"] = color
    return {"type": "Feature", "id": fid, "properties": props,
            "geometry": {"type": "Point", "coordinates": list(lonlat)}}


def scenario_features() -> List[Dict[str, Any]]:
    features = [
        zone_feature("safe", safe_zone_ring()),
        point("study_citizen", "citizen", CITIZEN, 0.93),
        # Switch on the hand-placed realistic objects (not POIs, not editable).
        point("study_prop_fire", "scene_fire", FIRE, 1.0, "scenario", "Study script"),
        point("study_prop_debris", "scene_debris", DEBRIS, 1.0, "scenario", "Study script"),
        # No debris icons: the participant marks the debris (Task 3).
    ]
    for fid, spec in MISPLACED.items():
        features.append(point(fid, spec["class"], spec["at"], spec["confidence"]))
    return features


# ---------------------------------------------------------------- geometry --
REF_LAT = math.radians(37.9608)
M_PER_DEG_LAT = 111132.92 - 559.82 * math.cos(2 * REF_LAT) + 1.175 * math.cos(4 * REF_LAT)
M_PER_DEG_LON = 111412.84 * math.cos(REF_LAT) - 93.5 * math.cos(3 * REF_LAT)

Pt = Tuple[float, float]


def xy(c: List[float]) -> Pt:
    return (c[0] * M_PER_DEG_LON, c[1] * M_PER_DEG_LAT)


def dist(a: List[float], b: List[float]) -> float:
    (ax, ay), (bx, by) = xy(a), xy(b)
    return math.hypot(ax - bx, ay - by)


def seg_dist(p: Pt, a: Pt, b: Pt) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def polyline_dist(c: List[float], line: List[List[float]]) -> float:
    p = xy(c)
    pts = [xy(v) for v in line]
    if len(pts) == 1:
        return math.hypot(p[0] - pts[0][0], p[1] - pts[0][1])
    return min(seg_dist(p, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def inside(c: List[float], ring: List[List[float]]) -> bool:
    x, y = xy(c)
    pts = [xy(v) for v in ring]
    result = False
    for i in range(len(pts)):
        (x1, y1), (x2, y2) = pts[i], pts[i - 1]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            result = not result
    return result


def ring_dist(c: List[float], ring: List[List[float]]) -> float:
    """0 inside the polygon, else the distance to its outline."""
    return 0.0 if inside(c, ring) else polyline_dist(c, ring)


def area_overlap(ring_a: List[List[float]], ring_b: List[List[float]], step_m: float = 0.5) -> Dict[str, float]:
    """Areas of two polygons and of their overlap, by sampling a 0.5 m grid."""
    pts = [xy(c) for c in ring_a + ring_b]
    x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
    y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
    cell = step_m * step_m
    a = b = both = 0
    y = y0 + step_m / 2
    while y < y1:
        x = x0 + step_m / 2
        while x < x1:
            c = [x / M_PER_DEG_LON, y / M_PER_DEG_LAT]
            ia, ib = inside(c, ring_a), inside(c, ring_b)
            a += ia
            b += ib
            both += ia and ib
            x += step_m
        y += step_m
    union = a + b - both
    return {"area_m2": round(a * cell), "truth_area_m2": round(b * cell),
            "iou": round(both / union, 2) if union else 0.0,
            "covers_truth": round(both / b, 2) if b else 0.0}


def centroid(ring: List[List[float]]) -> List[float]:
    pts = ring[:-1] if len(ring) > 1 and ring[0][:2] == ring[-1][:2] else ring
    return [sum(c[0] for c in pts) / len(pts), sum(c[1] for c in pts) / len(pts)]


def segments_cross(a: Pt, b: Pt, c: Pt, d: Pt) -> bool:
    def orient(p: Pt, q: Pt, r: Pt) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return (orient(a, b, c) * orient(a, b, d) < 0) and (orient(c, d, a) * orient(c, d, b) < 0)


def line_enters_ring(line: List[List[float]], ring: List[List[float]]) -> bool:
    if any(inside(v, ring) for v in line):
        return True
    lp, rp = [xy(v) for v in line], [xy(v) for v in ring]
    return any(segments_cross(lp[i], lp[i + 1], rp[j], rp[j + 1])
               for i in range(len(lp) - 1) for j in range(len(rp) - 1))


def densify(line: List[List[float]], step_m: float = 2.0) -> List[List[float]]:
    total = length(line)
    n = max(1, int(total // step_m))
    return [along(line, i / n) for i in range(n + 1)] if total > 0 else [line[0][:2]]


def deviation(line: List[List[float]], reference: List[List[float]]) -> Dict[str, float]:
    """Mean and maximum distance (both directions) between two routes."""
    a = [polyline_dist(c, reference) for c in densify(line)]
    b = [polyline_dist(c, line) for c in densify(reference)]
    return {"mean_m": round((sum(a) + sum(b)) / (len(a) + len(b)), 1), "max_m": round(max(a + b), 1)}


def length(line: List[List[float]]) -> float:
    return sum(dist(line[i], line[i + 1]) for i in range(len(line) - 1))


def along(line: List[List[float]], fraction: float) -> List[float]:
    target = length(line) * fraction
    for i in range(len(line) - 1):
        step = dist(line[i], line[i + 1])
        if step > 0 and target <= step:
            t = target / step
            return [round(line[i][k] + t * (line[i + 1][k] - line[i][k]), 7) for k in (0, 1)]
        target -= step
    return [line[-1][0], line[-1][1]]


# ------------------------------------------------------------------ server --
class Server:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json", "X-AR2-Test": "user-study"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8") or "null")

    def features(self) -> List[Dict[str, Any]]:
        return list(self.call("GET", FEATURES).get("features") or [])

    def put(self, feature: Dict[str, Any]) -> None:
        self.call("PUT", FEATURES, feature)

    def delete(self, fid: str) -> None:
        try:
            self.call("DELETE", f"{FEATURES}/{fid}")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise

    def announce(self) -> None:
        """Tells the app the server changed, as the web frontend does."""
        self.call("PATCH", STATUS, {"fe_updated": 1})

    def settled(self, quiet_s: float = 3.0, limit_s: float = 25.0) -> List[Dict[str, Any]]:
        """Waits until the app has finished uploading the participant's edits."""
        start = time.time()
        last = json.dumps(self.features(), sort_keys=True)
        stable_since = time.time()
        while time.time() - start < limit_s:
            time.sleep(1.0)
            now = json.dumps(self.features(), sort_keys=True)
            if now != last:
                last, stable_since = now, time.time()
            elif time.time() - stable_since >= quiet_s:
                break
        return json.loads(last)


# ---------------------------------------------------------------- features --
def fid_of(f: Dict[str, Any]) -> str:
    return str(f.get("id") or (f.get("properties") or {}).get("id") or "")


def cls_of(f: Dict[str, Any]) -> str:
    return str((f.get("properties") or {}).get("class") or "").strip().lower()


def is_scene_object(f: Dict[str, Any]) -> bool:
    return cls_of(f).startswith("scene_")


def gtype(f: Dict[str, Any]) -> str:
    return str((f.get("geometry") or {}).get("type") or "")


def coords(f: Dict[str, Any]) -> Any:
    return (f.get("geometry") or {}).get("coordinates")


def by_id(features: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {fid_of(f): f for f in features}


def changed_since(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> Tuple[list, list, list]:
    """(created, modified, deleted) between two server snapshots."""
    old, new = by_id(before), by_id(after)
    created = [f for k, f in new.items() if k not in old]
    modified = [f for k, f in new.items() if k in old and json.dumps(coords(f)) != json.dumps(coords(old[k]))]
    deleted = [k for k in old if k not in new]
    return created, modified, deleted


def routes(features: List[Dict[str, Any]], among: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    pool = among if among is not None else features
    lines = [f for f in pool if gtype(f) == "LineString" and not fid_of(f).startswith(STUDY_PREFIX)]
    planned = [f for f in lines if cls_of(f) in ROUTE_CLASSES]
    return planned or lines


def safe_ring(features: List[Dict[str, Any]]) -> List[List[float]]:
    f = by_id(features).get("study_safe_zone")
    return coords(f)[0] if f and gtype(f) == "Polygon" else safe_zone_ring()


def citizen_at(features: List[Dict[str, Any]]) -> List[float]:
    f = by_id(features).get("study_citizen")
    return coords(f) if f and gtype(f) == "Point" else CITIZEN


def judge_route(line: List[List[float]], features: List[Dict[str, Any]]) -> Dict[str, Any]:
    ring = safe_ring(features)
    citizen, citizen_tolerance = citizen_end()
    if citizen is None:
        citizen, citizen_tolerance = citizen_at(features), CITIZEN_TOLERANCE
    start, end = line[0], line[-1]
    forward = (ring_dist(start, ring), dist(end, citizen))
    backward = (ring_dist(end, ring), dist(start, citizen))
    safe_m, citizen_m = forward if sum(forward) <= sum(backward) else backward
    restricted = [f for f in features if gtype(f) == "Polygon" and cls_of(f) == "unsafe"]
    hazards = {fid_of(f): coords(f) for f in features if is_scene_object(f)}
    passes = {k: round(polyline_dist(c, line), 1) for k, c in hazards.items()}
    return {
        "vertices": len(line),
        "length_m": round(length(line), 1),
        "safe_zone_gap_m": round(safe_m, 1),
        "citizen_gap_m": round(citizen_m, 1),
        "connects": safe_m <= ENDPOINT_TOLERANCE and citizen_m <= citizen_tolerance,
        "enters_restricted_area": any(line_enters_ring(line, coords(p)[0]) for p in restricted),
        "enters_true_unsafe_zone": (line_enters_ring(line, recorded_zone("unsafe"))
                                    if recorded_zone("unsafe") else None),
        "closest_hazard_m": passes,
        "clear_of_hazards": all(v >= HAZARD_CLEARANCE for v in passes.values()),
        **compare_to_references(line),
    }


def load_references() -> Dict[str, List[List[float]]]:
    if not os.path.exists(REFERENCE_ROUTES):
        return {}
    with open(REFERENCE_ROUTES, encoding="utf-8") as f:
        return {r["name"]: r["coordinates"] for r in json.load(f)["routes"]}


def compare_to_references(line: List[List[float]]) -> Dict[str, Any]:
    references = load_references()
    if not references:
        return {"reference": None, "note": "no reference routes recorded (--record-routes)"}
    scores = {name: deviation(line, ref) for name, ref in references.items()}
    best = min(scores, key=lambda name: scores[name]["mean_m"])
    return {"follows_reference": best, "reference_deviation": scores}


def citizen_end() -> Tuple[Optional[List[float]], float]:
    """Where the ground-truth routes leave the citizen, and the tolerance around it."""
    refs = list(load_references().values())
    if not refs:
        return None, 0.0
    ends = [min((r[0], r[-1]), key=lambda c: dist(c, CITIZEN)) for r in refs]
    return [sum(c[0] for c in ends) / len(ends), sum(c[1] for c in ends) / len(ends)], ENDPOINT_TOLERANCE


def expected(task: str, judged: Dict[str, Any]) -> Dict[str, Any]:
    follows = judged.get("follows_reference")
    return {"expected_reference": task, "matches_expected": None if follows is None else follows == task}


# ------------------------------------------------------------------- tasks --
class Session:
    def __init__(self, server: Server, participant: str, out_dir: str) -> None:
        self.server = server
        self.participant = participant
        self.out_dir = out_dir
        self.baseline: List[Dict[str, Any]] = []
        self.snapshots: Dict[str, List[Dict[str, Any]]] = {}
        self.blockage: Optional[List[float]] = None
        self.route_id: Optional[str] = None
        self.log: Dict[str, Any] = {"participant": participant, "server": server.base,
                                    "started": now(), "tasks": []}

    def save(self) -> None:
        with open(os.path.join(self.out_dir, "session.json"), "w", encoding="utf-8") as f:
            json.dump(self.log, f, ensure_ascii=False, indent=2)

    def snapshot(self, name: str, features: List[Dict[str, Any]]) -> None:
        self.snapshots[name] = features
        with open(os.path.join(self.out_dir, f"features_{name}.json"), "w", encoding="utf-8") as f:
            json.dump({"type": "FeatureCollection", "features": features}, f, ensure_ascii=False, indent=2)


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def evaluate_t1(s: Session, before, after) -> Dict[str, Any]:
    return {}  # timed only


def evaluate_t2(s: Session, before, after) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    current = by_id(after)
    created, _, _ = changed_since(before, after)
    for fid, spec in MISPLACED.items():
        f = current.get(fid)
        note = "moved" if f else "deleted"
        if f is None:
            # Deleted and placed again: take the participant's new POI of the same class.
            same = [c for c in created if gtype(c) == "Point" and cls_of(c) == spec["class"]]
            if same:
                f = min(same, key=lambda c: dist(coords(c), spec["target"]))
                note = f"re-created as {fid_of(f)}"
        if f is None:
            result[fid] = {"status": "missing"}
            continue
        error = dist(coords(f), spec["target"])
        start_error = dist(spec["at"], spec["target"])
        if f is current.get(fid) and json.dumps(coords(f)) == json.dumps(coords(by_id(before)[fid])):
            note = "not moved"
        zone = recorded_zone(spec["zone"]) if spec.get("zone") else None
        result[fid] = {"status": note, "error_m": round(error, 2), "start_error_m": round(start_error, 1),
                       # Inside the recorded ground-truth polygon; without one, within ON_TARGET metres.
                       "on_target": inside(coords(f), zone) if zone else error <= ON_TARGET,
                       "judged_by": f"{spec['zone']} zone" if zone else f"{ON_TARGET:g} m radius"}
    return result


def evaluate_t3(s: Session, before, after) -> Dict[str, Any]:
    created, _, _ = changed_since(before, after)
    obstacles = [f for f in created if gtype(f) == "Point" and not is_scene_object(f)]
    areas = [f for f in created if gtype(f) == "Polygon"]
    props = {fid_of(f): coords(f) for f in after if is_scene_object(f)}
    return {
        "obstacles": [{"id": fid_of(f), "class": cls_of(f), "is_obstacle_class": cls_of(f) in OBSTACLE_CLASSES,
                       "nearest_prop_m": round(min(dist(coords(f), c) for c in props.values()), 1) if props else None}
                      for f in obstacles],
        "restricted_areas": [{"id": fid_of(f), "class": cls_of(f), "vertices": len(coords(f)[0]) - 1,
                              "covers": [k for k, c in props.items() if inside(c, coords(f)[0])],
                              **compare_to_unsafe_truth(coords(f)[0])}
                             for f in areas],
        "done": any(cls_of(f) in OBSTACLE_CLASSES for f in obstacles) and any(cls_of(f) == "unsafe" for f in areas),
    }


def compare_to_unsafe_truth(ring: List[List[float]]) -> Dict[str, Any]:
    truth = recorded_zone("unsafe")
    if not truth:
        return {"truth": None}
    return {"centroid_gap_m": round(dist(centroid(ring), centroid(truth)), 1), **area_overlap(ring, truth)}


def needs_area(before, after) -> Optional[str]:
    created, _, _ = changed_since(before, after)
    return None if any(gtype(f) == "Polygon" for f in created) else "the restricted area"


def needs_route(before, after) -> Optional[str]:
    created, modified, _ = changed_since(before, after)
    return None if routes(after, created + modified) else "the route"


def evaluate_t4(s: Session, before, after) -> Dict[str, Any]:
    created, modified, _ = changed_since(before, after)
    candidates = routes(after, created + modified)
    if not candidates:
        return {"route": None, "note": "no route found on the server"}
    route = candidates[-1]
    s.route_id = fid_of(route)
    judged = judge_route(coords(route), after)
    return {"route": s.route_id, "class": cls_of(route), "routes_drawn": len(candidates),
            **expected("T4", judged), **judged}


def before_t5(s: Session) -> None:
    s.blockage = list(BLOCKAGE)
    route = by_id(s.server.features()).get(s.route_id or "")
    if route is not None and gtype(route) == "LineString":
        gap = polyline_dist(BLOCKAGE, coords(route))
        print(f"  The blockage is {gap:.1f} m from the participant's route {s.route_id}.")
    # Hide the Task 4 route(s) so the participant plans afresh; they are kept
    # in features_T4.json and scored in T4.
    old_routes = routes(s.server.features())
    for f in old_routes:
        s.server.delete(fid_of(f))
    if old_routes:
        print(f"  Hid the Task 4 route ({', '.join(fid_of(f) for f in old_routes)}).")
    s.server.put(point("study_prop_blockage", "scene_blockage", s.blockage, 1.0, "scenario", "Study script"))
    # Its detection: a debris icon above it (no altitude, so the app puts it on the surface).
    s.server.put(point("study_poi_blockage", "debris", s.blockage[:2], 0.9))
    s.server.announce()
    print("  New blockage sent; it appears in the headset within a few seconds.")


def evaluate_t5(s: Session, before, after) -> Dict[str, Any]:
    created, modified, _ = changed_since(before, after)
    candidates = routes(after, created + modified)
    if not candidates:
        return {"blockage": s.blockage, "route": None, "note": "no new route drawn"}
    route = candidates[-1]
    line = coords(route)
    gap = polyline_dist(s.blockage, line) if s.blockage else None
    judged = judge_route(line, after)
    return {"blockage": s.blockage, "route": fid_of(route), **expected("T5", judged),
            "blockage_gap_m": None if gap is None else round(gap, 1),
            **judged}


TASKS: List[Dict[str, Any]] = [
    {"id": "T1", "title": "Locate fire, debris, and blocked passages",
     "say": "Look around the site. Find the fire, the debris and any passage that is blocked. "
            "Point at each one and tell me what it is.",
     "evaluate": evaluate_t1},
    {"id": "T2", "title": "Reposition misplaced POIs",
     "say": "A detection from the robot is in the wrong place. Find it and move it onto "
            "the object it describes.",
     "evaluate": evaluate_t2},
    {"id": "T3", "title": "Mark an obstacle and draw a restricted area",
     "say": "Add a marker for an obstacle, then draw a restricted (unsafe) area around the danger.",
     "evaluate": evaluate_t3, "needs": needs_area},
    {"id": "T4", "title": "Draw a safe route from the safe zone to the citizen",
     "say": "Plan a responders' route from the green safe zone to the citizen who needs help, "
            "keeping clear of the hazards.",
     "evaluate": evaluate_t4, "needs": needs_route},
    {"id": "T5", "title": "Update the route after a new blockage",
     "say": "A new blockage has been reported. Draw a new route from the safe zone to the citizen that avoids it.",
     "before": before_t5, "evaluate": evaluate_t5, "needs": needs_route},
]


# ----------------------------------------------------------------- running --
def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def setup(server: Server, keep_existing: bool, out_dir: Optional[str], stop_ugv: bool) -> List[Dict[str, Any]]:
    existing = server.features()
    if out_dir:
        with open(os.path.join(out_dir, "features_before_setup.json"), "w", encoding="utf-8") as f:
            json.dump({"type": "FeatureCollection", "features": existing}, f, ensure_ascii=False, indent=2)
    for f in existing:
        if not keep_existing or fid_of(f).startswith(STUDY_PREFIX):
            server.delete(fid_of(f))
    for f in scenario_features():
        server.put(f)
    if stop_ugv:
        server.call("PATCH", MQTT_LATEST, {"motion": {"enabled": False}})
    server.announce()
    removed = len(existing) if not keep_existing else sum(fid_of(f).startswith(STUDY_PREFIX) for f in existing)
    print(f"Scenario seeded: {len(scenario_features())} features (removed {removed} existing).")
    return server.features()


def record_routes(server: Server, keep_on_server: bool) -> int:
    found = routes(server.features())
    if len(found) < 2:
        print(f"Found {len(found)} route(s) on the server; draw both safe routes in the AR first.")
        return 1
    if len(found) > 2:
        for i, f in enumerate(found, 1):
            print(f"  {i}: {fid_of(f)} ({cls_of(f)}, {len(coords(f))} vertices, {length(coords(f)):.0f} m)")
        picked = ask("More than two routes on the server. Numbers of the two safe routes, e.g. '1 3': ").split()
        try:
            found = [found[int(i) - 1] for i in picked]
        except (ValueError, IndexError):
            found = []
        if len(found) != 2:
            print("Pick exactly two routes.")
            return 1
    saved = []
    found.sort(key=lambda f: length(coords(f)))
    for name, f in zip(("T4", "T5"), found):
        line = [c[:3] for c in coords(f)]
        saved.append({"name": name, "source_id": fid_of(f), "class": cls_of(f), "coordinates": line,
                      "length_m": round(length(line), 1),
                      "safe_zone_gap_m": round(min(ring_dist(line[0], safe_zone_ring()), ring_dist(line[-1], safe_zone_ring())), 1),
                      "citizen_gap_m": round(min(dist(line[0], CITIZEN), dist(line[-1], CITIZEN)), 1),
                      "blockage_gap_m": round(polyline_dist(BLOCKAGE, line), 1)})
    with open(REFERENCE_ROUTES, "w", encoding="utf-8") as f:
        json.dump({"recorded": now(), "routes": saved}, f, ensure_ascii=False, indent=2)
    for r, role in zip(saved, ("expected Task 4 route", "expected Task 5 detour")):
        print(f"Route {r['name']} = {role} ({r['source_id']}): {r['length_m']} m, {r['safe_zone_gap_m']} m from the safe zone, "
              f"{r['citizen_gap_m']} m from the citizen icon, {r['blockage_gap_m']} m from the Task 5 blockage.")
    print(f"Saved to {REFERENCE_ROUTES}")
    if not keep_on_server:
        for r in saved:
            server.delete(r["source_id"])
        server.announce()
        print("Removed both routes from the server so participants do not see them.")
    return 0


def record_zone(server: Server, kind: str) -> int:
    zone = ZONES[kind]
    label = "Safe" if zone["draw"] == "safe" else "Unsafe"
    drawn = [f for f in server.features()
             if gtype(f) == "Polygon" and cls_of(f) == zone["draw"] and not fid_of(f).startswith(STUDY_PREFIX)]
    if not drawn:
        print(f"No {label} polygon drawn in the AR found on the server. Draw one first.")
        return 1
    if len(drawn) > 1:
        for i, f in enumerate(drawn, 1):
            print(f"  {i}: {fid_of(f)} ({len(coords(f)[0]) - 1} corners)")
        picked = ask(f"More than one {label} polygon drawn. Number of the one to keep: ")
        if not picked.isdigit() or not 1 <= int(picked) <= len(drawn):
            print("Pick one of the numbers above.")
            return 1
        drawn = [drawn[int(picked) - 1]]
    f = drawn[0]
    ring = coords(f)[0]
    path = zone["file"]()
    with open(path, "w", encoding="utf-8") as out:
        json.dump({"recorded": now(), "source_id": fid_of(f), "coordinates": ring}, out, ensure_ascii=False, indent=2)
    print(f"{kind.capitalize()} zone {fid_of(f)} saved ({len(ring) - 1} corners) to {path}")
    if kind == "fire":
        print(f"  The fire object is {'inside' if inside(FIRE, ring) else 'OUTSIDE  <- check the polygon'} it; "
              f"the misplaced icon starts {'inside  <- move it' if inside(MISPLACED['study_poi_fire']['at'], ring) else 'outside'} it.")
    for name, line in (load_references().items() if kind != "fire" else []):
        if kind == "safe":
            gap = min(ring_dist(line[0], ring), ring_dist(line[-1], ring))
            note = "" if gap <= ENDPOINT_TOLERANCE else "  <- too far: record the routes again"
            print(f"  Route {name} ends {gap:.1f} m from it{note}")
        else:
            crosses = line_enters_ring(line, ring)
            print(f"  Route {name} {'ENTERS it  <- the ground truth should avoid it' if crosses else 'stays outside it'}")
    server.delete(fid_of(f))
    server.delete(zone["id"])
    if kind == "safe":
        # Sessions set it up as study_safe_zone.
        server.put(zone_feature(kind, ring))
        print("Replaced the scene's safe zone with the recorded one.")
    else:
        print(f"Removed it from the server: it is only used to score Task {2 if kind == 'fire' else 3}.")
    server.announce()
    return 0


def cleanup(server: Server) -> None:
    study = [fid_of(f) for f in server.features() if fid_of(f).startswith(STUDY_PREFIX)]
    for fid in study:
        server.delete(fid)
    server.announce()
    print(f"Removed {len(study)} study feature(s). Participant drawings were left in place.")


def run_task(s: Session, number: int, task: Dict[str, Any]) -> bool:
    """Times one task: it starts now and ends at the next Enter."""
    print(f"\n=== Task {number}/{len(TASKS)}  {task['id']}: {task['title']}")
    if "before" in task:
        task["before"](s)
    print(f"  Say: \"{task['say']}\"")
    before = s.server.features()
    if "needs" in task:
        print("  (Drawings are only saved when finished with the LEFT GRIP.)")
    started = time.time()
    print(f"  Timer running ({datetime.now():%H:%M:%S}).")
    while True:
        answer = ask("  Enter = task done (x = gave up, q = stop the session) ").lower()
        duration = time.time() - started
        print("  Saving the participant's edits...")
        after = s.server.settled()
        if answer in ("x", "q") or "needs" not in task:
            break
        missing = task["needs"](before, after)
        if not missing:
            break
        print(f"  Not on the server yet: {missing}. Ask the participant to finish it with the LEFT GRIP;")
        print("  the timer keeps running. Press Enter again once it is finished.")
    s.snapshot(task["id"], after)

    result = task["evaluate"](s, before, after)
    record = {"task": task["id"], "title": task["title"], "started": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
              "duration_s": round(duration, 1), "completed": answer not in ("x", "q"), "result": result}
    created, modified, deleted = changed_since(before, after)
    record["changes"] = {"created": [fid_of(f) for f in created], "moved": [fid_of(f) for f in modified], "deleted": deleted}
    s.log["tasks"].append(record)
    s.save()
    print(f"  {task['id']}: {record['duration_s']} s" + ("" if record["completed"] else " (not completed)"))
    if result:
        print("  " + json.dumps(result, ensure_ascii=False))
    return answer != "q"


def append_summary(s: Session, path: str) -> None:
    new_file = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["participant", "session_started", "task", "duration_s", "completed", "result"])
        for t in s.log["tasks"]:
            writer.writerow([s.participant, s.log["started"], t["task"], t["duration_s"], t["completed"],
                             json.dumps(t["result"], ensure_ascii=False)])


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the HUA emergency scenario of the user study against the local server")
    parser.add_argument("--server", default="http://127.0.0.1:8080", help="Address of local_geojson_server.py")
    parser.add_argument("--participant", help="Participant code, e.g. P01")
    parser.add_argument("--out", default=os.path.join(HERE, "study_runs"), help="Folder for the session logs")
    parser.add_argument("--setup-only", action="store_true", help="Seed the scenario and exit")
    parser.add_argument("--cleanup", action="store_true", help="Remove the study features and exit")
    parser.add_argument("--record-routes", action="store_true",
                        help="Save the two safe routes drawn in the AR as the hidden reference for scoring, then remove them from the server")
    parser.add_argument("--record-safe-zone", action="store_true",
                        help="Save the safe zone drawn in the AR; every session then sets it up from that file")
    parser.add_argument("--record-fire-zone", action="store_true",
                        help="Save an Unsafe polygon drawn around the fire as the Task 2 answer key, then remove it from the server")
    parser.add_argument("--record-unsafe-zone", action="store_true",
                        help="Save the unsafe zone drawn in the AR as the hidden answer key for Task 3, then remove it from the server")
    parser.add_argument("--keep-routes-on-server", action="store_true", help="With --record-routes: leave the routes on the server")
    parser.add_argument("--keep-existing", action="store_true", help="Keep non-study features already on the server")
    parser.add_argument("--keep-ugv-motion", action="store_true", help="Do not stop the simulated UGV movement")
    parser.add_argument("--start-at", type=int, default=1, choices=range(1, len(TASKS) + 1),
                        help="Resume at this task without seeding the scenario again")
    args = parser.parse_args()

    server = Server(args.server)
    try:
        server.features()
    except (urllib.error.URLError, OSError) as error:
        print(f"Could not reach {args.server}: {error}. Start LocalScripts/local_geojson_server.py first.")
        return 1

    if args.cleanup:
        cleanup(server)
        return 0
    if args.record_routes:
        return record_routes(server, args.keep_routes_on_server)
    if args.record_safe_zone:
        return record_zone(server, "safe")
    if args.record_unsafe_zone:
        return record_zone(server, "unsafe")
    if args.record_fire_zone:
        return record_zone(server, "fire")
    if args.setup_only:
        setup(server, args.keep_existing, None, not args.keep_ugv_motion)
        return 0

    participant = args.participant or ask("Participant code: ") or "anonymous"
    out_dir = os.path.join(args.out, f"{participant}_{datetime.now():%Y%m%d_%H%M%S}")
    os.makedirs(out_dir, exist_ok=True)
    session = Session(server, participant, out_dir)
    if not load_references():
        print(f"No reference routes in {REFERENCE_ROUTES}: T4/T5 will not be compared with the two safe routes.")
        if ask("Continue anyway? (y/N) ").lower() != "y":
            return 1
    session.log["reference_routes"] = load_references()

    if args.start_at == 1:
        ask("Press Enter to seed the scenario (this clears the server's features; a copy is saved first) ")
        session.baseline = setup(server, args.keep_existing, out_dir, not args.keep_ugv_motion)
        session.snapshot("setup", session.baseline)
        ask("Check that the safe zone, citizen, fire icon, fire and debris are visible in the headset, then press Enter ")
    else:
        # Resuming: Task 5 needs the route from Task 4.
        found = routes(server.features())
        session.route_id = fid_of(found[-1]) if found else None
        print(f"Resuming at Task {args.start_at}; route on the server: {session.route_id}")

    if ask(f"\nPress Enter to start Task {args.start_at}; each task's timer starts when it is shown (q to quit) ").lower() == "q":
        return 0
    for number, task in enumerate(TASKS, 1):
        if number < args.start_at:
            continue
        if not run_task(session, number, task):
            print("Session stopped.")
            break

    session.log["finished"] = now()
    session.save()
    append_summary(session, os.path.join(args.out, "study_summary.csv"))
    print(f"\nDone. Log: {os.path.join(out_dir, 'session.json')}")
    print("Now give the participant the end-of-study questionnaire.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
