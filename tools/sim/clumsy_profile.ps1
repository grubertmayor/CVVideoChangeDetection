# Bad-link profiles with Clumsy (Windows, https://jagt.github.io/clumsy/), S7 N0. Run as Administrator.
#
#   powershell -ExecutionPolicy Bypass -File tools\sim\clumsy_profile.ps1 -LinkProfile field-starlink
#   powershell -ExecutionPolicy Bypass -File tools\sim\clumsy_profile.ps1 -LinkProfile lte-bad -Filter "udp.SrcPort == 8000 or udp.SrcPort == 8001"
#   powershell -ExecutionPolicy Bypass -File tools\sim\clumsy_profile.ps1 -LinkProfile relay-tcp-like -Clumsy C:\tools\clumsy\clumsy.exe
#
# Clumsy has no schedule, so this script restarts it with new values on time (a restart costs ~0.1 s in which
# nothing is impaired): loss phases, outages (100 % drop) and delay spikes as in tools/link_impairment.py
# PROFILES. Clumsy's lag is one value for both directions (RTT = 2 x lag for traffic it sees both ways).
# The exact, reproducible reference is the Python proxy (pixi run rtsp_impair_proxy); this script is for a
# real camera or robot on this PC. Path MTU: Clumsy cannot; see docs/robot_sim.md ("Small path MTU").
param(
    [ValidateSet('field-starlink', 'lte-bad', 'relay-tcp-like')]
    [string]$LinkProfile = 'field-starlink',
    [string]$Filter = 'outbound or inbound',
    [string]$Clumsy = 'clumsy.exe',
    [int]$Seconds = 0,
    [int]$Seed = 1
)

$rng = New-Object System.Random($Seed)
function Uniform([double]$a, [double]$b) { return $a + ($b - $a) * $rng.NextDouble() }

# profile: lag ms (one way), lag jitter ms (Clumsy has none: approximated by a lag step every phase),
# loss phases (percent, min s, max s), outages every (min, max) s for (min, max) s, spikes every s for len s
$profiles = @{
    'field-starlink' = @{ Lag = 65; Jitter = 75; Phases = @(@(5, 20, 40), @(18, 20, 40));
                          OutEvery = @(60, 120); OutLen = @(0.7, 1.7); SpikeEvery = 15; SpikeLen = 0.5; Spike = @(100, 300) }
    'lte-bad'        = @{ Lag = 110; Jitter = 90; Phases = @(@(1, 10, 20), @(8, 3, 8));
                          OutEvery = @(30, 60); OutLen = @(0.5, 3.0); SpikeEvery = 20; SpikeLen = 1.0; Spike = @(200, 600) }
    'relay-tcp-like' = @{ Lag = 60; Jitter = 20; Phases = @(@(0, 30, 30));
                          OutEvery = @(0, 0); OutLen = @(0, 0); SpikeEvery = 8; SpikeLen = 1.0; Spike = @(300, 1500) }
}
$p = $profiles[$LinkProfile]

function Start-Clumsy([int]$lag, [double]$drop) {
    # Start-Process joins the list with spaces and quotes nothing: the filter has spaces, quote it here
    $cargs = @('--filter', ('"{0}"' -f $Filter), '--lag', 'on', '--lag-inbound', 'on', '--lag-outbound', 'on', '--lag-time', $lag)
    if ($drop -gt 0) { $cargs += @('--drop', 'on', '--drop-inbound', 'on', '--drop-outbound', 'on', '--drop-chance', $drop) }
    return Start-Process -FilePath $Clumsy -ArgumentList $cargs -PassThru -WindowStyle Minimized
}

$start = Get-Date
$phase = 0
$nextOutage = if ($p.OutEvery[1] -gt 0) { Uniform $p.OutEvery[0] $p.OutEvery[1] } else { [double]::PositiveInfinity }
$nextSpike = Uniform 0 ($p.SpikeEvery - $p.SpikeLen)
Write-Host "clumsy_profile: $LinkProfile, filter '$Filter' (Ctrl+C stops)"
try {
    while ($true) {
        $ph = $p.Phases[$phase % $p.Phases.Count]
        $phaseEnd = ((Get-Date) - $start).TotalSeconds + (Uniform $ph[1] $ph[2])
        $lag = [int]($p.Lag + (Uniform (-$p.Jitter) $p.Jitter) / 2)
        $proc = Start-Clumsy ([Math]::Max(0, $lag)) $ph[0]
        Write-Host ("{0,7:N1} s  loss {1} %  lag {2} ms" -f ((Get-Date) - $start).TotalSeconds, $ph[0], $lag)
        while (((Get-Date) - $start).TotalSeconds -lt $phaseEnd) {
            $t = ((Get-Date) - $start).TotalSeconds
            if ($Seconds -gt 0 -and $t -ge $Seconds) { throw 'done' }
            if ($t -ge $nextOutage) {
                Stop-Process -Id $proc.Id -ErrorAction SilentlyContinue
                $len = Uniform $p.OutLen[0] $p.OutLen[1]
                $cut = Start-Clumsy $lag 100
                Write-Host ("{0,7:N1} s  outage {1:N1} s" -f $t, $len)
                Start-Sleep -Milliseconds ([int]($len * 1000))
                Stop-Process -Id $cut.Id -ErrorAction SilentlyContinue
                $proc = Start-Clumsy $lag $ph[0]
                $nextOutage = $t + $len + (Uniform $p.OutEvery[0] $p.OutEvery[1])
            }
            elseif ($t -ge $nextSpike) {
                Stop-Process -Id $proc.Id -ErrorAction SilentlyContinue
                $extra = [int](Uniform $p.Spike[0] $p.Spike[1])
                $spike = Start-Clumsy ($lag + $extra) $ph[0]
                Write-Host ("{0,7:N1} s  spike +{1} ms" -f $t, $extra)
                Start-Sleep -Milliseconds ([int]($p.SpikeLen * 1000))
                Stop-Process -Id $spike.Id -ErrorAction SilentlyContinue
                $proc = Start-Clumsy $lag $ph[0]
                $window = [Math]::Floor($t / $p.SpikeEvery) + 1
                $nextSpike = $window * $p.SpikeEvery + (Uniform 0 ($p.SpikeEvery - $p.SpikeLen))
            }
            else { Start-Sleep -Milliseconds 100 }
        }
        Stop-Process -Id $proc.Id -ErrorAction SilentlyContinue
        $phase++
    }
}
catch { if ($_.ToString() -ne 'done') { Write-Host "clumsy_profile: $_" } }
finally { Get-Process clumsy -ErrorAction SilentlyContinue | Stop-Process -ErrorAction SilentlyContinue }
