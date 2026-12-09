import * as THREE from 'three';
import { simToThree } from '../coords.js';
import { detailedGeometry } from './drones.js';

// Inspector + pilot-mode overlays: route tubes, a selection ring, and the 3-drone race (pilot, naive ghost,
// wind-aware ghost) with live trails and a goal beacon. All inputs are in simulation coordinates (x east, y north,
// z up) and converted with simToThree.

export const COLORS = { naive: '#ff9f43', aware: '#4aa8ff', pilot: '#ffd23f' };
const SCALE = 4.0;

// A tube along a polyline [[x,y,z], ...] (sim coords): a CurvePath of straight segments, so corners stay sharp.
export function polylineTube(points, radius, color, opacity) {
  const path = new THREE.CurvePath();
  let prev = null, n = 0;
  for (const p of points) {
    const v = new THREE.Vector3(...simToThree(p[0], p[1], p[2]));
    if (prev && v.distanceToSquared(prev) > 1e-4) { path.add(new THREE.LineCurve3(prev, v)); n++; }
    prev = v;
  }
  if (n === 0) return null;
  const geo = new THREE.TubeGeometry(path, Math.min(Math.max(n * 3, 8), 1200), radius, 6, false);
  const mat = new THREE.MeshBasicMaterial({ color, transparent: opacity < 1, opacity, depthWrite: opacity >= 1 });
  const mesh = new THREE.Mesh(geo, mat);
  mesh.renderOrder = 3;
  return mesh;
}

const disposeAll = (group) => {
  for (const c of [...group.children]) { c.geometry?.dispose(); c.material?.dispose(); group.remove(c); }
};

// ---------------------------------------------------------------- inspector routes + selection ring
export class RouteOverlay {
  constructor(scene) {
    this.group = new THREE.Group(); scene.add(this.group);
    this.key = '';
  }

  // routes: {naive:{points,...}, aware:{points,...}}; current: the swarm's routing mode (drawn solid)
  set(routes, current) {
    const key = JSON.stringify([current, routes?.naive?.points?.length, routes?.aware?.points?.[1], routes?.naive?.points?.[1]]);
    if (key === this.key) return;
    this.key = key; disposeAll(this.group);
    if (!routes) return;
    for (const mode of ['naive', 'aware']) {
      const r = routes[mode]; if (!r) continue;
      const t = polylineTube(r.points, mode === current ? 1.1 : 0.8, COLORS[mode], mode === current ? 0.95 : 0.55);
      if (t) this.group.add(t);
    }
  }

  clear() { this.key = ''; disposeAll(this.group); }
}

export class SelectionRing {
  constructor(scene) {
    this.mesh = new THREE.Mesh(new THREE.TorusGeometry(7, 0.6, 8, 40),
                               new THREE.MeshBasicMaterial({ color: '#ffffff', transparent: true, opacity: 0.9 }));
    this.mesh.rotation.x = Math.PI / 2; this.mesh.visible = false; this.mesh.renderOrder = 4;
    scene.add(this.mesh);
  }
  place(posThree, nowS) {
    if (!posThree) { this.mesh.visible = false; return; }
    this.mesh.visible = true; this.mesh.position.set(...posThree);
    const s = 1 + 0.12 * Math.sin(nowS * 5); this.mesh.scale.set(s, s, s);
  }
}

// ---------------------------------------------------------------- pilot-mode race
export class RaceLayer {
  constructor(scene) {
    this.group = new THREE.Group(); this.group.visible = false; scene.add(this.group);
    const geo = detailedGeometry();
    const mk = (color, opacity) => {
      const m = new THREE.Mesh(geo, new THREE.MeshStandardMaterial({
        color, emissive: color, emissiveIntensity: 0.35, roughness: 0.5, transparent: opacity < 1, opacity }));
      m.scale.setScalar(SCALE * 1.15); m.renderOrder = 5; this.group.add(m); return m;
    };
    this.bodies = [mk(COLORS.pilot, 1), mk(COLORS.naive, 0.6), mk(COLORS.aware, 0.6)];
    this.trailGroup = new THREE.Group(); scene.add(this.trailGroup);
    // goal: a tall translucent beam + a ground ring
    const beam = new THREE.Mesh(new THREE.CylinderGeometry(2.5, 2.5, 140, 16, 1, true),
                                new THREE.MeshBasicMaterial({ color: COLORS.pilot, transparent: true, opacity: 0.18, depthWrite: false, side: THREE.DoubleSide }));
    beam.position.y = 70;
    const ring = new THREE.Mesh(new THREE.TorusGeometry(6, 0.7, 8, 40), new THREE.MeshBasicMaterial({ color: COLORS.pilot }));
    ring.rotation.x = Math.PI / 2; ring.position.y = 0.5;
    this.goal = new THREE.Group(); this.goal.add(beam, ring); this.goal.visible = false; scene.add(this.goal);
    // guide: a dashed line from the pilot to the goal, so the way is clear even when the beam is off-screen
    const gg = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3()]);
    this.guide = new THREE.Line(gg, new THREE.LineDashedMaterial({ color: COLORS.pilot, dashSize: 4, gapSize: 3, transparent: true, opacity: 0.8 }));
    this.guide.frustumCulled = false; this.guide.visible = false; scene.add(this.guide);
    this.state = null; this.at = 0;
    this.trails = [[], [], []]; this._trailT = 0;
    this._q = new THREE.Quaternion(); this._qp = new THREE.Quaternion();
    this._y = new THREE.Vector3(0, 1, 0); this._x = new THREE.Vector3(1, 0, 0);
  }

  get active() { return this.group.visible; }

  update(msg, nowS) {
    if (!this.group.visible) {                      // a new race: reset trails, place the goal
      this.clearTrails(); this.group.visible = true; this.goal.visible = true;
      this.goal.position.set(...simToThree(msg.goal[0], msg.goal[1], 0));
    }
    this.state = msg; this.at = nowS;
    msg.racers.forEach((r, k) => {                  // append to the live trail when moved > 1.5 m
      const tr = this.trails[k], last = tr[tr.length - 1];
      if (!last || Math.hypot(r.pos[0] - last[0], r.pos[1] - last[1], r.pos[2] - last[2]) > 1.5) tr.push(r.pos);
    });
  }

  // per frame: dead-reckon from the last 20 Hz state; rebuild trail tubes twice a second
  frame(nowS) {
    if (!this.state || !this.group.visible) return;
    const a = Math.min(nowS - this.at, 0.12);
    this.state.racers.forEach((r, k) => {
      const v = r.finished ? [0, 0, 0] : r.vel;
      const p = simToThree(r.pos[0] + v[0] * a, r.pos[1] + v[1] * a, r.pos[2] + v[2] * a);
      const b = this.bodies[k]; b.position.set(p[0], p[1] + 0.5, p[2]);
      const [vx, , vz] = simToThree(v[0], v[1], v[2]); const sp = Math.hypot(vx, vz);
      if (sp > 0.5) {
        this._q.setFromAxisAngle(this._y, Math.atan2(-vx, -vz));
        this._qp.setFromAxisAngle(this._x, -Math.min(sp / 12, 1.2) * 0.25); this._q.multiply(this._qp);
        b.quaternion.copy(this._q);
      }
    });
    const pilot = this.state.racers[0];
    this.guide.visible = !pilot.finished;
    if (this.guide.visible) {
      const p = this.bodies[0].position, g = this.goal.position, arr = this.guide.geometry.attributes.position.array;
      arr[0] = p.x; arr[1] = p.y; arr[2] = p.z; arr[3] = g.x; arr[4] = 1; arr[5] = g.z;
      this.guide.geometry.attributes.position.needsUpdate = true; this.guide.computeLineDistances();
    }
    if (nowS - this._trailT > 0.5) { this._trailT = nowS; this._drawTrails(this.trails); }
  }

  pilotPosThree() { return this.state ? this.bodies[0].position : null; }

  _drawTrails(trails) {
    disposeAll(this.trailGroup);
    const cols = [COLORS.pilot, COLORS.naive, COLORS.aware];
    trails.forEach((tr, k) => { const t = polylineTube(tr, k === 0 ? 0.9 : 0.7, cols[k], k === 0 ? 0.95 : 0.8); if (t) this.trailGroup.add(t); });
  }

  // the race is over: keep the authoritative trails from the scorecard, hide the racers
  finish(result) {
    this.group.visible = false; this.state = null; this.guide.visible = false;
    this.trails = result.trails.map((t) => t.slice());
    this._drawTrails(this.trails);
  }

  clearTrails() { this.trails = [[], [], []]; disposeAll(this.trailGroup); this.goal.visible = false; }

  reset() { this.group.visible = false; this.state = null; this.guide.visible = false; this.clearTrails(); }
}
