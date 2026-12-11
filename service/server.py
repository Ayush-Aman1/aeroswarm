"""AeroSwarm live service: steps the engine, streams binary snapshots at 20 Hz over /ws, serves viewer/dist.

    python -m service.server --scenario scenarios/block_small.json --wind synthetic [--port 8080]
Protocol: docs/protocol.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np
from aiohttp import WSMsgType, web

from engine import backend
from engine.backend import to_numpy
from engine.protocol import Snapshot, pack_snapshot
from engine.scenario.runner import Simulation
from engine.scenario.schema import (Building, Inflow, SchemaError, Scenario, inflow_from_dict, load_scenario,
                                    scenario_from_dict)
from engine.wind.factory import make_wind
from service.edit import validate_edit
from service.tracers import Tracers

log = logging.getLogger("aeroswarm.service")
ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_BUDGET = 1_000_000
FLAG_PAUSED = 1


def available_tiers(field_dir: Path | None = None) -> list[str]:
    from engine.wind.factory import available_tiers as _a
    return _a(field_dir)


ROUTES_REFRESH_S = 5.0     # inspector: re-plan the selected drone's two routes at most this often


class Service:
    def __init__(self, scenario: Scenario, wind_name: str = "synthetic", n_tracers: int = 8000,
                 tick_hz: float = 20.0, scenarios_dir: Path | None = None, slice_z: float = 30.0,
                 wind_cfg: dict | None = None, seed: int | None = None):
        self.scenarios_dir = scenarios_dir or ROOT / "scenarios"
        self.tick_hz = tick_hz
        self.n_tracers = n_tracers
        self.slice_z = slice_z
        self.wind_cfg = wind_cfg or {}
        self.paused = False
        self.clients: set[web.WebSocketResponse] = set()
        self._busy: set[web.WebSocketResponse] = set()
        self._task: asyncio.Task | None = None
        self._fps = 0.0
        self._last_snapshot_bytes = 0
        self._next_stats = 0.0
        self.tier = wind_name
        self.selected: int | None = None          # inspector: the drone the viewer clicked
        self._inspect_next = 0.0
        self._routes_cache: tuple[float, tuple, dict] | None = None
        self._routes_future = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inspector-routes")
        self._load(scenario, wind_name, seed)

    # ---------------------------------------------------------------- engine lifecycle
    def _load(self, scenario: Scenario, wind_name: str, seed: int | None = None) -> None:
        old = getattr(self, "sim", None)
        if old is not None:
            old.close()
        self.scenario = scenario
        cfg = dict(self.wind_cfg)
        if wind_name == "lbmpy" and not backend.is_gpu:
            cfg.setdefault("dx_m", 8.0)      # CPU lbmpy cannot run the 2 m grid in real time; GPU boxes use 2 m
            log.warning("lbmpy on CPU: coarse %.0f m grid (use the NVIDIA laptop for the 2 m grid)", cfg["dx_m"])
        self.sim = Simulation(scenario, wind_name=wind_name, seed=seed, continuous=True, async_planner=True,
                              wind_cfg=cfg)
        self.selected, self._routes_cache = None, None
        self.tier = wind_name
        self.tracers = Tracers(self.n_tracers, self.sim.layout.bounds_m, seed=scenario.seed)
        self.tracers.set_direction(self.sim.inflow.direction_deg)

    def hello(self) -> dict:
        sc, sim = self.scenario, self.sim
        return {"type": "hello", "protocol": 1, "scenario": sc.name, "layout": {**sim.layout.to_dict(),
                "version": sim.layout_version}, "depots": [{"id": d.id, "x": d.x, "y": d.y} for d in sc.depots],
                "targets": [{"id": m.id, "x": m.target[0], "y": m.target[1]} for m in sc.missions],
                "inflow": sim.inflow.to_dict(), "tier": self.tier, "routing": sim.routing,
                "tiers_available": available_tiers(), "slice_z": self.slice_z,
                "scenarios": sorted(p.stem for p in self.scenarios_dir.glob("*.json")),
                "paused": self.paused}

    # ---------------------------------------------------------------- stepping
    def tick(self) -> bytes:
        """One simulation step (unless paused) and the binary snapshot for it."""
        t0 = time.perf_counter()
        if not self.paused:
            self.sim.step()
            self.tracers.step(self.sim.wind, self.sim.dt)
        snap = self._snapshot()
        data = pack_snapshot(snap)
        self._last_snapshot_bytes = len(data)
        self._step_ms = (time.perf_counter() - t0) * 1e3
        return data

    def _snapshot(self) -> Snapshot:
        sim = self.sim
        sl = np.linalg.norm(to_numpy(sim.wind.slice_z(self.slice_z)), axis=2).astype(np.float16)
        tr = self.tracers.pos
        est = 24 * sim.n + 12 * len(tr) + sl.size * 2
        while est > SNAPSHOT_BUDGET - 4096 and min(sl.shape) > 8:        # keep each frame under 1 MB
            sl = sl[::2, ::2]
            est = 24 * sim.n + 12 * len(tr) + sl.size * 2
        return sim.snapshot(tracers=tr, slice_speed=np.ascontiguousarray(sl), slice_z=self.slice_z,
                            flags=FLAG_PAUSED if self.paused else 0)

    def stats_message(self) -> dict:
        sim = self.sim
        return {"type": "stats", "tier": self.tier, "routing": sim.routing, "step": sim.step_count,
                "sim_time": round(sim.t, 2), "fps_server": round(self._fps, 1),
                "snapshot_bytes": self._last_snapshot_bytes, "settling": sim.settling,
                "step_ms": round(getattr(self, "_step_ms", 0.0), 2), "wind": sim.wind.stats(),
                "metrics": sim.live_metrics(), "paused": self.paused, "layout_version": sim.layout_version,
                "inflow": sim.inflow.to_dict()}

    # ---------------------------------------------------------------- inspector / pilot mode
    def live_messages(self, now: float) -> list[dict]:
        """JSON side-channel per tick: race state (every tick while racing), race result (once), and the
        inspector card for the selected drone (5 Hz). The binary snapshot format is unchanged."""
        out = []
        race = self.sim.race
        if race is not None:
            out.append(race.state())
            if race.ended:
                out.append(self.sim.end_race())
                self.sim.events.append({"type": "toast", "level": "info", "text": "Race over: scorecard ready"})
        if self.selected is not None and now >= self._inspect_next:
            self._inspect_next = now + 0.2
            msg = self.inspect_message()
            if msg is not None:
                out.append(msg)
        return out

    @staticmethod
    def _plan_routes(sim, key, start, goal) -> tuple:
        """Worker thread: A* for both modes (numpy + pure Python, no wind queries, no GPU). The wind statistics
        along each route are computed on the event loop when the result is collected (_routes_for)."""
        out = {}
        for mode in ("naive", "aware"):
            wps = sim.planner_for(mode).plan(start, goal)
            if wps is not None:
                out[mode] = np.vstack([start[None], np.asarray(wps, float)])
        return sim, key, out

    def _routes_for(self, i: int) -> dict:
        """Both modes' routes from drone i's position to its goal + their length / mean head- and crosswind.
        Planned on a worker thread (re-planning on the event loop froze the 20 Hz loop for ~120 ms), refreshed when
        the drone's leg or the layout changes, or every ROUTES_REFRESH_S; until a result is ready the last routes
        for this drone are shown (an empty dict for a newly selected drone: the viewer says 'computing')."""
        from engine.scenario.race import route_stats
        sim, now = self.sim, time.perf_counter()
        key = (i, int(sim.leg_epoch[i]), sim.layout_version)
        fut = self._routes_future
        if fut is not None and fut.done():
            self._routes_future = None
            try:
                fsim, fkey, raw = fut.result()
            except Exception:  # noqa: BLE001 - a failed background plan must not stop the service
                log.exception("route planning for the inspector failed")
                fsim, fkey, raw = None, None, {}
            if fsim is sim and fkey[0] == i and fkey[2] == sim.layout_version:
                routes = {m: {"points": np.round(p, 1).tolist(),
                              **{k: round(v, 2) for k, v in route_stats(sim.wind, p).items()}} for m, p in raw.items()}
                self._routes_cache = (now, fkey, routes)
        cache = self._routes_cache
        fresh = cache is not None and cache[1] == key and now - cache[0] < ROUTES_REFRESH_S
        if not fresh and self._routes_future is None:
            start = to_numpy(sim.drones.pos[i]).astype(float)
            self._routes_future = self._pool.submit(self._plan_routes, sim, key, start, np.asarray(sim._goal(i), float))
        return cache[2] if cache is not None and cache[1][0] == i else {}

    def inspect_message(self) -> dict | None:
        from engine.scenario.race import wind_components
        from engine.scenario.runner import DELIVERING, DONE, IDLE, OUTBOUND, RETURNING
        sim, i = self.sim, self.selected
        if i is None or not 0 <= i < sim.n:
            return None
        names = {IDLE: "waiting at depot", OUTBOUND: "flying to target", DELIVERING: "delivering",
                 RETURNING: "returning to depot", DONE: "done"}
        ph = int(sim.phase[i])
        pos = to_numpy(sim.drones.pos[i]).astype(float)
        vel = to_numpy(sim.drones.vel[i]).astype(float)
        u = to_numpy(sim.wind.sample(pos[None].astype(np.float32))).astype(float)
        head, cross, _ = wind_components(u, vel[None])
        flying = ph in (OUTBOUND, RETURNING) and bool(sim.drones.active[i])
        drift_mean, drift_max = sim.metrics.drift_of(i)
        msg = {"type": "inspect", "drone": i, "mission": sim.sc.missions[i].id, "phase": names.get(ph, "?"),
               "flying": flying, "piloted": sim.frozen == i, "routing": sim.routing,
               "pos": pos.round(1).tolist(), "speed_ms": round(float(np.linalg.norm(vel)), 2),
               "altitude_m": round(float(pos[2]), 1),
               "wind": {"speed_ms": round(float(np.linalg.norm(u[0])), 2), "headwind_ms": round(float(head[0]), 2),
                        "crosswind_ms": round(float(cross[0]), 2), "vec": u[0].round(2).tolist()},
               "energy": round(float(to_numpy(sim.drones.energy[i])), 1),
               "drift_mean_m": round(drift_mean, 2), "drift_max_m": round(drift_max, 2),
               "near_collisions": int(to_numpy(sim.drones.near_count[i])),
               "mission_s": round(float(sim.t - sim.start_t[i]), 1) if ph not in (IDLE, DONE) else None,
               "goal": np.asarray(sim._goal(i), float).round(1).tolist()}
        if flying:
            msg["path"] = np.round(sim.remaining_path(i), 1).tolist()
            msg["routes"] = self._routes_for(i)
        return msg

    async def run(self) -> None:
        period = 1.0 / self.tick_hz
        nxt = time.perf_counter()
        last = nxt
        while True:
            data = self.tick()
            now = time.perf_counter()
            self._fps = 0.9 * self._fps + 0.1 * (1.0 / max(now - last, 1e-6)) if self._fps else self.tick_hz
            last = now
            await self._broadcast_events()
            if self.clients:
                for ws in list(self.clients):
                    if ws in self._busy:
                        continue                              # slow client: drop this frame
                    self._busy.add(ws)
                    asyncio.create_task(self._send(ws, data))
                if now >= self._next_stats:
                    self._next_stats = now + 0.5
                    await self._broadcast_json(self.stats_message())
                for msg in self.live_messages(now):
                    await self._broadcast_json(msg)
            nxt += period
            await asyncio.sleep(max(0.0, nxt - time.perf_counter()))
            if time.perf_counter() - nxt > 1.0:
                nxt = time.perf_counter()                     # fell behind: don't burst-catch-up

    async def _send(self, ws, data: bytes) -> None:
        try:
            await ws.send_bytes(data)
        except Exception:  # noqa: BLE001
            self.clients.discard(ws)
        finally:
            self._busy.discard(ws)

    async def _broadcast_json(self, msg: dict) -> None:
        text = json.dumps(msg)
        for ws in list(self.clients):
            try:
                await ws.send_str(text)
            except Exception:  # noqa: BLE001
                self.clients.discard(ws)

    async def _broadcast_events(self) -> None:
        ev, self.sim.events = self.sim.events, []
        for e in ev:
            if e["type"] == "layout_commit":
                lay = {**self.sim.layout.to_dict(), "version": self.sim.layout_version}
                self.tracers.set_direction(self.sim.inflow.direction_deg)
                await self._broadcast_json({"type": "layout", **lay, "inflow": self.sim.inflow.to_dict()})
            elif e["type"] in ("settling", "toast"):
                await self._broadcast_json(e)

    # ---------------------------------------------------------------- commands
    def handle(self, msg: dict) -> dict:
        """Execute one client command; returns the ack dict."""
        cmd = msg.get("cmd")
        ack = {"type": "ack", "id": msg.get("id"), "cmd": cmd, "ok": True}
        try:
            fn = getattr(self, f"_cmd_{cmd}", None)
            if fn is None:
                return {**ack, "ok": False, "reason": f"unknown command {cmd!r}"}
            reason = fn(msg)
            if reason:
                return {**ack, "ok": False, "reason": reason}
        except (SchemaError, KeyError, TypeError, ValueError) as exc:
            return {**ack, "ok": False, "reason": f"bad {cmd}: {exc}"}
        return ack

    def _cmd_pause(self, m):
        self.paused = True

    def _cmd_resume(self, m):
        self.paused = False

    def _cmd_set_slice_z(self, m):
        z = float(m["z"])
        if not 0 <= z <= self.sim.layout.ceiling_m:
            return "z out of range"
        self.slice_z = z

    def _cmd_set_routing(self, m):
        if m.get("mode") not in ("naive", "aware"):
            return "mode must be naive|aware"
        self.sim.set_routing(m["mode"])

    def _cmd_set_inflow(self, m):
        cur = self.sim.inflow
        new = inflow_from_dict({"speed_ms": m.get("speed_ms", cur.speed_ms),
                                "direction_deg": m.get("direction_deg", cur.direction_deg) % 360.0,
                                "roughness": cur.roughness})
        if self.sim.settling:
            return "wind is still settling from the previous edit"
        self.sim.begin_layout_change(self.sim.layout, new)

    def _cmd_edit_building(self, m):
        b = m["building"]
        new = Building(int(b["id"]), float(b["x"]), float(b["y"]), float(b["w"]), float(b["d"]), float(b["h"]))
        ok, reason, new_layout = validate_edit(self.sim, new)
        if not ok:
            return reason
        if self.tier == "fluidx3d" and not self.sim.wind.covers(new_layout):
            # Tier 2 only has precomputed CFD for the stored layouts: keeping its field after an edit would show
            # the old buildings' wakes. Hot-swap to Tier 3 (instant analytic wind) without restarting the swarm.
            self.sim.swap_wind(make_wind("synthetic", self.sim.layout, self.sim.inflow, self.sim.dt))
            self.tier = "synthetic"
            self.tracers.set_direction(self.sim.inflow.direction_deg)
            self.sim.events.append({"type": "toast", "level": "info", "text":
                                    "Edited city has no precomputed CFD field: switched to Tier 3 (instant wind)"})
            log.info("edit left the Tier 2 presets: wind hot-swapped to synthetic")
        self.sim.begin_layout_change(new_layout, self.sim.inflow)

    def _cmd_select_drone(self, m):
        d = m.get("drone")
        if d is None:
            self.selected = None
            return
        d = int(d)
        if not 0 <= d < self.sim.n:
            return f"no drone {d}"
        self.selected, self._inspect_next = d, 0.0

    def _cmd_take_control(self, m):
        d = int(m.get("drone", self.selected if self.selected is not None else -1))
        if not 0 <= d < self.sim.n:
            return "select a drone first"
        if self.sim.settling:
            return "wind is still settling"
        try:
            self.sim.start_race(d)
        except ValueError as exc:
            return str(exc)
        self.selected = d

    def _cmd_pilot_input(self, m):
        race = self.sim.race
        if race is None or race.ended:
            return "no race running"
        race.input(m["stick"])

    def _cmd_end_race(self, m):
        race = self.sim.race
        if race is None:
            return "no race running"
        race.quit()                    # the run loop sends the scorecard and resumes the drone on its next tick

    def _cmd_set_tier(self, m):
        tier = m.get("tier")
        if tier not in available_tiers():
            return f"tier {tier!r} is not available on this machine (available: {available_tiers()})"
        if self.sim.settling:
            return "wind is still settling"
        try:
            self._load(replace(self.scenario, layout=self.sim.layout, inflow=self.sim.inflow), tier,
                       seed=self.sim.seed)
        except Exception as exc:  # noqa: BLE001 - report to the client, keep the old simulation
            log.exception("tier switch failed")
            return f"could not start tier {tier}: {exc}"

    def _cmd_load_scenario(self, m):
        if "scenario" in m:
            sc = scenario_from_dict(m["scenario"])
        else:
            name = Path(str(m["name"])).stem            # no path traversal
            p = self.scenarios_dir / f"{name}.json"
            if not p.exists():
                return f"no such scenario {name!r}"
            sc = load_scenario(p)
        self._load(sc, self.tier)


# ------------------------------------------------------------------------------------------ app
def make_app(service: Service, start_loop: bool = True) -> web.Application:
    app = web.Application()
    dist = ROOT / "viewer" / "dist"

    async def ws_handler(request):
        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, heartbeat=20)
        await ws.prepare(request)
        service.clients.add(ws)
        await ws.send_str(json.dumps(service.hello()))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    await ws.send_str(json.dumps({"type": "ack", "ok": False, "reason": "invalid JSON"}))
                    continue
                ack = service.handle(data)
                await ws.send_str(json.dumps(ack))
                if ack["ok"] and data.get("cmd") in ("load_scenario", "set_tier"):
                    await service._broadcast_json(service.hello())
        finally:
            service.clients.discard(ws)
        return ws

    async def index(request):
        f = dist / "index.html"
        if f.exists():
            # no-cache: the browser must revalidate the page every time, so a rebuilt viewer (new hashed asset names,
            # e.g. after switching branches) is picked up on a normal reload instead of a stale cached copy
            return web.FileResponse(f, headers={"Cache-Control": "no-cache"})
        return web.Response(text="AeroSwarm service is running, but viewer/dist is missing. Build it with: "
                                 "cd viewer && npm ci && npm run build", content_type="text/plain")

    async def api_scenarios(request):
        return web.json_response(sorted(p.stem for p in service.scenarios_dir.glob("*.json")))

    async def api_state(request):
        return web.json_response({"hello": service.hello(), "stats": service.stats_message(),
                                  "backend": backend.backend_name})

    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/scenarios", api_scenarios)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/", index)
    if (dist / "assets").exists():
        app.router.add_static("/assets", dist / "assets")
    if dist.exists():
        for f in dist.iterdir():
            if f.is_file() and f.name != "index.html":
                app.router.add_get(f"/{f.name}", lambda r, f=f: web.FileResponse(f))

    async def on_start(app):
        if start_loop:
            service._task = asyncio.create_task(service.run())

    async def on_stop(app):
        if service._task:
            service._task.cancel()
        service.sim.close()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


def process_alive(pid: int) -> bool:
    """True while process `pid` runs. On Windows via OpenProcess/WaitForSingleObject: os.kill(pid, 0) would
    *terminate* the process there (signal 0 maps to TerminateProcess)."""
    import os
    import sys
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32
        SYNCHRONIZE, WAIT_TIMEOUT = 0x00100000, 0x102
        h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not h:
            return False                                   # gone (or not ours to watch)
        try:
            return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)                               # POSIX: signal 0 only checks existence
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def watch_parent(pid: int, interval_s: float = 1.0) -> None:
    """Exit the whole service when process `pid` ends: demo.ps1 passes its own PID, so closing the demo window
    (even with the X button, which skips its cleanup) stops the server and frees the port."""
    import os
    import threading

    def loop():
        while process_alive(pid):
            time.sleep(interval_s)
        log.warning("parent process %d ended: shutting down the service", pid)
        os._exit(0)

    threading.Thread(target=loop, name="parent-watch", daemon=True).start()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--parent-pid", type=int, default=None,
                    help="exit when this process ends (demo.ps1 passes its own PID so closing it frees the port)")
    ap.add_argument("--scenario", default=str(ROOT / "scenarios/block_small.json"))
    ap.add_argument("--wind", default="synthetic", help="synthetic | fluidx3d | lbmpy")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--tracers", type=int, default=8000)
    ap.add_argument("--hz", type=float, default=20.0)
    ap.add_argument("--wind-cfg", default=None, help="JSON dict of adapter options")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if a.parent_pid:
        watch_parent(a.parent_pid)
    t0 = time.perf_counter()
    sc = load_scenario(a.scenario)
    svc = Service(sc, a.wind, a.tracers, a.hz, wind_cfg=json.loads(a.wind_cfg) if a.wind_cfg else None)
    log.info("engine ready in %.1f s (backend %s, tier %s)", time.perf_counter() - t0, backend.backend_name, a.wind)
    print(f"AeroSwarm service: http://{a.host}:{a.port}  (ws://{a.host}:{a.port}/ws)", flush=True)
    web.run_app(make_app(svc), host=a.host, port=a.port, print=None)


if __name__ == "__main__":
    main()
