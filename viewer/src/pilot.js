import * as THREE from 'three';
import { simToThree } from './coords.js';
import { stickFromKeys, nearestOnScreen, bestPerColumn, PILOT_KEYS } from './pilot-logic.js';
import { RouteOverlay, SelectionRing, RaceLayer, COLORS } from './layers/overlays.js';

// Inspector (click a drone: live card + both routes) and pilot mode (take control, race two autopilot ghosts,
// scorecard). Server side: service/server.py (select_drone, take_control, pilot_input, end_race) and
// engine/scenario/race.py. Messages in: inspect (5 Hz), race (20 Hz), race_result (once).
const $ = (id) => document.getElementById(id);
const f1 = (v, u = '') => (Number.isFinite(v) ? `${v.toFixed(1)}${u}` : '–');

export function setupPilot({ scene, camera, orbit, canvas, net, drones, editor, toast, getSnapshot }) {
  const routes = new RouteOverlay(scene);
  const ring = new SelectionRing(scene);
  const race = new RaceLayer(scene);
  const st = { selected: -1, follow: false, racing: false, info: null, lastFollow: null, keys: new Set(), lastStick: '' };
  const tmp = new THREE.Vector3();

  // ---------------------------------------------------------------- picking (screen space: forgiving on small drones)
  let down = null;
  canvas.addEventListener('pointerdown', (e) => { down = [e.clientX, e.clientY]; });
  canvas.addEventListener('pointerup', (e) => {
    if (!down || editor.enabled || st.racing) return;
    if (Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 4) return;          // was an orbit drag
    const snap = getSnapshot(); if (!snap) return;
    const r = canvas.getBoundingClientRect(), n = snap.nDrones;
    const scr = new Float32Array(2 * n).fill(NaN);
    for (let i = 0; i < n; i++) {
      const [x, y, z] = drones.position(snap, i, 0);
      tmp.set(x, y, z).project(camera);
      if (tmp.z < 1) { scr[2 * i] = (tmp.x + 1) / 2 * r.width; scr[2 * i + 1] = (1 - tmp.y) / 2 * r.height; }
    }
    const i = nearestOnScreen(scr, e.clientX - r.left, e.clientY - r.top, 24);
    if (i >= 0) select(i); else if (st.selected >= 0) select(-1);
  });

  function select(i) {
    st.selected = i; st.info = null; routes.clear();
    net.send('select_drone', { drone: i >= 0 ? i : null });
    $('inspect').style.display = i >= 0 ? 'block' : 'none';
    if (i < 0) setFollow(false);
    else $('i-title').textContent = `Drone #${i}`;
  }

  function setFollow(on) { st.follow = on; st.lastFollow = null; $('i-follow').classList.toggle('on', on); }

  $('i-close').onclick = () => select(-1);
  $('i-follow').onclick = () => setFollow(!st.follow);
  $('i-pilot').onclick = async () => {
    const a = await net.send('take_control', { drone: st.selected });
    if (!a.ok) toast(a.reason, 'error');
  };
  $('r-end').onclick = () => net.send('end_race');
  $('s-close').onclick = () => { $('score').style.display = 'none'; race.clearTrails(); };
  $('s-keep').onclick = () => { $('score').style.display = 'none'; };

  // ---------------------------------------------------------------- keyboard piloting
  window.addEventListener('keydown', (e) => {
    if (!st.racing || e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT') return;
    const k = e.key.toLowerCase();
    if (k === 'escape') { net.send('end_race'); return; }
    if (PILOT_KEYS.has(k)) { st.keys.add(k); e.preventDefault(); }
  });
  window.addEventListener('keyup', (e) => st.keys.delete(e.key.toLowerCase()));
  window.addEventListener('blur', () => st.keys.clear());
  const camFwd = new THREE.Vector3();
  setInterval(() => {                                // 20 Hz stick; resend every 0.5 s even when unchanged
    if (!st.racing) return;
    camera.getWorldDirection(camFwd);
    const stick = stickFromKeys(st.keys, camFwd.toArray()).map((v) => Math.round(v * 1000) / 1000);
    const key = stick.join(','), now = performance.now();
    if (key !== st.lastStick || now - (st.stickAt || 0) > 500) {
      st.lastStick = key; st.stickAt = now; net.send('pilot_input', { stick });
    }
  }, 50);

  // ---------------------------------------------------------------- messages
  function onInspect(m) {
    if (m.drone !== st.selected) return;
    st.info = m;
    $('i-title').textContent = `Drone #${m.drone} · mission ${m.mission}${m.piloted ? ' · piloted' : ''}`;
    $('i-phase').textContent = m.phase;
    $('i-speed').textContent = `${f1(m.speed_ms, ' m/s')} / ${f1(m.altitude_m, ' m')}`;
    $('i-wind').textContent = f1(m.wind.speed_ms, ' m/s');
    $('i-hc').textContent = `${f1(m.wind.headwind_ms)} / ${f1(m.wind.crosswind_ms)} m/s`;
    $('i-energy').textContent = f1(m.energy);
    $('i-drift').textContent = `${m.drift_mean_m.toFixed(2)} / ${m.drift_max_m.toFixed(1)} m`;
    $('i-near').textContent = `${m.near_collisions}`;
    $('i-time').textContent = m.mission_s == null ? '–' : f1(m.mission_s, ' s');
    for (const mode of ['aware', 'naive']) {
      const r = m.routes?.[mode], el = $(`i-route-${mode}`);
      const label = mode === 'aware' ? 'wind-aware' : 'naive';
      const cur = mode === m.routing ? ' (in use)' : '';
      el.innerHTML = r ? `<span class="sw" style="background:${COLORS[mode]}"></span><b>${label}${cur}</b> ${r.length_m.toFixed(0)} m · head ${r.headwind_ms.toFixed(1)} · cross ${r.crosswind_ms.toFixed(1)} m/s`
                       : `<span class="sw" style="background:${COLORS[mode]}"></span>${label}: ${m.flying ? 'computing…' : 'shown while flying'}`;
    }
    $('i-pilot').disabled = !m.flying || st.racing;
    routes.set(m.flying ? m.routes : null, m.routing);
  }

  function onRace(m, nowS) {
    if (!st.racing) {
      st.racing = true; drones.hidden = m.drone; routes.clear(); setFollow(true);
      $('racebar').style.display = 'block'; $('score').style.display = 'none'; $('inspect').style.display = 'none';
      canvas.focus?.();
      toast('Pilot mode: fly to the yellow beam. W A S D + E / Q', 'info', 4000);
    }
    race.update(m, nowS);
    $('r-time').textContent = f1(m.t, ' s');
    $('r-wind').textContent = `wind on you: head ${f1(m.pilot_wind.headwind_ms)} · cross ${f1(m.pilot_wind.crosswind_ms)} m/s`;
    m.racers.forEach((r, k) => {
      $(`r-${k}d`).textContent = r.finished ? 'landed ✓' : `${r.to_goal_m.toFixed(0)} m to go`;
      $(`r-${k}e`).textContent = `energy ${r.energy.toFixed(0)}`;
    });
  }

  function onResult(m) {
    st.racing = false; st.keys.clear(); drones.hidden = -1; setFollow(false);
    $('racebar').style.display = 'none';
    race.finish(m);
    const names = ['You', 'Naive autopilot', 'Wind-aware autopilot'], cols = ['time_s', 'energy', 'distance_m', 'headwind_ms', 'crosswind_ms'];
    const best = bestPerColumn(m.rows, cols);
    const fmt = { time_s: (v) => `${v.toFixed(1)} s`, energy: (v) => v.toFixed(0), distance_m: (v) => `${v.toFixed(0)} m`,
                  headwind_ms: (v) => `${v.toFixed(2)} m/s`, crosswind_ms: (v) => `${v.toFixed(2)} m/s` };
    $('s-body').innerHTML = m.rows.map((r, i) => `<tr><td><span class="sw" style="background:${[COLORS.pilot, COLORS.naive, COLORS.aware][i]}"></span>${names[i]}</td>` +
      cols.map((c) => {
        const v = r[c];
        const txt = c === 'time_s' && !r.finished ? 'did not finish' : (v == null ? '–' : fmt[c](v));
        return `<td class="${best[c] === i ? 'best' : ''}">${txt}</td>`;
      }).join('') + '</tr>').join('');
    $('s-title').textContent = `Race result · drone #${m.drone}`;
    $('s-sub').textContent = `Straight-line distance ${m.straight_m.toFixed(0)} m · ${m.reason}`;
    $('score').style.display = 'block';
    if (st.selected >= 0) $('inspect').style.display = 'block';
  }

  // ---------------------------------------------------------------- per frame
  function frame(nowS, ageS) {
    race.frame(nowS);
    const snap = getSnapshot();
    let target = null;
    if (st.racing) target = race.pilotPosThree()?.toArray();
    else if (st.selected >= 0 && snap && st.selected < snap.nDrones) target = drones.position(snap, st.selected, ageS);
    ring.place(!st.racing && target ? [target[0], target[1] + 0.5, target[2]] : null, nowS);
    if (st.follow && target) {                       // follow: move camera and orbit target by the drone's motion
      if (st.lastFollow) {
        const d = [target[0] - st.lastFollow[0], target[1] - st.lastFollow[1], target[2] - st.lastFollow[2]];
        camera.position.x += d[0]; camera.position.y += d[1]; camera.position.z += d[2];
        orbit.target.x += d[0]; orbit.target.y += d[1]; orbit.target.z += d[2];
      } else {                                       // first frame: aim at the drone, keep the current distance
        const off = camera.position.clone().sub(orbit.target).setLength(Math.min(camera.position.distanceTo(orbit.target), 160));
        orbit.target.set(...target); camera.position.copy(orbit.target).add(off);
      }
      st.lastFollow = target.slice();
    }
  }

  function onHello() {                               // new scenario / tier: everything restarts on the server
    if (st.racing) { st.racing = false; $('racebar').style.display = 'none'; drones.hidden = -1; }
    race.reset(); routes.clear(); select(-1);
  }

  return {
    state: st, frame, onHello,
    onMessage(m, nowS) {
      if (m.type === 'inspect') onInspect(m);
      else if (m.type === 'race') onRace(m, nowS);
      else if (m.type === 'race_result') onResult(m);
    },
  };
}
