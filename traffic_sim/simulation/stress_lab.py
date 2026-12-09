"""Step a microscopic SUMO run and publish bounded snapshots for the local UI."""

from __future__ import annotations

import argparse
import math
import shutil
import sys
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from traffic_sim.core.fingerprint import sha256_file
from traffic_sim.simulation.runtime import resolve_traci, sumo_home
from traffic_sim.simulation.stress_spec import (
    STYLES, RoadNetwork, admit_unique, check_background, demand_options, group_spec,
    incident_spec, normalize_rate, normalize_spec, parse_program, read_json,
    sumo_binary, vehicle_budget, write_json,
)

SCHEMA_VERSION = 1
SAMPLE_SIZE = 600
PENDING_PER_ORIGIN = 64
BACKGROUND = "Bakgrund"
CUSTOM_PREFIX = "stress"


@dataclass
class Group:
    spec: dict
    route: tuple
    offered: int = 0

    def due(self, now: int) -> int:
        elapsed = now - self.spec["start_s"]
        if elapsed < 0:
            return 0
        interval = self.spec["interval_s"]
        return min(self.spec["count"], 1 + elapsed // interval) if interval else self.spec["count"]


@dataclass
class Trip:
    group: str
    due: float
    route: tuple
    style: str = "normal"
    program: str | None = None
    depart_pos: str = "base"
    arrival_pos: str = "max"
    entered: int = 0
    blocked_since: int | None = None
    queued_since: int | None = None
    fired_queue: set = field(default_factory=set)
    last_reroute: int = -15
    blocked_reroute: bool = False


@dataclass
class Counts:
    scheduled: int = 0
    requested: int = 0
    entered: int = 0
    arrived: int = 0
    peak_queue: int = 0
    departure_delay: float = 0.0
    travel_time: int = 0

    def report(self) -> dict:
        return {"scheduled": self.scheduled, "requested": self.requested,
                "entered": self.entered, "arrived": self.arrived,
                "driving": self.entered - self.arrived,
                "waiting_to_enter": self.requested - self.entered,
                "future": self.scheduled - self.requested,
                "peak_queue": self.peak_queue,
                "mean_departure_delay_s": (
                    round(self.departure_delay / self.entered, 2) if self.entered else None),
                "mean_travel_time_s": (
                    round(self.travel_time / self.arrived, 2) if self.arrived else None)}


def background_trips(path: Path, offset: int, duration: int,
                     network: RoadNetwork) -> list:
    """Keep the saved departure, route and endpoint positions of q50 cars."""
    trips = []
    root = None
    for event, element in ET.iterparse(path, events=("start", "end")):
        if root is None:
            root = element
        if event != "end" or element.tag != "vehicle":
            continue
        depart = float(element.attrib["depart"]) - offset
        if 0 <= depart < duration:
            route_element = element.find("route")
            route = tuple(route_element.get("edges", "").split()) if route_element is not None else ()
            if not route or not network.usable(route, set()):
                raise ValueError(f"ogiltig bakgrundsrutt för {element.get('id')}")
            trips.append(Trip(BACKGROUND, depart, route,
                              depart_pos=element.get("departPos", "base"),
                              arrival_pos=element.get("arrivalPos", "max")))
        root.remove(element)
    return sorted(trips, key=lambda trip: trip.due)


def prepare_inputs(workspace: Path, sumo_dir: Path, replay: Path | None) -> tuple:
    config = read_json(workspace / "request.json")
    net = workspace / "network.net.xml"
    expected_engine = None
    recorded = []
    net_source = replay / "network.net.xml" if replay else sumo_dir / "net.net.xml"
    source_digest = sha256_file(net_source)
    shutil.copyfile(net_source, net)
    net_hash = sha256_file(net)
    if net_hash != source_digest:
        raise ValueError("SUMO-nätet ändrades vid kopiering")
    network = RoadNetwork(net)
    budget = vehicle_budget()
    demand = None
    route_path = workspace / "background.rou.xml"
    if replay:
        result = read_json(replay / "result.json")
        previous = result["inputs"]
        if previous["schema_version"] != SCHEMA_VERSION or previous["network_sha256"] != net_hash:
            raise ValueError("den sparade nätfilen eller körversionen matchar inte")
        demand = previous["background"]
        budget = previous["vehicle_budget"]
        expected_engine = previous["sumo_version"]
        recorded = result["live_changes"]
        if demand:
            shutil.copyfile(replay / "background.rou.xml", route_path)
    spec = normalize_spec(config, network, budget)
    if replay and spec != result["spec"]:
        raise ValueError("de sparade inställningarna matchar inte resultatet")
    trips = []
    choice = spec["background"]
    if choice:
        if replay is None:
            demand = demand_options(sumo_dir, net_hash)
            shutil.copyfile(sumo_dir / "calibrated.rou.xml", route_path)
        check_background(spec, demand)
        if sha256_file(route_path) != demand["route_sha256"]:
            raise ValueError("den sparade ruttdatan matchar inte byggfingeravtrycket")
        trips = background_trips(route_path, choice["offset_s"], spec["duration_s"], network)
    elif demand is not None:
        raise ValueError("den sparade körningen saknar val av bakgrundstrafik")
    inputs = {"schema_version": SCHEMA_VERSION, "network_sha256": net_hash,
              "background": demand, "vehicle_budget": budget}
    return spec, network, trips, inputs, expected_engine, recorded


class StressRun:
    def __init__(self, spec: dict, network: RoadNetwork, traci, background: list, budget: int):
        self.traci = traci
        self.network = network
        self.spec = spec
        self.budget = budget
        self.groups = {}
        self.stats = defaultdict(Counts)
        self.total_peak_queue = 0
        self.style_peaks = Counter()
        self.incidents = {item["id"]: item.copy() for item in spec["incidents"]}
        self.closed = set()
        self.original_permissions = {}
        self.programs = {name: parse_program(source) for name, source in spec["programs"].items()}
        self.routes = {}
        self.pending = {}
        self.pending_by_origin = Counter()
        self.active = {}
        self.background = iter(enumerate(background))
        self.next_background = next(self.background, None)
        self.background_queues = defaultdict(deque)
        self.stats[BACKGROUND].scheduled = len(background)
        self.now = 0
        self.active_incidents = []
        self.results = {}
        self.applied = []
        self.receipts = deque(maxlen=20)
        self.rate = spec["rate"]
        self.paused = spec["paused"]
        self.steps_pending = 0
        self.detours = {}
        for group in spec["groups"]:
            self.add_group(group)

    def add_group(self, spec: dict) -> None:
        route = self.find_route(spec["origin"], spec["destination"], set(), spec["style"])
        if not route:
            raise ValueError(f"ingen körbar rutt för grupp {spec['id']}")
        self.groups[spec["id"]] = Group(spec, route)
        self.stats[spec["id"]].scheduled = spec["count"]

    def find_route(self, start: str, goal: str, closed: set[str], style: str,
                   *, traffic: bool = False) -> tuple:
        if not self.network.open(start, closed) or not self.network.open(goal, closed):
            return ()
        traci = self.traci
        try:
            stage = traci.simulation.findRoute(
                start, goal, f"{CUSTOM_PREFIX}_{style}",
                routingMode=traci.constants.ROUTING_MODE_AGGREGATED if traffic else 0)
            edges = tuple(stage.edges)
            if edges and edges[0] == start and edges[-1] == goal and self.network.usable(edges, closed):
                return edges
        except traci.TraCIException:
            pass
        return self.network.route(start, goal, closed)

    def change_permissions(self) -> None:
        self.active_incidents = [
            item for item in self.incidents.values() if item["start_s"] <= self.now < item["end_s"]]
        closed = {lane for item in self.active_incidents for lane in item["lanes"]}
        lanes = self.traci.lane
        for lane in sorted(self.closed - closed):
            lanes.setAllowed(lane, self.original_permissions.pop(lane))
        for lane in sorted(closed - self.closed):
            self.original_permissions[lane] = lanes.getAllowed(lane)
            lanes.setDisallowed(lane, ["all"])
        if self.closed != closed:
            self.detours.clear()
        self.closed = closed

    def offer(self, vehicle_id: str, trip: Trip) -> None:
        route = trip.route
        rules = self.programs.get(trip.program, ())
        decisions = [rule[2] for rule in rules
                     if rule[0] == "blocked" and rule[2] in {"wait", "reroute"}]
        waits = decisions[-1] == "wait" if decisions else (
            trip.style == "slow" or any(rule[0] == "blocked" for rule in rules))
        if self.closed and not waits and not self.network.usable(route, self.closed):
            route = self.detour(route[0], route[-1], trip.style) or route
            trip.route = route
        if route not in self.routes:
            route_id = f"{CUSTOM_PREFIX}_route_{len(self.routes)}"
            self.traci.route.add(route_id, route)
            self.routes[route] = route_id
        self.traci.vehicle.add(vehicle_id, self.routes[route], f"{CUSTOM_PREFIX}_{trip.style}",
                               depart="now", departLane="best", departPos=trip.depart_pos,
                               arrivalPos=trip.arrival_pos)
        self.pending[vehicle_id] = trip
        self.pending_by_origin[route[0]] += 1

    def fill_departures(self) -> None:
        # A burst can be much larger than an entry road can admit. Leave most
        # of that queue compact in its group instead of loading it into SUMO.
        while self.next_background is not None and self.next_background[1].due <= self.now:
            serial, trip = self.next_background
            self.background_queues[trip.route[0]].append((serial, trip))
            self.stats[BACKGROUND].requested += 1
            self.next_background = next(self.background, None)
        # One pass per group gives mixed styles on shared entry roads space
        # to enter even while another group has a large backlog.
        contenders = []
        for name, group in self.groups.items():
            due = group.due(self.now)
            self.stats[name].requested = due
            if group.offered < due:
                contenders.append((name, group, due))
        background = [(start, queue) for start, queue in self.background_queues.items() if queue]
        while contenders or background:
            remaining_background = []
            for start, queue in background:
                if self.open_for_departure(start):
                    serial, trip = queue.popleft()
                    self.offer(f"bg:{serial}", trip)
                    if queue:
                        remaining_background.append((start, queue))
            background = remaining_background
            remaining = []
            for name, group, due in contenders:
                start = group.route[0]
                if not self.open_for_departure(start):
                    continue
                index = group.offered
                settings = group.spec
                requested = settings["start_s"] + index * settings["interval_s"]
                trip = Trip(name, requested, group.route, settings["style"], settings["program"])
                self.offer(f"car:{name}:{index}", trip)
                group.offered += 1
                if group.offered < due:
                    remaining.append((name, group, due))
            contenders = remaining

    def open_for_departure(self, edge: str) -> bool:
        return (self.pending_by_origin[edge] < PENDING_PER_ORIGIN
                and self.network.open(edge, self.closed))

    def detour(self, start: str, goal: str, style: str) -> tuple:
        key = (start, goal, style)
        if key not in self.detours:
            self.detours[key] = self.find_route(start, goal, self.closed, style)
        return self.detours[key]

    def action(self, vehicle_id: str, trip: Trip, event: str,
               action: str, factor: float) -> None:
        if action in {"speed", "reset_speed"}:
            speed = factor if action == "speed" else float(STYLES[trip.style]["speedFactor"])
            self.traci.vehicle.setSpeedFactor(vehicle_id, speed)
        elif action == "wait":
            trip.blocked_reroute = False
        elif event == "blocked":
            trip.blocked_reroute = True
        else:
            self.reroute(vehicle_id, trip, traffic=True)

    def emit(self, vehicle_id: str, trip: Trip, event: str) -> None:
        for when, _, action, argument in self.programs.get(trip.program, ()):
            if when == event:
                self.action(vehicle_id, trip, event, action, argument)

    def reroute(self, vehicle_id: str, trip: Trip, *, traffic: bool = False) -> None:
        fields = self.results.get(vehicle_id, {})
        current = fields.get(self.traci.constants.VAR_ROAD_ID)
        if current is None:
            current = self.traci.vehicle.getRoadID(vehicle_id)
        if current not in self.network.edges:
            return
        trip.last_reroute = self.now
        goal = trip.route[-1]
        route = (self.find_route(current, goal, self.closed, trip.style, traffic=True)
                 if traffic else self.detour(current, goal, trip.style))
        if route:
            try:
                self.traci.vehicle.setRoute(vehicle_id, route)
            except self.traci.TraCIException:
                # SUMO can reject a reroute once a vehicle commits to a turn.
                # Keep the original route and retry after the next road change.
                return
            trip.route = tuple(self.traci.vehicle.getRoute(vehicle_id))
            if fields:
                fields[self.traci.constants.VAR_ROUTE_INDEX] = self.traci.vehicle.getRouteIndex(vehicle_id)

    def evaluate_drivers(self) -> None:
        tc = self.traci.constants
        for vehicle_id, fields in self.results.items():
            trip = self.active.get(vehicle_id)
            if trip is None:
                continue
            index = fields.get(tc.VAR_ROUTE_INDEX, -1)
            blocked = index >= 0 and bool(self.closed) and not self.network.usable(
                trip.route[index:], self.closed)
            was_blocked = trip.blocked_since is not None
            was_queued = trip.queued_since is not None
            if blocked and not was_blocked:
                trip.blocked_since = self.now
                custom = any(rule[0] == "blocked" for rule in self.programs.get(trip.program, ()))
                trip.blocked_reroute = not custom and trip.style != "slow"
                self.emit(vehicle_id, trip, "blocked")
            elif not blocked:
                trip.blocked_since = None
                trip.blocked_reroute = False
            delay = 2 if trip.style == "normal" and not trip.program else 0
            if blocked and trip.blocked_reroute and self.now >= trip.blocked_since + delay:
                if self.now - trip.last_reroute >= 15:
                    self.reroute(vehicle_id, trip)
            if fields.get(tc.VAR_SPEED, 1) < 0.1:
                if not was_queued:
                    trip.queued_since = self.now
                self.queue_rules(vehicle_id, trip)
            else:
                trip.queued_since = None
                trip.fired_queue.clear()
            if (was_blocked or was_queued) and not blocked and trip.queued_since is None:
                self.emit(vehicle_id, trip, "clear")

    def queue_rules(self, vehicle_id: str, trip: Trip) -> None:
        seconds = self.now - trip.queued_since
        for index, (event, threshold, action, argument) in enumerate(
                self.programs.get(trip.program, ())):
            if event == "queued" and index not in trip.fired_queue and seconds >= threshold:
                self.action(vehicle_id, trip, event, action, argument)
                trip.fired_queue.add(index)

    def advance(self) -> None:
        tc = self.traci.constants
        self.change_permissions()
        self.fill_departures()
        self.evaluate_drivers()
        self.traci.simulationStep()
        arrivals = self.traci.simulation.getArrivedIDList()
        arrived = set(arrivals)
        for vehicle in self.traci.simulation.getDepartedIDList():
            trip = self.pending.pop(vehicle)
            self.pending_by_origin[trip.route[0]] -= 1
            trip.entered = self.now
            self.active[vehicle] = trip
            self.stats[trip.group].entered += 1
            self.stats[trip.group].departure_delay += max(0, self.now - trip.due)
            if vehicle not in arrived:
                self.traci.vehicle.subscribe(vehicle, (
                    tc.VAR_ROAD_ID, tc.VAR_LANE_ID, tc.VAR_LANEPOSITION,
                    tc.VAR_ROUTE_INDEX, tc.VAR_SPEED))
                self.emit(vehicle, trip, "start")
        for vehicle in arrivals:
            trip = self.active.pop(vehicle)
            self.stats[trip.group].arrived += 1
            self.stats[trip.group].travel_time += self.now - trip.entered
        self.results = self.traci.vehicle.getAllSubscriptionResults()
        self.now += 1
        self.record_queues()

    def record_queues(self) -> None:
        speed = self.traci.constants.VAR_SPEED
        queued = Counter(self.active[car].group for car, fields in self.results.items()
                         if car in self.active and fields.get(speed, 1) < 0.1)
        by_style = Counter()
        for group, count in queued.items():
            stats = self.stats[group]
            stats.peak_queue = max(stats.peak_queue, count)
            by_style[self.style_for(group)] += count
        for style, count in by_style.items():
            self.style_peaks[style] = max(self.style_peaks[style], count)
        self.total_peak_queue = max(self.total_peak_queue, queued.total())

    def style_for(self, group: str) -> str:
        return self.groups[group].spec["style"] if group in self.groups else "normal"

    def vehicle_frame(self) -> list:
        tc = self.traci.constants
        locations = []
        stride = max(1, math.ceil(len(self.results) / SAMPLE_SIZE))
        for index, (car, fields) in enumerate(self.results.items()):
            if index % stride or car not in self.active:
                continue
            lane = fields.get(tc.VAR_LANE_ID)
            length = self.network.lengths.get(lane)
            if length:
                fraction = max(0, min(1, fields[tc.VAR_LANEPOSITION] / length))
                locations.append([fields[tc.VAR_ROAD_ID], round(fraction, 4),
                                  self.active[car].style])
        return locations

    def metrics(self) -> dict:
        by_style = defaultdict(Counts)
        groups = {}
        total = Counts()
        for key, counts in self.stats.items():
            if key == BACKGROUND and not self.spec["background"]:
                continue
            style = self.style_for(key)
            for name in ("scheduled", "requested", "entered", "arrived",
                         "departure_delay", "travel_time"):
                setattr(total, name, getattr(total, name) + getattr(counts, name))
                setattr(by_style[style], name, getattr(by_style[style], name) + getattr(counts, name))
            groups[key] = {**counts.report(), "style": style,
                           "program": self.groups[key].spec["program"] if key in self.groups else None}
        total.peak_queue = self.total_peak_queue
        for style, counts in by_style.items():
            counts.peak_queue = self.style_peaks[style]
        return {"total": total.report(), "groups": groups,
                "styles": {key: counts.report() for key, counts in by_style.items()}}

    def snapshot(self) -> dict:
        return {"time_s": self.now, "duration_s": self.spec["duration_s"], "paused": self.paused,
                "rate": self.rate, "receipts": list(self.receipts), "metrics": self.metrics(),
                "vehicles": self.vehicle_frame(), "active_incidents": self.active_incidents,
                "incidents": list(self.incidents.values()), "programs": list(self.programs)}

    def apply_command(self, command: dict) -> None:
        action = command["action"]
        payload = command.get("value")
        if action == "speed":
            self.rate = normalize_rate(payload)
        elif action in {"pause", "resume"}:
            self.paused = action == "pause"
            self.steps_pending = 0
        elif action == "step":
            if not self.paused:
                raise ValueError("pausa körningen före steget")
            self.steps_pending += 1
        elif action == "add_group":
            change = dict(payload)
            change["start_s"] = self.now + change.pop("delay_s", 0)
            group = group_spec(change, self.network, self.programs, self.spec["duration_s"],
                               self.budget, self.now)
            admit_unique((g.spec for g in self.groups.values()), group, "fordonsgrupp")
            if sum(g.spec["count"] for g in self.groups.values()) + group["count"] > self.budget:
                raise ValueError(f"körningen får innehålla högst {self.budget} egna fordon")
            self.add_group(group)
        elif action == "add_incident":
            change = dict(payload)
            change["start_s"] = self.now + change.pop("delay_s", 0)
            change["end_s"] = change["start_s"] + change.pop("duration_s")
            incident = incident_spec(change, self.network, self.spec["duration_s"], self.now)
            admit_unique(self.incidents.values(), incident, "händelse")
            self.incidents[incident["id"]] = incident
        elif action == "clear_incident":
            incident = self.incidents.get(payload)
            if incident is None or incident["end_s"] <= self.now:
                raise ValueError("händelsen saknas eller har redan upphört")
            incident["end_s"] = self.now
        else:
            raise ValueError("okänt kommando")
        if action in {"add_group", "add_incident", "clear_incident"}:
            self.applied.append({"time_s": self.now, "command": command})

    def receive(self, command: dict) -> None:
        receipt = {"id": command["id"], "time_s": self.now, "action": command["action"]}
        try:
            self.apply_command(command)
        except ValueError as exc:
            receipt["error"] = str(exc)
        self.receipts.append(receipt)


def types_file(path: Path) -> None:
    root = ET.Element("additional")
    for style, attributes in STYLES.items():
        ET.SubElement(root, "vType", id=f"{CUSTOM_PREFIX}_{style}", vClass="passenger",
                      sigma="0", speedDev="0", **attributes)
    ET.ElementTree(root).write(path, encoding="utf-8")


def loop(run: StressRun, workspace: Path, recorded: list, *, replay: bool, paced: bool) -> None:
    replay_events = deque(recorded)
    commands_path = workspace / "commands.json"
    commands_seen = 0
    command_version = None
    next_step = 0.0
    last_snapshot = 0.0
    dirty = True
    while run.now < run.spec["duration_s"]:
        while replay_events and replay_events[0]["time_s"] == run.now:
            run.apply_command(replay_events.popleft()["command"])
        if not replay and commands_path.is_file():
            modified = commands_path.stat().st_mtime_ns
            if modified != command_version:
                commands = read_json(commands_path)["commands"]
                for command in commands[commands_seen:]:
                    run.receive(command)
                    dirty = True
                commands_seen = len(commands)
                command_version = modified
        wall = time.monotonic()
        if dirty or wall - last_snapshot >= 0.30:
            run.change_permissions()
            write_json(workspace / "snapshot.json", run.snapshot())
            last_snapshot = wall
            dirty = False
        if not run.steps_pending and (run.paused or paced and wall < next_step):
            time.sleep(0.025)
            continue
        run.advance()
        dirty = bool(run.steps_pending)
        if run.steps_pending:
            run.steps_pending -= 1
        next_step = wall + 1 / run.rate
    if replay_events:
        raise ValueError("den sparade körningen innehåller ändringar efter sluttiden")
    # Fractional q50 departures in the last step are due by the end, even
    # when SUMO has had no next integer step at which to admit them.
    run.stats[BACKGROUND].requested = run.stats[BACKGROUND].scheduled
    run.change_permissions()
    write_json(workspace / "snapshot.json", run.snapshot())


def run_workspace(workspace: Path, sumo_dir: Path, replay: Path | None = None,
                  *, paced: bool = True) -> dict:
    spec, network, trips, inputs, version, recorded = prepare_inputs(workspace, sumo_dir, replay)
    traci = resolve_traci(sumo_home())
    types = workspace / "types.add.xml"
    types_file(types)
    command = [str(sumo_binary()), "-n", str(workspace / "network.net.xml"),
               "-a", str(types), "--seed", str(spec["seed"]), "--step-length", "1",
               "--time-to-teleport", "-1", "--no-step-log", "true",
               "--no-warnings", "true", "--duration-log.disable", "true",
               "--collision.action", "warn", "--ignore-route-errors", "true"]
    with (workspace / "sumo.log").open("w", encoding="utf-8") as log:
        traci.start(command, numRetries=5, stdout=log)
        try:
            inputs["sumo_version"] = traci.getVersion()[1]
            if version is not None and version != inputs["sumo_version"]:
                raise ValueError("replay kräver samma SUMO-version som den sparade körningen")
            write_json(workspace / "inputs.json", inputs)
            run = StressRun(spec, network, traci, trips, inputs["vehicle_budget"])
            if replay:
                run.paused = False
                run.rate = 20
            loop(run, workspace, recorded, replay=replay is not None, paced=paced)
            result = {"inputs": inputs, "spec": spec, "live_changes": run.applied,
                      "metrics": run.metrics(), "time_s": run.now}
        finally:
            traci.close()
    write_json(workspace / "result.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--sumo-dir", type=Path, default=Path("sumo"))
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    try:
        run_workspace(args.workspace, args.sumo_dir, args.replay)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
