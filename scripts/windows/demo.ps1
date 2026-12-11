<#
.SYNOPSIS  Start the service with the best available tier, time the start-up (< 30 s), run the scripted demo-flow
           checks, then restart the service on a fresh scene, open the viewer, and stop when you press Enter.
.EXAMPLE   .\demo.ps1                       # best tier: fluidx3d if fields exist, else lbmpy (GPU), else synthetic
           .\demo.ps1 -Tier synthetic -Scenario scenarios\block_small.json
           .\demo.ps1 -Scenario scenarios\stress_1k.json -NoCheck      # 1000 drones, straight to the viewer
           .\demo.ps1 -NoBrowser            # checks only (CI / rehearsal), no viewer, no prompt
           .\demo.ps1 -Cpu                  # force the numpy backend (e.g. to show the CPU/GPU difference live)
.NOTES     Ports: an AeroSwarm server left on the port by an earlier run is stopped at start-up, and the server started
           here exits by itself when this window closes (Enter, Ctrl+C or the X button), so the port is always freed.
           The service uses cupy when a CUDA device works (engine/backend.py), else numpy. Measured on an RTX 5070 Ti
           laptop, stress_1k on Tier 2, 600 ticks: cupy median 7.4 ms / p95 13.4 ms per tick, numpy 9.5 / 16.3 ms.
#>
param([string]$Tier = '', [string]$Scenario = 'scenarios\block_small.json', [int]$Port = 8080,
      [switch]$NoBrowser, [switch]$NoCheck, [switch]$Cpu)
. "$PSScriptRoot\_common.ps1"
if ($Cpu) { $env:AEROSWARM_FORCE_CPU = '1'; Info 'backend: numpy (forced with -Cpu)' }
else { Remove-Item Env:\AEROSWARM_FORCE_CPU -ErrorAction SilentlyContinue; Info 'backend: cupy if a CUDA device works, else numpy' }
if (-not $Tier) {
    if (Test-Path 'data\fields\block_small\dir_000\meta.json') { $Tier = 'fluidx3d' }
    else {
        Invoke-Py -c "from engine import backend; raise SystemExit(0 if backend.is_gpu else 1)"
        $Tier = if ($LASTEXITCODE -eq 0) { 'lbmpy' } else { 'synthetic' }
    }
}
Info "tier = $Tier, scenario = $Scenario, python = $Py"
if (-not (Test-Path 'viewer\dist\index.html')) { Fail 'viewer\dist missing: cd viewer; npm ci; npm run build' }

# Free the port: an AeroSwarm server left over from an earlier run (e.g. a demo window closed with the X button
# before this fix, or a crash) is stopped; any other program on the port is named and the demo stops.
function Clear-Port([int]$port) {
    $owners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
                Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($procId in $owners) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        if ($proc.CommandLine -match 'service\.server') {
            Info "stopping an old AeroSwarm server still holding port $port (PID $procId)"
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            try { Wait-Process -Id $procId -Timeout 10 -ErrorAction Stop } catch { }
        } else {
            Fail "port $port is used by another program: $($proc.Name) (PID $procId) - close it or run with -Port 8090"
            Finish 'demo'
        }
    }
    for ($i = 0; $i -lt 20; $i++) {                         # the OS can take a moment to release the socket
        if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 250
    }
    Fail "port $port is still busy after stopping the old server"; Finish 'demo'
}
Clear-Port $Port

$svcLog = Join-Path $ResultsDir 'service.log'

function Start-AeroService([string]$label) {
    # Returns the process if the service answers /api/state within 60 s, else $null. Logs: service[-label].log(.err)
    $log = if ($label) { $svcLog -replace '\.log$', "-$label.log" } else { $svcLog }
    $t0 = Get-Date
    # --parent-pid: the server exits when this PowerShell ends, so closing the window (even with X) frees the port
    $proc = Start-Process -FilePath $Py -ArgumentList @('-m', 'service.server', '--scenario', $Scenario, '--wind', $Tier,
                                                        '--port', $Port, '--parent-pid', $PID) `
            -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru -WindowStyle Hidden
    for ($i = 0; $i -lt 120; $i++) {
        Start-Sleep -Milliseconds 500
        try { $r = Invoke-RestMethod "http://127.0.0.1:$Port/api/state" -TimeoutSec 2; if ($r.hello.type -eq 'hello') { break } } catch { }
        if ($proc.HasExited) { break }
    }
    $script:StartSecs = ((Get-Date) - $t0).TotalSeconds
    if ($proc.HasExited -or $i -ge 120) { Fail "service did not start - see $log and $log.err"; return $null }
    return $proc
}

$p = Start-AeroService ''
if ($p) {
    if ($StartSecs -lt 30) { Pass ("service up in {0:N1} s (< 30 s)" -f $StartSecs) } else { Fail ("service up but took {0:N1} s (> 30 s)" -f $StartSecs) }
}

if ($p -and -not $NoCheck) {
    Invoke-Py tools\demo_check.py --url "ws://127.0.0.1:$Port/ws" 2>&1 | Tee-Object -FilePath (Join-Path $ResultsDir 'demo_check.log')
    if ($LASTEXITCODE -eq 0) { Pass 'scripted demo-flow checks (routing toggle, move/reject building, rotate inflow, metrics)' } else { Fail 'scripted demo-flow check failed - see demo_check.log' }
    if (-not $NoBrowser) {
        # The check moved a building and rotated the wind: restart so the audience sees the original scene.
        Stop-Process -Id $p.Id -Force; $p.WaitForExit()
        $p = Start-AeroService 'live'
        if ($p) { Pass 'service restarted on a fresh scene for the live demo' }
    }
}
if ($p -and -not $NoBrowser) {
    Start-Process "http://127.0.0.1:$Port"
    Info "Viewer open at http://127.0.0.1:$Port . Do the manual items of TESTING_CHECKLIST_WINDOWS.md (FPS, XR, screen recording), then press Enter here to stop."
    [void](Read-Host)
}
if ($p -and -not $p.HasExited) { Stop-Process -Id $p.Id -Force }
Finish 'demo'
