"""Pilot mode: a person flies one drone against two autopilot ghosts (naive and wind-aware) in the same wind.

The race is a private 3-drone group, separate from the swarm (no separation forces between racers or with the
swarm), stepped right after the swarm in the same wind state, so all three fly through exactly the same air.
Racer 0 = the pilot (commanded velocity from the viewer), 1 = naive autopilot, 2 = wind-aware autopilot; both
autopilots get their route from the simulation's planner for that mode, from the same start to the same goal.
The swarm drone the pilot took over is frozen while the race runs and resumes its mission afterwards.

Scorecard per racer: time to reach the goal, energy proxy (same definition as the fleet metric), distance flown,
and the mean headwind / crosswind it met (wind relative to its own direction of travel).
"""
from __future__ import annotations

import numpy as np

from engine.backend import to_numpy, xp
from engine.swarm.drones import Drones

RACERS = ("pilot", "naive", "aware")
PILOT_REACH_M = 6.0         # the pilot finishes within this distance of the goal (autopilots: their own 3 m rule)
MAX_RACE_S = 240.0
TRAIL_DT_S = 0.25
PILOT_MAX_SPEED_FACTOR = 1.0    # full stick = cruise speed, the autopilots' speed: a fair race


def wind_components(u, vel):
    """Headwind (>= 0, against the motion) and crosswind magnitude of wind u [N,3] relative to velocity [N,3]."""
    u, vel = np.asarray(u, float), np.asarray(vel, float)
    sp = np.linalg.norm(vel[:, :2], axis=1)
    d = np.zeros_like(vel)
    ok = sp > 0.5
    d[ok, :2] = vel[ok, :2] / sp[ok, None]
    along = (u * d).sum(axis=1)
    head = np.where(ok, np.maximum(0.0, -along), 0.0)
    cross = np.where(ok, np.linalg.norm(u[:, :2] - along[:, None] * d[:, :2], axis=1), 0.0)
    return head, cross, ok


def route_stats(wind, pts, step_m: float = 4.0) -> dict:
    """Length (m) of a polyline and the mean headwind / crosswind (m/s) along it, sampled every step_m."""
    pts = np.asarray(pts, float).reshape(-1, 3)
    if len(pts) < 2:
        return dict(length_m=0.0, headwind_ms=0.0, crosswind_ms=0.0)
    samples, dirs = [], []
    for a, b in zip(pts[:-1], pts[1:]):
        seg = b - a
        L = float(np.linalg.norm(seg))
        if L < 1e-6:
            continue
        k = max(1, int(L // step_m))
        for j in range(k):
            samples.append(a + seg * (j + 0.5) / k)
            dirs.append(seg / L)
    if not samples:
        return dict(length_m=0.0, headwind_ms=0.0, crosswind_ms=0.0)
    u = to_numpy(wind.sample(np.asarray(samples, np.float32))).astype(float)
    d = np.asarray(dirs)
    horiz = np.linalg.norm(d[:, :2], axis=1) > 0.3            # climbs / descents carry no head/crosswind meaning
    dh = np.zeros_like(d)
    dh[horiz, :2] = d[horiz, :2] / np.linalg.norm(d[horiz, :2], axis=1)[:, None]
    along = (u * dh).sum(axis=1)
    head = np.maximum(0.0, -along)[horiz]
    cross = np.linalg.norm(u[:, :2] - along[:, None] * dh[:, :2], axis=1)[horiz]
    length = float(np.linalg.norm(np.diff(pts, axis=0), axis=1).sum())
    return dict(length_m=length, headwind_ms=float(head.mean()) if head.size else 0.0,
                crosswind_ms=float(cross.mean()) if cross.size else 0.0)


class Race:
    def __init__(self, sim, drone: int, naive_path, aware_path):
        self.sim, self.drone = sim, int(drone)
        self.start = to_numpy(sim.drones.pos[drone]).astype(float)
        self.goal = np.asarray(sim._goal(drone), float)
        self.drones = Drones(3, sim.layout.bounds_m, sim.sc.sim, separation=False)
        for k in range(3):
            self.drones.place(k, self.start)
            self.drones.vel[k] = sim.drones.vel[drone]            # carry the taken-over drone's momentum
        self.drones.set_path(0, [self.goal])
        self.drones.set_manual(0, True)
        self.drones.set_path(1, naive_path)
        self.drones.set_path(2, aware_path)
        self.paths = {"naive": np.asarray(naive_path, float), "aware": np.asarray(aware_path, float)}
        self.cruise = float(sim.sc.sim.cruise_ms)
        self.t = 0.0
        self.finish = [None, None, None]                        # seconds, or None while racing / not finished
        self.distance = np.zeros(3)
        self.head_sum = np.zeros(3)
        self.cross_sum = np.zeros(3)
        self.moving_t = np.zeros(3)
        self.trails = [[self.start.tolist()] for _ in range(3)]
        self._next_trail = TRAIL_DT_S
        self.ended = False
        self.reason = ""
        self.straight_m = float(np.linalg.norm(self.goal - self.start))
        self._u_pilot = np.zeros(3)

    # ------------------------------------------------------------------ control
    def input(self, stick) -> None:
        """stick [3] in [-1, 1] (world frame: x east, y north, z up), scaled to the pilot's top speed."""
        s = np.clip(np.asarray(stick, float).reshape(3), -1.0, 1.0)
        n = np.linalg.norm(s)
        if n > 1.0:
            s = s / n
        self.drones.steer(0, s * self.cruise * PILOT_MAX_SPEED_FACTOR)

    def quit(self) -> None:
        if not self.ended:
            self._end("pilot ended the race")

    # ------------------------------------------------------------------ stepping
    def step(self, dt: float, wind) -> None:
        if self.ended:
            return
        prev = to_numpy(self.drones.pos).astype(float)
        self.drones.step(dt, wind)
        self.t += dt
        pos = to_numpy(self.drones.pos).astype(float)
        vel = to_numpy(self.drones.vel).astype(float)
        racing = np.array([f is None for f in self.finish])
        self.distance[racing] += np.linalg.norm(pos - prev, axis=1)[racing]
        # the wind each racer met this step = what its physics step already sampled (no extra wind query:
        # on Tier 3 every query costs ~3 ms whatever the number of points)
        u = to_numpy(self.drones.u_last).astype(float)
        self._u_pilot = u[0].copy()
        head, cross, moving = wind_components(u, vel)
        m = racing & moving
        self.head_sum[m] += head[m] * dt
        self.cross_sum[m] += cross[m] * dt
        self.moving_t[m] += dt
        arrived = to_numpy(self.drones.arrived).astype(bool)
        for k in range(3):
            if self.finish[k] is not None:
                continue
            done = (np.linalg.norm(pos[k] - self.goal) < PILOT_REACH_M) if k == 0 else bool(arrived[k])
            if done:
                self.finish[k] = self.t
                self.drones.active[k] = False
                self.drones.vel[k] = 0
                self.trails[k].append(pos[k].tolist())
        if self.t >= self._next_trail:
            self._next_trail += TRAIL_DT_S
            for k in range(3):
                if self.finish[k] is None:
                    self.trails[k].append(pos[k].tolist())
        if self.finish[0] is not None and all(f is not None for f in self.finish):
            self._end("all finished")
        elif self.finish[0] is not None and self.t > self.finish[0] + 60.0:
            self._end("autopilot did not finish within 60 s of the pilot")
        elif self.t >= MAX_RACE_S:
            self._end(f"time limit {MAX_RACE_S:.0f} s")

    def _end(self, reason: str) -> None:
        self.ended, self.reason = True, reason

    # ------------------------------------------------------------------ outputs
    def state(self) -> dict:
        pos = to_numpy(self.drones.pos).astype(float)
        vel = to_numpy(self.drones.vel).astype(float)
        energy = to_numpy(self.drones.energy).astype(float)
        u = self._u_pilot[None]                                    # sampled by the last step, not re-queried
        head, cross, _ = wind_components(u, vel[:1])
        return {"type": "race", "drone": self.drone, "t": round(self.t, 2), "goal": self.goal.round(1).tolist(),
                "start": self.start.round(1).tolist(),
                "racers": [{"who": RACERS[k], "pos": pos[k].round(2).tolist(), "vel": vel[k].round(2).tolist(),
                            "finished": self.finish[k] is not None, "energy": round(float(energy[k]), 1),
                            "to_goal_m": round(float(np.linalg.norm(pos[k] - self.goal)), 1)} for k in range(3)],
                "pilot_wind": {"speed_ms": round(float(np.linalg.norm(u[0])), 2), "headwind_ms": round(float(head[0]), 2),
                               "crosswind_ms": round(float(cross[0]), 2)}}

    def result(self) -> dict:
        energy = to_numpy(self.drones.energy).astype(float)
        rows = []
        for k in range(3):
            mt = max(self.moving_t[k], 1e-9)
            rows.append({"who": RACERS[k], "finished": self.finish[k] is not None,
                         "time_s": None if self.finish[k] is None else round(self.finish[k], 2),
                         "energy": round(float(energy[k]), 1), "distance_m": round(float(self.distance[k]), 1),
                         "headwind_ms": round(float(self.head_sum[k] / mt), 2),
                         "crosswind_ms": round(float(self.cross_sum[k] / mt), 2)})
        return {"type": "race_result", "drone": self.drone, "reason": self.reason, "straight_m": round(self.straight_m, 1),
                "rows": rows, "trails": [np.round(np.asarray(t), 1).tolist() for t in self.trails],
                "paths": {k: np.round(v, 1).tolist() for k, v in self.paths.items()}}
