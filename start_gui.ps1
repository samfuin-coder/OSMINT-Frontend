param(
    [switch]$NoBrowser,
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $Py)) {
    throw "Virtuelle Umgebung nicht gefunden unter '$Py'. Bitte zuerst 'python -m venv .venv' und 'pip install -r requirements.txt' ausfuehren."
}

$ArgsList = @((Join-Path $Root "run_server.py"), "--host", "127.0.0.1", "--port", "$Port")
if ($NoBrowser) {
    $ArgsList += "--no-browser"
}

& $Py @ArgsList
