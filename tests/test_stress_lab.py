"""Exercise stress-test contracts and physical closures on an isolated network."""

import shutil
import subprocess
from pathlib import Path

import pytest

from traffic_sim.core.fingerprint import sha256_file
from traffic_sim.simulation import stress_lab, stress_spec
from traffic_sim.simulation.runtime import SumoRuntimeError

FIXTURE = Path("tools/c1_temporary_closure_probe")


def group(name="cars", count=1, **overrides):
    return {"id": name, "origin": "direct_in", "destination": "direct_out",
            "count": count, **overrides}


def closure(edge="closed", **overrides):
    return {"id": "block", "kind": "roadblock", "edge": edge,
            "start_s": 0, "end_s": 35, **overrides}


def make_run(tmp_path, configs, name="run"):
    workspace = tmp_path / name
    workspace.mkdir()
    stress_spec.write_json(workspace / "request.json", configs)
    return workspace


def require_sumo():
    try:
        return stress_spec.sumo_binary()
    except (OSError, SumoRuntimeError) as exc:
        pytest.skip(str(exc))


@pytest.fixture
def sumo_dir(tmp_path):
    path = tmp_path / "sumo"
    path.mkdir()
    shutil.copyfile(FIXTURE / "net.net.xml", path / "net.net.xml")
    return path


def test_inputs_are_validated_and_schedule_is_compact(sumo_dir):
    network = stress_spec.RoadNetwork(sumo_dir / "net.net.xml")
    source = "on blocked -> reroute\non queued 3 -> speed 0.6 # queue\non clear -> reset_speed"
    spec = stress_spec.normalize_spec({
        "duration_s": 30, "programs": {"driver": source},
        "groups": [group(count=9, program="driver", start_s=2, interval_s=3)],
    }, network, 10)
    batch = stress_lab.Group(spec["groups"][0], network.route("direct_in", "direct_out"))
    assert [batch.due(t) for t in (0, 2, 4, 5, 29)] == [0, 1, 1, 2, 9]
    with pytest.raises(ValueError, match="rad 2"):
        stress_spec.parse_program("on start -> speed 1\non queued -> wait")
    with pytest.raises(ValueError, match="ingen körbar rutt"):
        stress_spec.normalize_spec({"groups": [group(destination="no_out")]}, network, 10)
    with pytest.raises(ValueError, match="högst 10"):
        stress_spec.normalize_spec({"groups": [group(count=6), group("other", count=6)]}, network, 10)


def test_fingerprinted_background_verifies_both_files(tmp_path, sumo_dir):
    routes = sumo_dir / "calibrated.rou.xml"
    routes.write_text(
        '<routes><vehicle id="bg" depart="20.5" departPos="7" arrivalPos="8">'
        '<route edges="direct_in closed direct_out"/></vehicle></routes>', encoding="utf-8")
    artifacts = {"network": {"sha256": sha256_file(sumo_dir / "net.net.xml")},
                 "calibrated_q50": {"sha256": sha256_file(routes)}}
    stress_spec.write_json(sumo_dir / "demand_meta.json", {
        "epoch_sim": "2025-01-01T08:00:00", "n_intervals": 1, "build_id": "test",
        "build_fingerprint": {"build_id": "test", "artifacts": artifacts}})
    options = stress_spec.demand_options(sumo_dir)
    assert options["duration_s"] == 900
    run = make_run(tmp_path, {"duration_s": 60, "background": {"build_id": "test", "offset_s": 20}})
    spec, _, trips, data, _, _ = stress_lab.prepare_inputs(run, sumo_dir, None)
    assert spec["background"]["offset_s"] == 20
    assert [(trip.due, trip.depart_pos, trip.arrival_pos) for trip in trips] == [(0.5, "7", "8")]
    assert data["background"] == options
    routes.write_text("<routes/>", encoding="utf-8")
    with pytest.raises(ValueError, match="matchar inte"):
        stress_spec.demand_options(sumo_dir)


def test_sumo_offsets_saved_demand_and_counts_last_fractional_departure(tmp_path, sumo_dir):
    require_sumo()
    routes = sumo_dir / "calibrated.rou.xml"
    routes.write_text('<routes>' + ''.join(
        f'<vehicle id="bg{index}" depart="{depart}"><route edges="direct_in closed direct_out"/></vehicle>'
        for index, depart in enumerate((19.5, 20.5, 79.5, 80))
    ) + '</routes>', encoding="utf-8")
    stress_spec.write_json(sumo_dir / "demand_meta.json", {
        "epoch_sim": "2025-01-01T08:00:00", "n_intervals": 1, "build_id": "test",
        "build_fingerprint": {"build_id": "test", "artifacts": {
            "network": {"sha256": sha256_file(sumo_dir / "net.net.xml")},
            "calibrated_q50": {"sha256": sha256_file(routes)}}}})
    workspace = make_run(tmp_path, {"duration_s": 60,
                                   "background": {"build_id": "test", "offset_s": 20}})
    metrics = stress_lab.run_workspace(workspace, sumo_dir, paced=False)["metrics"]["total"]
    assert metrics["scheduled"] == metrics["requested"] == 2
    assert metrics["arrived"] == metrics["waiting_to_enter"] == 1


def test_sumo_detours_waits_and_replays_live_commands(tmp_path, sumo_dir):
    require_sumo()
    workspace = make_run(tmp_path, {
        "duration_s": 180, "programs": {"waiter": "on blocked -> wait"},
        "groups": [group("detour", style="aggressive"),
                   group("script", style="aggressive", program="waiter"),
                   group("severed", origin="no_in", destination="no_out")],
        "incidents": [closure(), closure(edge="no_closed", id="no-detour")],
    })
    stress_spec.write_json(workspace / "commands.json", {"commands": [
        {"id": "live", "action": "add_group", "value": group("interval", 3, delay_s=40, interval_s=5)},
        {"id": "overlap", "action": "add_incident", "value": {
            "id": "overlap", "edge": "no_closed", "kind": "roadblock", "duration_s": 60}},
    ]})
    result = stress_lab.run_workspace(workspace, sumo_dir, paced=False)
    groups = result["metrics"]["groups"]
    assert groups["script"]["arrived"] == groups["detour"]["arrived"] == 1
    assert groups["script"]["mean_travel_time_s"] < groups["detour"]["mean_travel_time_s"]
    assert groups["severed"]["mean_travel_time_s"] >= 60
    assert groups["interval"]["arrived"] == 3
    assert [item["time_s"] for item in result["live_changes"]] == [0, 0]
    replay = make_run(tmp_path, stress_spec.read_json(workspace / "request.json"), "replay")
    again = stress_lab.run_workspace(replay, sumo_dir, workspace, paced=False)
    assert again["metrics"] == result["metrics"]
    assert again["live_changes"] == result["live_changes"]


def test_sumo_lane_accident_and_large_burst(tmp_path, sumo_dir):
    binary = require_sumo()
    network = sumo_dir / "net.net.xml"
    edges = tmp_path / "parallel.edg.xml"
    edges.write_text(FIXTURE.joinpath("net.edg.xml").read_text(encoding="utf-8").replace(
        'numLanes="1"', 'numLanes="2"'), encoding="utf-8")
    subprocess.run([str(binary.with_name("netconvert" + binary.suffix)),
                    "-n", str(FIXTURE / "net.nod.xml"), "-e", str(edges), "-o", str(network)],
                   capture_output=True, check=True, timeout=30)
    workspace = make_run(tmp_path, {
        "duration_s": 90, "groups": [group(count=10_000)],
        "incidents": [closure(kind="accident", lanes=["closed_0"], end_s=90)],
    })
    result = stress_lab.run_workspace(workspace, sumo_dir, paced=False)
    totals = result["metrics"]["total"]
    assert totals["scheduled"] == totals["requested"] == 10000
    assert totals["arrived"] > 0
    assert totals["waiting_to_enter"] > 9000
    assert totals["entered"] == totals["arrived"] + totals["driving"]
    status = stress_spec.read_json(workspace / "snapshot.json")
    assert len(status["vehicles"]) <= stress_lab.SAMPLE_SIZE
