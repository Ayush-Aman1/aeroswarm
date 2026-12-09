"""Inspector + pilot mode (service commands, race against naive / wind-aware ghosts, scorecard)."""
import dataclasses
import time
from pathlib import Path

import numpy as np
import pytest

from engine.backend import to_numpy, xp
from engine.scenario.race import Race, route_stats, wind_components
from engine.scenario.runner import OUTBOUND
from engine.scenario.schema import SimSettings, load_scenario
from engine.swarm.drones import Drones
from service.server import Service

ROOT = Path(__file__).resolve().parents[1]
BOUNDS = (400.0, 300.0, 120.0)


class Uniform:
    def __init__(self, u):
        self.u = np.asarray(u, np.float32)

    def sample(self, pos):
        return xp.asarray(np.tile(self.u, (len(pos), 1)))


def make_service():
    sc = load_scenario(ROOT / "scenarios/block_small.json")
    sc = dataclasses.replace(sc, sim=dataclasses.replace(sc.sim, start_window_s=3.0))
    return Service(sc, "synthetic", n_tracers=200, tick_hz=200.0)


def first_flying(svc, min_alt=10.0, max_steps=3000):
    sim = svc.sim
    for _ in range(max_steps):
        svc.tick()
        for i in range(sim.n):
            if sim.phase[i] == OUTBOUND and bool(sim.drones.active[i]) and float(to_numpy(sim.drones.pos[i, 2])) > min_alt:
                return i
    raise AssertionError("no drone took off")


def fly_bot(svc, max_steps=8000):
    """A scripted pilot: climb to 40 m, head for the goal, descend over it. Returns the race_result message."""
    for k in range(max_steps):
        race = svc.sim.race
        p, g = to_numpy(race.drones.pos[0]).astype(float), race.goal
        v = g - p
        want = np.array([v[0], v[1], (40 - p[2]) if np.linalg.norm(v[:2]) > 15 else v[2]])
        svc.handle({"cmd": "pilot_input", "stick": (want / max(np.linalg.norm(want), 1e-6)).tolist()})
        svc.tick()
        for m in svc.live_messages(time.perf_counter() + 10 * k):
            if m["type"] == "race_result":
                return m
    raise AssertionError("race did not end")


# ------------------------------------------------------------------ drones: manual steering
def test_manual_drone_follows_the_stick_and_feels_the_wind():
    d = Drones(2, BOUNDS, SimSettings(), separation=False)
    for i in range(2):
        d.place(i, [100, 100, 40]); d.set_path(i, [[300, 100, 40]])
    d.set_manual(0, True); d.steer(0, [0, 12, 0])                 # pilot: north; drone 1: autopilot east
    for _ in range(200):
        d.step(0.05, Uniform([0, 0, 0]))
    p = to_numpy(d.pos)
    # went north, not to its waypoint (10 s; drag holds 12 m/s commanded at ~9.6 m/s, as for the autopilots)
    assert p[0, 1] > 180 and abs(p[0, 0] - 100) < 1
    assert p[1, 0] > 180                                            # the autopilot still flies its path
    assert not bool(d.arrived[0])                                   # a piloted drone never 'arrives' by itself
    # no stick + crosswind: the pilot drifts with the wind (drag still applies)
    d.steer(0, [0, 0, 0]); x0 = float(p[0, 0])
    for _ in range(100):
        d.step(0.05, Uniform([6, 0, 0]))
    assert float(to_numpy(d.pos[0, 0])) - x0 > 2.0


def test_separation_off_ignores_neighbours():
    d = Drones(2, BOUNDS, SimSettings(), separation=False)
    for i in range(2):
        d.place(i, [100 + i, 100, 40]); d.set_path(i, [[100 + i, 100, 40]])
    d.step(0.05, Uniform([0, 0, 0]))
    assert int(d.near_events) == 0 and not bool(to_numpy(d.near_flag).any())


# ------------------------------------------------------------------ wind along a route
def test_route_stats_headwind_and_crosswind():
    pts = [[0, 0, 40], [100, 0, 40]]                                # flying east
    s = route_stats(Uniform([-5, 3, 0]), pts)                       # wind toward the west and north
    assert s["length_m"] == pytest.approx(100)
    assert s["headwind_ms"] == pytest.approx(5, abs=1e-5) and s["crosswind_ms"] == pytest.approx(3, abs=1e-5)
    h, c, ok = wind_components(np.array([[5.0, 0, 0]]), np.array([[10.0, 0, 0]]))   # tailwind: no headwind
    assert h[0] == 0 and c[0] == 0 and ok[0]


# ------------------------------------------------------------------ service: inspector
def test_inspect_message_for_a_flying_drone():
    svc = make_service()
    i = first_flying(svc)
    assert svc.handle({"cmd": "select_drone", "drone": i})["ok"]
    m = svc.inspect_message()
    assert m["routes"] == {}                       # planned on the worker thread: not blocking the tick
    svc._routes_future.result(timeout=30)
    m = svc.inspect_message()
    assert m["drone"] == i and m["flying"] and m["phase"] == "flying to target"
    assert set(m["wind"]) >= {"speed_ms", "headwind_ms", "crosswind_ms"}
    assert set(m["routes"]) == {"naive", "aware"}
    for r in m["routes"].values():
        assert r["length_m"] > 0 and len(r["points"]) >= 2
    assert not svc.handle({"cmd": "select_drone", "drone": 10_000})["ok"]
    assert svc.handle({"cmd": "select_drone", "drone": None})["ok"] and svc.inspect_message() is None
    svc.sim.close()


# ------------------------------------------------------------------ service: pilot mode
def test_pilot_race_end_to_end():
    svc = make_service()
    sim = svc.sim
    i = first_flying(svc)
    frozen_pos = to_numpy(sim.drones.pos[i]).copy()
    start_t = float(sim.start_t[i])
    assert not svc.handle({"cmd": "pilot_input", "stick": [1, 0, 0]})["ok"]          # no race yet
    assert svc.handle({"cmd": "take_control", "drone": i})["ok"]
    assert sim.frozen == i and not bool(sim.drones.active[i])
    assert not svc.handle({"cmd": "take_control", "drone": i})["ok"]                 # one race at a time
    res = fly_bot(svc)
    assert res["reason"] == "all finished"
    rows = {r["who"]: r for r in res["rows"]}
    assert set(rows) == {"pilot", "naive", "aware"}
    for r in rows.values():
        assert r["finished"] and r["time_s"] > 0 and r["energy"] > 0 and r["distance_m"] >= res["straight_m"] * 0.9
    assert len(res["trails"]) == 3 and all(len(t) > 5 for t in res["trails"])
    # the taken-over swarm drone did not move during the race, then resumed with its mission clock shifted
    assert sim.race is None and sim.frozen is None and bool(sim.drones.active[i])
    assert np.allclose(to_numpy(sim.drones.pos[i]), frozen_pos, atol=0.5)
    assert float(sim.start_t[i]) > start_t
    sim.close()


def test_take_control_refuses_a_grounded_drone_and_end_race_quits():
    svc = make_service()
    sim = svc.sim
    idle = [k for k in range(sim.n) if sim.phase[k] == 0][0]
    assert "flying" in svc.handle({"cmd": "take_control", "drone": idle})["reason"]
    i = first_flying(svc)
    assert svc.handle({"cmd": "take_control", "drone": i})["ok"]
    for _ in range(10):
        svc.tick()
    assert svc.handle({"cmd": "end_race"})["ok"]
    msgs = svc.live_messages(time.perf_counter())
    res = [m for m in msgs if m["type"] == "race_result"][0]
    assert res["reason"] == "pilot ended the race" and not res["rows"][0]["finished"]
    assert sim.race is None and bool(sim.drones.active[i])
    sim.close()


def test_race_ghosts_use_the_two_routing_modes():
    """The naive ghost flies the zero-weight route, the aware ghost the wind-weighted one, both from the same
    start to the same goal (they may coincide when the wind gives no reason to deviate)."""
    svc = make_service()
    sim = svc.sim
    i = first_flying(svc)
    assert svc.handle({"cmd": "take_control", "drone": i})["ok"]
    race = sim.race
    assert sim.planner_for("naive").weights == (0.0, 0.0, 0.0)
    assert sim.planner_for("aware").weights != (0.0, 0.0, 0.0)
    for mode in ("naive", "aware"):
        p = race.paths[mode]
        assert np.allclose(p[-1], race.goal, atol=1e-3)
    sim.end_race(); sim.close()


def test_take_control_refuses_a_drone_close_to_its_goal():
    from engine.scenario.runner import MIN_RACE_M
    svc = make_service()
    sim = svc.sim
    i = first_flying(svc)
    sim.targets[i] = np.r_[to_numpy(sim.drones.pos[i]).astype(float)[:2] + [10.0, 0.0], 0.0]   # goal 10 m away
    ack = svc.handle({"cmd": "take_control", "drone": i})
    assert not ack["ok"] and f"{MIN_RACE_M:.0f} m" in ack["reason"] and sim.race is None
    sim.close()
