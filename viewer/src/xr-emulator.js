// VR without a headset: Meta's Immersive Web Emulation Runtime (IWER, npm `iwer`, MIT) emulates a Quest 3 inside
// the page, and its DevUI (`@iwer/devui`, MIT) adds on-screen controls for the headset and controllers. Both are
// loaded only when needed (dynamic import -> separate chunk), so normal start-up is unchanged.
//
// When: a real headset / native WebXR runtime that supports 'immersive-vr' is always used as is. Otherwise the
// emulator is installed (forceInstall: Chrome exposes a native navigator.xr even without a headset, and IWER
// would otherwise skip installing). URL override: ?vr=emulate forces the emulator, ?vr=off disables it.

export function emulationWanted(search, nativeSupported) {
  const v = new URLSearchParams(search || '').get('vr');
  if (v === 'off') return false;
  if (v === 'emulate') return true;
  return !nativeSupported;
}

async function nativeVRSupported() {
  try {
    return Boolean(navigator.xr && await navigator.xr.isSessionSupported('immersive-vr'));
  } catch {
    return false;
  }
}

// -> { emulated: bool, native: bool, device?, devui? }. Never throws: on failure VR stays as the browser offers it.
export async function ensureXR({ search = location.search } = {}) {
  const native = await nativeVRSupported();
  if (!emulationWanted(search, native)) return { emulated: false, native };
  try {
    const { XRDevice, metaQuest3 } = await import('iwer');
    const device = new XRDevice(metaQuest3);
    device.installRuntime({ forceInstall: true });
    let devui = null;
    try {
      const { DevUI } = await import('@iwer/devui');
      // installDevUI (not `new DevUI(device)` as the DevUI README shows): it registers the UI with the device,
      // which mounts the control panel during a session and drives its render / session-end hooks
      device.installDevUI(DevUI);
      devui = device.devui;
    } catch (e) {
      console.warn('IWER DevUI failed to load; the emulated headset still works without its controls', e);
    }
    console.info('AeroSwarm: WebXR emulated with Meta IWER (Quest 3)');
    return { emulated: true, native, device, devui };
  } catch (e) {
    console.error('IWER emulation failed to install; VR stays unavailable', e);
    return { emulated: false, native, error: String(e) };
  }
}
