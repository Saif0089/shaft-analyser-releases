# trace.ps1 <out> <ready> <stop>: every process started on this computer while it runs (release CI scenarios, Windows).
# Win32_ProcessStartTrace: the kernel's process-start events, for every process however short-lived (an administrator's
# trace, as the runners run). <ready> is written once the trace is on; once <stop> exists it waits 3 s for the last
# events and writes one line per process started to <out>, in the order they started: "<pid>\t<parent pid>\t<name>".
# A PowerShell, pwsh, rundll32 or script host gets two more fields, read as it starts: its parent (its command line, so
# a service's svchost names the service) and its own command line (to say who started it, and why, when it is not a
# launcher).
param([Parameter(Mandatory = $true)][string]$Out, [Parameter(Mandatory = $true)][string]$Ready,
      [Parameter(Mandatory = $true)][string]$Stop)
$ErrorActionPreference = 'Stop'
Register-CimIndicationEvent -ClassName Win32_ProcessStartTrace -SourceIdentifier ShaftTrace | Out-Null
[IO.File]::WriteAllText($Ready, "on`n")
$rows = New-Object System.Collections.Generic.List[string]
function Read-Started {
  foreach ($e in @(Get-Event -SourceIdentifier ShaftTrace -ErrorAction SilentlyContinue)) {
    $n = $e.SourceEventArgs.NewEvent
    $more = ""
    if ($n.ProcessName -match '^(powershell|pwsh|rundll32|wscript|cscript|mshta)\.exe$') {
      $parent = ""; $line = ""
      try { $line = (Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $n.ProcessID) -ErrorAction Stop).CommandLine } catch { }
      try {
        $p = Get-CimInstance Win32_Process -Filter ("ProcessId = {0}" -f $n.ParentProcessID) -ErrorAction Stop
        $parent = if ($p.CommandLine) { $p.CommandLine } else { $p.Name }
      } catch { }
      $more = "`t{0}`t{1}" -f ("$parent" -replace "[`t`r`n]", " "), ("$line" -replace "[`t`r`n]", " ")
    }
    $rows.Add(("{0}`t{1}`t{2}{3}" -f $n.ProcessID, $n.ParentProcessID, $n.ProcessName, $more))
    Remove-Event -EventIdentifier $e.EventIdentifier
  }
}
while (-not (Test-Path -LiteralPath $Stop)) { Read-Started; Start-Sleep -Milliseconds 200 }
Start-Sleep -Seconds 3
Read-Started
Unregister-Event -SourceIdentifier ShaftTrace
[IO.File]::WriteAllLines($Out, [string[]]$rows)
Write-Host ("trace: {0} processes started" -f $rows.Count)
