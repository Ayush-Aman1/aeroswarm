# WebXR drone's-eye view (P11)

What is built: `viewer/src/xr.js` + `viewer/src/rig.js`. `renderer.xr` is enabled, a `VRButton` sits in the HUD,
the camera lives in a dolly group that rides the selected drone with smoothed position and heading, and controllers
can grab buildings.

## No headset needed: built-in Meta emulator (IWER)
The viewer ships Meta's **Immersive Web Emulation Runtime** (`iwer`, MIT) and its **DevUI** (`@iwer/devui`, MIT),
wired in `viewer/src/xr-emulator.js`. On load, the page asks the browser whether real VR (`immersive-vr`) is
supported. If not (any normal PC), it installs an emulated **Meta Quest 3** and the HUD button reads
**ENTER VR** instead of "VR NOT SUPPORTED". A real headset is always used as is.

* URL overrides: `http://127.0.0.1:8080/?vr=emulate` forces the emulator, `?vr=off` disables it.
* Both packages are loaded only when emulating (separate lazy chunks), so normal start-up is unchanged.
* While in VR, Meta's DevUI shows a toolbar (top) and a panel per controller (left / right): position, rotation,
  thumbstick, **Trig** (trigger = select), **Grip** (squeeze) and buttons, plus 3D handles to move each controller.
  The toolbar's gamepad icon switches to a play mode with mouse-look and keyboard shortcuts.
* The drone you ride is hidden while you are in VR (its 4x-size rotors would fill the view), and leaving VR
  restores the desktop camera exactly where it was.
* Verified in Chromium with no headset: ENTER VR starts a session, the rig rides drone 0, the right controller's
  squeeze switches to the next drone, EXIT VR restores the desktop view and the panels. Grabbing a building with the
  emulated trigger was not exercised in that test.

## Controls inside XR
| Input | Action |
|-------|--------|
| *Enter VR* button (HUD, left panel) | start the session; the rig snaps to drone 0 and follows it |
| squeeze / grip, **right** controller | next airborne drone |
| squeeze / grip, **left** controller | previous airborne drone |
| trigger (select) pointing at a building | grab it (it follows the controller); release to drop |
| release | `edit_building` is sent with the new x,y (size unchanged, snapped to 1 m). Rejected edits snap back and toast the reason |

## Alternative: the Immersive Web Emulator browser extension (Chrome)
Not needed any more (the emulator is built in, above); kept for testing other WebXR pages. With the extension active,
open the page with `?vr=off` so the built-in emulator stays out of its way.
1. Install **Immersive Web Emulator** (Meta) from the Chrome Web Store (Brave usually works; use Chrome if the tab does not appear).
2. **Sanity check the emulator first** on three.js's own example, https://threejs.org/examples/#webxr_xr_dragging :
   open DevTools (F12) -> the **Immersive Web Emulator** tab -> pick *Meta Quest 3* -> press **Enter VR** on the page.
   If this does not work the browser/extension is the problem, not AeroSwarm.
3. Start AeroSwarm: `scripts\windows\demo.ps1 -NoBrowser`, then open `http://127.0.0.1:8080` in the same Chrome
   (localhost counts as a secure context, which WebXR requires).
4. DevTools -> Immersive Web Emulator -> choose the device, then click **ENTER VR** in the left HUD panel.
5. Ride a drone: in the emulator's controller panel press the right controller's **grip/squeeze** to cycle drones.
   The view should glide with the drone (no jumps; heading follows the flight direction).
6. Grab a building: aim the emulated controller ray at a building, press **trigger** (select), move, release.
   Expect either the building ends up where you dropped it (after a short "settling wind..." period) or a toast
   with the rejection reason and the building snaps back (e.g. dropping onto a depot).
7. Exit with the *EXIT VR* button or the emulator's exit control; the desktop orbit camera must come back.

## Checklist to tick (also in `TESTING_CHECKLIST_WINDOWS.md`)
- [ ] emulator works on `webxr_xr_dragging`
- [ ] *ENTER VR* appears in the AeroSwarm HUD and starts a session
- [ ] rig rides drone 0, smooth, heading follows; grip cycles next/previous
- [ ] grab + move + release a building -> accepted or rejected with a toast
- [ ] exiting VR restores the desktop view

## If something is off
| Symptom | Likely cause / fix |
|---------|-------------------|
| HUD says "VR NOT SUPPORTED" | the built-in emulator did not load (see the browser console: "IWER emulation failed"), or the page was opened with `?vr=off` |
| Emulator tab missing in DevTools | page does not expose `navigator.xr` yet: reload with DevTools open; test on threejs.org first |
| Grabbed building jumps / wrong place | only x,y are used; z of the controller is ignored by design. Check `grabToBuilding` in `viewer/src/editor-logic.js` (unit-tested) |
| Motion feels jerky | tune `tau`/`headingTau` in `viewer/src/rig.js` (`DroneRig`, unit-tested: monotone, no overshoot) |

## Automated checks
`npm test` runs `tests/rig.test.js` (smoothing, shortest-way heading, drone cycling), `tests/editor-logic.test.js`
(grab/transform maths) and `tests/xr-emulator.test.js` (when to emulate: no native VR -> emulate; `?vr=` overrides).
