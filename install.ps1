# Creates Start Menu + Desktop shortcuts for Grok Floors Desk. Called by install.bat.
param([Parameter(Mandatory = $true)][string]$PythonExe)
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

# Files from a downloaded ZIP can be marked as "from the internet"; clear that.
Get-ChildItem -Path $here -Recurse -File | Unblock-File -ErrorAction SilentlyContinue

$pythonw = Join-Path (Split-Path $PythonExe) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $PythonExe }

try { & $PythonExe -m pip install --quiet --disable-pip-version-check -r (Join-Path $here "requirements.txt") 2>&1 | Out-Null }
catch { Write-Output "pip install skipped (only needed for tests)" }

$shell = New-Object -ComObject WScript.Shell
$targets = @(
    (Join-Path ([Environment]::GetFolderPath("Programs")) "Grok Floors Desk.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Grok Floors Desk.lnk")
)
foreach ($lnk in $targets) {
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = $pythonw
    $s.Arguments = "`"$here\desk_app.py`""
    $s.WorkingDirectory = $here
    $s.IconLocation = "$here\assets\icon.ico,0"
    $s.Description = "Four-floor paper research desk (paper only)"
    $s.Save()
    Write-Output "Created $lnk"
}
exit 0
