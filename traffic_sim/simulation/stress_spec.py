"""Inputs and durable files for local microscopic stress tests."""

from __future__ import annotations

import heapq
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree as ET

from traffic_sim.core.fingerprint import sha256_file
from traffic_sim.simulation.runtime import sumo_home

STYLES = {
    "normal": {"speedFactor": "1.0", "tau": "1.2", "lcSpeedGain": "1.0"},
    "aggressive": {"speedFactor": "1.15", "tau": "1.0", "lcSpeedGain": "3.0"},
    "slow": {"speedFactor": "0.65", "tau": "2.0", "lcSpeedGain": "0.1"},
}
RATES = (1, 5, 20)
STARTER = "on blocked -> reroute\non queued 15 -> speed 0.8\non clear -> reset_speed"
NAME = re.compile(r"[A-Za-z0-9_-]{1,48}")
RUN_ID = re.compile(r"[a-f0-9]{32}")
MAX_DURATION = 86400


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict | list) -> None:
    """Replace a complete file so the worker and readers see whole messages."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, allow_nan=False)
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows briefly locks an open snapshot against replacement.
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.015)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sumo_binary() -> Path:
    name = "sumo.exe" if os.name == "nt" else "sumo"
    binary = sumo_home() / "bin" / name
    if not binary.is_file():
        raise FileNotFoundError(f"SUMO saknas: {binary}")
    return binary


def vehicle_budget() -> int:
    return max(1, int(os.environ.get("TRAFFIC_SIM_STRESS_VEHICLE_BUDGET", "100000")))


def identifier(value, field: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"{field}: använd 1–48 tecken (A–Z, 0–9, _ eller -)")
    return value


def integer(value, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field}: ange ett heltal mellan {low} och {high}")
    return value


def object_value(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field}: JSON-objekt krävs")
    return value


def array(value, field: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{field}: JSON-lista krävs")
    return value


def parse_program(source: str) -> tuple:
    """Compile a small event/action grammar to data, with no executable input."""
    if not isinstance(source, str) or len(source) > 4000:
        raise ValueError("programmet måste vara text med högst 4000 tecken")
    rules = []
    for line_no, line in enumerate(source.splitlines(), 1):
        line = line.partition("#")[0].strip()
        if not line:
            continue
        match = re.fullmatch(
            r"on\s+(start|blocked|queued|clear)(?:\s+(\d+))?\s*->\s*"
            r"(reroute|wait|reset_speed|speed)(?:\s+(\d+(?:\.\d+)?))?", line)
        if not match:
            raise ValueError(f"rad {line_no}: skriv exempelvis on blocked -> reroute")
        event, delay, action, argument = match.groups()
        if (event == "queued") != (delay is not None) or (
                delay is not None and not 1 <= int(delay) <= MAX_DURATION):
            raise ValueError(f"rad {line_no}: queued kräver antal sekunder (1–{MAX_DURATION})")
        if (action == "speed") != (argument is not None) or (
                argument is not None and not 0.25 <= float(argument) <= 1.30):
            raise ValueError(f"rad {line_no}: speed kräver en faktor mellan 0.25 och 1.30")
        if action == "wait" and event != "blocked":
            raise ValueError(f"rad {line_no}: wait används med on blocked")
        rules.append((event, int(delay or 0), action, float(argument or 0)))
    if not rules:
        raise ValueError("programmet behöver minst en regel")
    return tuple(rules)


class RoadNetwork:
    """Directed external edges with passenger lanes and SUMO turn connections."""

    def __init__(self, path: Path):
        net = ET.parse(path).getroot()
        if net.tag != "net":
            raise ValueError("ogiltigt SUMO-nät")
        self.edges = {}
        self.lengths = {}
        self.lanes = {}
        self.turns = {}
        for edge in net.findall("edge"):
            if edge.get("function") in {"internal", "crossing", "walkingarea"}:
                continue
            edge_id = edge.attrib["id"]
            lanes = {}
            for lane in edge.findall("lane"):
                allowed = lane.get("allow", "all").split()
                denied = lane.get("disallow", "").split()
                if ("all" in allowed or "passenger" in allowed) and not (
                        "all" in denied or "passenger" in denied):
                    lane_id = lane.attrib["id"]
                    lanes[lane.attrib["index"]] = lane_id
                    self.lengths[lane_id] = float(lane.attrib["length"])
            if lanes:
                self.edges[edge_id] = {"id": edge_id, "name": edge.get("name", ""),
                                       "from": edge.attrib["from"], "to": edge.attrib["to"],
                                       "lanes": list(lanes.values()),
                                       "all_lanes": [lane.attrib["id"] for lane in edge.findall("lane")]}
                self.lanes[edge_id] = lanes
        for link in net.findall("connection"):
            start, end = link.get("from"), link.get("to")
            source = self.lanes.get(start, {}).get(link.get("fromLane"))
            target = self.lanes.get(end, {}).get(link.get("toLane"))
            if source and target:
                self.turns.setdefault(start, {}).setdefault(end, []).append((source, target))
        if not self.edges:
            raise ValueError("SUMO-nätet saknar vägar för personbilar")

    def pick(self, value, field: str) -> str:
        if not isinstance(value, str) or value not in self.edges:
            raise ValueError(f"{field}: välj en riktad väg som finns i SUMO-nätet")
        return value

    def open(self, edge: str, closed: set[str]) -> bool:
        return any(lane not in closed for lane in self.edges.get(edge, {}).get("lanes", ()))

    def connects(self, start: str, end: str, closed: set[str]) -> bool:
        return any(source not in closed and target not in closed
                   for source, target in self.turns.get(start, {}).get(end, ()))

    def usable(self, route: tuple, closed: set[str]) -> bool:
        return bool(route) and self.open(route[0], closed) and all(
            self.connects(start, end, closed) for start, end in zip(route, route[1:]))

    def route(self, start: str, end: str, closed: set[str] = frozenset()) -> tuple:
        """Permission-aware fallback when SUMO cannot supply a valid route."""
        queue = [(0.0, start)]
        distance = {start: 0.0}
        previous = {}
        while queue:
            cost, current = heapq.heappop(queue)
            if cost != distance[current]:
                continue
            if current == end:
                path = [end]
                while path[-1] != start:
                    path.append(previous[path[-1]])
                return tuple(reversed(path))
            for target in self.turns.get(current, {}):
                if not self.connects(current, target, closed):
                    continue
                weight = self.lengths[self.edges[target]["lanes"][0]]
                if cost + weight < distance.get(target, float("inf")):
                    distance[target] = cost + weight
                    previous[target] = current
                    heapq.heappush(queue, (cost + weight, target))
        return ()


@lru_cache(maxsize=3)
def _read_network(path: Path, modified: int, size: int) -> RoadNetwork:
    return RoadNetwork(path)


def network_for(path: Path) -> RoadNetwork:
    stat = path.stat()
    return _read_network(path, stat.st_mtime_ns, stat.st_size)


def demand_options(sumo_dir: Path, network_hash: str | None = None) -> dict:
    """Verify the active q50 artifacts against the demand build fingerprint."""
    meta = read_json(sumo_dir / "demand_meta.json")
    artifacts = meta["build_fingerprint"]["artifacts"]
    actual_network = network_hash or sha256_file(sumo_dir / "net.net.xml")
    actual_routes = sha256_file(sumo_dir / "calibrated.rou.xml")
    if (not actual_routes or not actual_network or
            actual_network != artifacts["network"]["sha256"] or
            actual_routes != artifacts["calibrated_q50"]["sha256"] or
            meta["build_id"] != meta["build_fingerprint"]["build_id"]):
        raise ValueError("trafikunderlaget matchar inte det sparade nätet och q50-byggningen")
    epoch = datetime.fromisoformat(meta["epoch_sim"])
    duration = integer(meta["n_intervals"], "n_intervals", 1, 100000) * 900
    return {"build_id": meta["build_id"], "epoch": epoch.isoformat(),
            "end": (epoch + timedelta(seconds=duration)).isoformat(),
            "duration_s": duration, "route_sha256": actual_routes}


def group_spec(raw: dict, network: RoadNetwork, programs: dict, duration: int,
               budget: int, now: int = 0) -> dict:
    group = object_value(raw, "fordonsgrupp")
    start = network.pick(group.get("origin"), "startväg")
    end = network.pick(group.get("destination"), "målväg")
    if not network.route(start, end):
        raise ValueError(f"ingen körbar rutt från {start} till {end}")
    style = group.get("style", "normal")
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError("välj normal, aggressive eller slow")
    program = group.get("program")
    if program is not None and (not isinstance(program, str) or program not in programs):
        raise ValueError("fordonsgruppen hänvisar till ett okänt program")
    count = integer(group.get("count"), "antal", 1, budget)
    interval = integer(group.get("interval_s", 0), "avgångsintervall", 0, duration)
    first = integer(group.get("start_s", now), "första avgång", now, duration - 1)
    if first + (count - 1) * interval >= duration:
        raise ValueError("gruppens sista avgång måste ligga före körningens slut")
    return {"id": identifier(group.get("id"), "grupp-id"), "origin": start,
            "destination": end, "style": style, "program": program,
            "count": count, "interval_s": interval, "start_s": first}


def incident_spec(raw: dict, network: RoadNetwork, duration: int, now: int = 0) -> dict:
    incident = object_value(raw, "händelse")
    edge = network.pick(incident.get("edge"), "händelsens väg")
    lanes = network.edges[edge]["lanes"]
    kind = incident.get("kind")
    if kind == "accident":
        chosen = array(incident.get("lanes"), "körfält")
        if not chosen or any(lane not in lanes for lane in chosen):
            raise ValueError("välj minst ett körfält på den valda vägen")
        lanes = [lane for lane in lanes if lane in chosen]
    elif kind != "roadblock":
        raise ValueError("välj vägspärr eller olycka")
    else:
        lanes = network.edges[edge]["all_lanes"]
    start = integer(incident.get("start_s", now), "händelsens start", now, duration - 1)
    end = integer(incident.get("end_s"), "händelsens slut", start + 1, duration)
    return {"id": identifier(incident.get("id"), "händelse-id"), "edge": edge,
            "kind": kind, "lanes": lanes, "start_s": start, "end_s": end}


def admit_unique(existing, item: dict, noun: str) -> None:
    if any(entry["id"] == item["id"] for entry in existing):
        raise ValueError(f"{noun}: id {item['id']} används redan")


def normalize_spec(raw: dict, network: RoadNetwork, budget: int) -> dict:
    duration = integer(raw.get("duration_s", 1800), "körtid", 1, MAX_DURATION)
    seed = integer(raw.get("seed", 42), "frö", 0, 2147483647)
    rate = normalize_rate(raw.get("rate", 5))
    paused = raw.get("paused", False)
    if not isinstance(paused, bool):
        raise ValueError("paused måste vara sant eller falskt")
    programs = object_value(raw.get("programs", {}), "program")
    for key, source in programs.items():
        identifier(key, "programnamn")
        try:
            parse_program(source)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
    groups = []
    total = 0
    for entry in array(raw.get("groups", []), "fordonsgrupper"):
        group = group_spec(entry, network, programs, duration, budget)
        admit_unique(groups, group, "fordonsgrupp")
        total += group["count"]
        if total > budget:
            raise ValueError(f"körningen får innehålla högst {budget} egna fordon")
        groups.append(group)
    incidents = []
    for entry in array(raw.get("incidents", []), "händelser"):
        incident = incident_spec(entry, network, duration)
        admit_unique(incidents, incident, "händelse")
        incidents.append(incident)
    background = raw.get("background")
    if background is not None:
        background = object_value(background, "bakgrundstrafik")
        background = {"build_id": identifier(background.get("build_id"), "bygg-id"),
                      "offset_s": integer(background.get("offset_s", 0),
                                          "bakgrundens startförskjutning", 0, 100000000)}
    return {"duration_s": duration, "seed": seed, "rate": rate, "paused": paused,
            "groups": groups, "incidents": incidents, "programs": dict(programs),
            "background": background}


def normalize_rate(value) -> int:
    if type(value) is not int or value not in RATES:
        raise ValueError("välj 1×, 5× eller 20×")
    return value


def check_background(spec: dict, options: dict) -> None:
    background = spec["background"]
    if background is None:
        return
    if options["build_id"] != background["build_id"]:
        raise ValueError("bakgrundstrafikens bygg-id har ändrats")
    if background["offset_s"] + spec["duration_s"] > options["duration_s"]:
        raise ValueError("körningen ryms inte i bakgrundstrafikens tidsfönster")


def command_spec(body: dict) -> dict:
    command = {"id": identifier(body.get("id"), "kommando-id"),
               "action": body.get("action")}
    action = command["action"]
    value = body.get("value")
    if action in ("pause", "resume", "step", "cancel"):
        return command
    if action == "speed":
        value = normalize_rate(value)
    elif action == "clear_incident":
        value = identifier(value, "händelse-id")
    elif action in ("add_group", "add_incident"):
        data = object_value(value, "kommando")
        value = {key: data[key] for key in
                 ("id", "origin", "destination", "style", "program", "count", "interval_s",
                  "edge", "kind", "lanes") if key in data}
        value["delay_s"] = integer(data.get("delay_s", 0), "fördröjning", 0, MAX_DURATION)
        if action == "add_incident":
            value["duration_s"] = integer(data.get("duration_s"), "varaktighet", 1, MAX_DURATION)
    else:
        raise ValueError("okänt kommando")
    command["value"] = value
    return command
