# Installs shortcuts for Grok Floors Desk (paper-only research desk).
# Run from the project folder:  powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

# 1. Find Python 3.11+
$pyexe = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $pyexe = (& py -3 -c "import sys; print(sys.executable)").Trim()
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $pyexe = (& python -c "import sys; print(sys.executable)").Trim()
}
if (-not $pyexe) { throw "Python 3.11+ not found. Install it from python.org (tick 'Add python.exe to PATH') and run this again." }
$ver = (& $pyexe -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
if ([version]$ver -lt [version]"3.11") { throw "Python $ver found; 3.11 or newer is required." }
$tkOk = $true
try { $null = & $pyexe -c "import tkinter" 2>&1; if ($LASTEXITCODE -ne 0) { $tkOk = $false } } catch { $tkOk = $false }
if (-not $tkOk) { throw "Python's tkinter is missing. Re-run the python.org installer and keep 'tcl/tk and IDLE' ticked." }

$pythonw = Join-Path (Split-Path $pyexe) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $pyexe }

# 2. Optional test dependency (the app itself needs nothing extra)
try { & $pyexe -m pip install --quiet -r (Join-Path $here "requirements.txt") } catch { Write-Warning "pip install failed; the app still runs, tests need pytest." }

# 3. Shortcuts (Start Menu + Desktop) with the app icon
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
    Write-Host "Created $lnk"
}

Write-Host ""
Write-Host "Done. To pin it: open Start, find 'Grok Floors Desk', right-click > Pin to taskbar"
Write-Host "(Windows 11: Start > All apps > right-click 'Grok Floors Desk' > More > Pin to taskbar)."
Start-Process -FilePath $pythonw -ArgumentList "`"$here\desk_app.py`"" -WorkingDirectory $here
