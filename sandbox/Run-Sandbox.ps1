<#
.SYNOPSIS
    Runs a scenario of the add-on in real NVDA inside a Windows Sandbox that stays open between runs.

.DESCRIPTION
    Adapted from the TikTok Live Reader add-on's sandbox\Run-Sandbox.ps1. The first run starts
    Windows Sandbox minimized without taking the focus, with SandboxAgent.ps1 as its logon command;
    later runs reuse it. What is staged is the built package, unpacked, so a run exercises exactly
    what would be published - with the simulated household behind it, because the sandbox's network
    is behind its own virtual switch and cannot reach the speakers on the house network.

    Nothing is ever heard. The agent mutes every sound device of the sandbox before each run and again
    every 2 seconds while it lasts; the host mutes the sandbox's sessions in its own mixer as the sandbox
    starts and every second while a run is waited for (Set-SandboxHostSilent from the shared module's
    Sandbox.psm1, BST Radio's, after JAWS was heard from its sandbox on 11 December 2026 although the
    devices inside had been muted). host-audio.txt and audio-sounding.txt in a run's results say what was
    found unmuted.

.PARAMETER Scenario
    A scenario of driver.py: smoke, pagekeys, alarms, settings, norooms, groups, products, library or media.

.PARAMETER Nvda
    NVDA versions to run on; each needs artifacts\sandbox\nvda\nvda_<version>.exe.

.PARAMETER Household
    "default" (the household the host tests use), "empty" (no speakers, for norooms), "media" (for media) or
    "products" (one of every kind of Sonos product, for products).

.PARAMETER SpeechLog
    BST Radio's speechLog.py, the shared NVDA synthesizer for the tests: silence as long as the
    text would take to say, and in NVDA's log each utterance cut off before its end. Without it
    NVDA speaks with its silent synthesizer, which can never show a cut.

.PARAMETER Stop
    Close the sandbox. Do this when finished: BST Radio and TikTok Live Reader use it too.

.EXAMPLE
    .\sandbox\Run-Sandbox.ps1
    .\sandbox\Run-Sandbox.ps1 -Scenario alarms -Nvda 2026.3.3
    .\sandbox\Run-Sandbox.ps1 -Scenario norooms -Household empty
    .\sandbox\Run-Sandbox.ps1 -Scenario products -Household products
    .\sandbox\Run-Sandbox.ps1 -Scenario media -Household media
    .\sandbox\Run-Sandbox.ps1 -Stop
#>
[CmdletBinding()]
param(
    [ValidateSet("smoke", "pagekeys", "alarms", "settings", "norooms", "groups", "products", "library", "media")]
    [string]$Scenario = "smoke",
    [string[]]$Nvda = @("2026.3.3"),
    [ValidateSet("default", "empty", "products", "media")]
    [string]$Household = "default",
    [string]$Python = ".tools\python313\python.exe",
    [string]$SpeechLog = "",
    [switch]$Stop,
    [int]$TimeoutMinutes = 10
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$stage = Join-Path $repo "artifacts\sandbox"
$runs = Join-Path $repo "artifacts\sandbox-runs"
$heartbeat = Join-Path $runs "heartbeat.txt"
$sandboxExe = Join-Path $env:windir "System32\WindowsSandbox.exe"
$sharedScripts = Join-Path (Split-Path -Parent $repo) "BST Radio\Windows\shared\scripts"

function Test-AgentAlive {
    if (-not (Get-Process -Name "vmmemWindowsSandbox" -ErrorAction SilentlyContinue)) { return $false }
    if (-not (Test-Path $heartbeat)) { return $false }
    return ((Get-Date) - (Get-Item $heartbeat).LastWriteTime).TotalSeconds -lt 20
}

if ($Stop) {
    Get-Process -Name "WindowsSandboxRemoteSession", "WindowsSandboxClient" -ErrorAction SilentlyContinue | Stop-Process -Force
    Write-Host "Windows Sandbox closed."
    return
}

if (-not (Test-Path $sandboxExe)) { throw "Windows Sandbox is not turned on (Windows Features)." }
$hostAudio = Join-Path $sharedScripts "Sandbox.psm1"
if (-not (Test-Path $hostAudio)) { throw "No Sandbox.psm1 at ${hostAudio}; the sandbox is not run without the host's mute." }
Import-Module $hostAudio -Function Set-SandboxHostSilent -Force -DisableNameChecking
New-Item -ItemType Directory -Force -Path $stage, $runs | Out-Null

# ---- Stage ------------------------------------------------------------------------

# Build and unpack the package, so what runs in NVDA is what would be published.
$interpreter = Join-Path $repo $Python
if (-not (Test-Path $interpreter)) { $interpreter = $Python }
$built = & $interpreter (Join-Path $repo "tools\build.py")
if ($LASTEXITCODE -ne 0) { throw "Building the add-on failed." }
$package = ($built | Select-Object -Last 1).Trim()
if (-not (Test-Path $package)) { throw "The build reported $package, which is not there." }

$addon = Join-Path $stage "addon"
if (Test-Path $addon) { Remove-Item $addon -Recurse -Force }
# Expand-Archive insists on a .zip name, and the package is a .nvda-addon.
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path $package), $addon)
Write-Host "Staged $(Split-Path -Leaf $package)."

$driver = Join-Path $stage "driver"
New-Item -ItemType Directory -Force -Path $driver | Out-Null
Copy-Item (Join-Path $PSScriptRoot "driver.py"), (Join-Path $PSScriptRoot "household.py") $driver -Force
Copy-Item (Join-Path $repo "tools\harness\sonos.py") $driver -Force
Copy-Item (Join-Path $PSScriptRoot "SandboxAgent.ps1") $stage -Force

if (-not $SpeechLog) {
    $SpeechLog = Join-Path $sharedScripts "nvda\speechLog.py"
}
if (-not (Test-Path $SpeechLog)) { throw "No speechLog.py at $SpeechLog; pass -SpeechLog." }
$synth = Join-Path $stage "nvda-synth"
New-Item -ItemType Directory -Force -Path $synth | Out-Null
Copy-Item $SpeechLog $synth -Force

if (-not (Test-Path (Join-Path $stage "python313\python.exe"))) {
    $portable = Join-Path $repo ".tools\python313"
    if (-not (Test-Path (Join-Path $portable "python.exe"))) {
        throw "No portable Python in .tools\python313 to stage for the driver."
    }
    Copy-Item $portable (Join-Path $stage "python313") -Recurse
}
foreach ($version in $Nvda) {
    if (-not (Test-Path (Join-Path $stage "nvda\nvda_$version.exe"))) {
        throw "No installer for NVDA $version in $stage\nvda."
    }
}

# ---- Start the sandbox once ----------------------------------------------------------

if (-not (Test-AgentAlive)) {
    if (Get-Process -Name "vmmemWindowsSandbox" -ErrorAction SilentlyContinue) {
        throw "A Windows Sandbox without this agent is running (BST Radio's or TikTok Live Reader's?). Close it first."
    }

    Remove-Item $heartbeat -Force -ErrorAction SilentlyContinue
    $configuration = @"
<Configuration>
  <VGpu>Disable</VGpu>
  <Networking>Enable</Networking>
  <ClipboardRedirection>Disable</ClipboardRedirection>
  <AudioInput>Disable</AudioInput>
  <VideoInput>Disable</VideoInput>
  <MemoryInMB>4096</MemoryInMB>
  <MappedFolders>
    <MappedFolder>
      <HostFolder>$stage</HostFolder>
      <SandboxFolder>C:\Stage</SandboxFolder>
      <ReadOnly>true</ReadOnly>
    </MappedFolder>
    <MappedFolder>
      <HostFolder>$runs</HostFolder>
      <SandboxFolder>C:\Runs</SandboxFolder>
      <ReadOnly>false</ReadOnly>
    </MappedFolder>
  </MappedFolders>
  <LogonCommand>
    <Command>powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\Stage\SandboxAgent.ps1</Command>
  </LogonCommand>
</Configuration>
"@
    $configurationPath = Join-Path $stage "SonosController.wsb"
    Set-Content -Path $configurationPath -Value $configuration -Encoding UTF8

    Add-Type -Namespace SonosSandbox -Name Native -MemberDefinition @"
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool ShowWindowAsync(System.IntPtr window, int command);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool IsIconic(System.IntPtr window);
"@

    function Hide-SandboxWindow {
        foreach ($session in Get-Process -Name "WindowsSandboxRemoteSession", "WindowsSandboxClient" -ErrorAction SilentlyContinue) {
            $window = $session.MainWindowHandle
            if ($window -ne [IntPtr]::Zero -and -not [SonosSandbox.Native]::IsIconic($window)) {
                # 7 is SW_SHOWMINNOACTIVE: minimized, and the focus stays where it was.
                [SonosSandbox.Native]::ShowWindowAsync($window, 7) | Out-Null
            }
        }
    }

    Write-Host "Starting Windows Sandbox (minimized; it stays open for later runs)..."
    Start-Process -FilePath $sandboxExe -ArgumentList "`"$configurationPath`""
    $deadline = (Get-Date).AddMinutes(4)
    while (-not (Test-AgentAlive)) {
        if ((Get-Date) -gt $deadline) { throw "The sandbox agent did not start." }
        Hide-SandboxWindow
        $null = Set-SandboxHostSilent
        Start-Sleep -Milliseconds 300
    }
    for ($i = 0; $i -lt 20; $i++) {
        Hide-SandboxWindow
        $null = Set-SandboxHostSilent
        Start-Sleep -Milliseconds 300
    }
}
$null = Set-SandboxHostSilent

# ---- Run, one NVDA version after the other ----------------------------------------------

# Only the latest call's results are kept.
Get-ChildItem $runs -Directory | Remove-Item -Recurse -Force
$failed = 0
foreach ($version in $Nvda) {
    $id = (Get-Date -Format "yyyyMMdd-HHmmss") + "-$version"
    $temporary = Join-Path $runs "request.tmp"
    Set-Content -Path $temporary -Value @($id, $version, $Scenario, $Household) -Encoding Ascii
    Move-Item $temporary (Join-Path $runs "request.txt") -Force

    $results = Join-Path $runs $id
    $done = Join-Path $results "done.txt"
    $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
    Write-Host "NVDA $version, scenario $Scenario, household $Household ($id)..."
    # The sandbox's sessions in the host's mixer, muted every second; any found unmuted is noted,
    # "active" when it was playing then.
    $unmuted = New-Object System.Collections.Generic.List[string]
    while (-not (Test-Path $done)) {
        if ((Get-Date) -gt $deadline) { Write-Warning "Timed out. Partial results: $results"; $failed++; break }
        foreach ($line in ((Set-SandboxHostSilent) -split "`r?`n")) {
            if ($line -match "was muted False|not muted") { $unmuted.Add("$(Get-Date -Format HH:mm:ss) $line") }
        }
        Start-Sleep -Seconds 1
    }
    if (Test-Path $results) {
        $found = if ($unmuted.Count -gt 0) { @("Found unmuted in the host's mixer and muted:") + $unmuted }
            else { "Nothing of the sandbox was found unmuted in the host's mixer." }
        Set-Content -Path (Join-Path $results "host-audio.txt") -Value $found
        if ($unmuted.Count -gt 0) { Write-Warning "The sandbox's sound was found unmuted on the host: $results\host-audio.txt" }
    }
    if (-not (Test-Path $done)) { continue }

    $code = [int]((Get-Content $done -Raw).Trim())
    if ($code -ne 0) { $failed++ }
    $summary = Join-Path $results "results.txt"
    if (Test-Path $summary) { Get-Content $summary -Encoding UTF8 | Write-Host }
    else { Get-Content (Join-Path $results "console.txt"), (Join-Path $results "console.err.txt") -ErrorAction SilentlyContinue | Write-Host }
    Write-Host ""
}

Write-Host "Results: $runs"
exit $failed
