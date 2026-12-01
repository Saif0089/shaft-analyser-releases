# trace.ps1 <out> <ready> <stop>: every process started on this computer while it runs (release CI scenarios, Windows).
# Win32_ProcessStartTrace: the kernel's process-start events, for every process however short-lived (an administrator's
# trace, as the runners run). <ready> is written once the trace is on; once <stop> exists it waits 3 s for the last
# events and writes one line per process started to <out>, in the order they started: "<pid>\t<parent pid>\t<name>".
param([Parameter(Mandatory = $true)][string]$Out, [Parameter(Mandatory = $true)][string]$Ready,
      [Parameter(Mandatory = $true)][string]$Stop)
$ErrorActionPreference = 'Stop'
Register-CimIndicationEvent -ClassName Win32_ProcessStartTrace -SourceIdentifier ShaftTrace | Out-Null
[IO.File]::WriteAllText($Ready, "on`n")
while (-not (Test-Path -LiteralPath $Stop)) { Start-Sleep -Milliseconds 200 }
Start-Sleep -Seconds 3
$lines = @(Get-Event -SourceIdentifier ShaftTrace -ErrorAction SilentlyContinue | ForEach-Object {
  $e = $_.SourceEventArgs.NewEvent
  "{0}`t{1}`t{2}" -f $e.ProcessID, $e.ParentProcessID, $e.ProcessName
})
Unregister-Event -SourceIdentifier ShaftTrace
[IO.File]::WriteAllLines($Out, [string[]]$lines)
Write-Host ("trace: {0} processes started" -f $lines.Count)
