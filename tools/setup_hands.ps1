$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $projectRoot
try {
    & .\.venv\Scripts\python.exe -m venv .venv-hands
    if ($LASTEXITCODE -ne 0) { throw 'Optional hand environment creation failed.' }
    & .\.venv-hands\Scripts\python.exe -m pip install -r requirements-hands.txt
    if ($LASTEXITCODE -ne 0) { throw 'Optional hand dependencies failed.' }
    & .\.venv-hands\Scripts\python.exe -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'Optional hand dependency check failed.' }
    $modelFolder = Join-Path $projectRoot 'models'
    $modelPath = Join-Path $modelFolder 'hand_landmarker.task'
    # Pinned version + SHA-256 enforced by the app (core/runtime_paths.py).
    # Never track the mutable float16/latest alias unverified.
    $expectedHash = 'fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1'
    $modelOk = (Test-Path -LiteralPath $modelPath) -and
        ((Get-FileHash -LiteralPath $modelPath -Algorithm SHA256).Hash.ToLower() -eq $expectedHash)
    if (-not $modelOk) {
        New-Item -ItemType Directory -Force -Path $modelFolder | Out-Null
        $tmpPath = "$modelPath.tmp"
        Invoke-WebRequest -Uri 'https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task' -OutFile $tmpPath
        if ((Get-FileHash -LiteralPath $tmpPath -Algorithm SHA256).Hash.ToLower() -ne $expectedHash) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
            throw 'Hand model failed SHA-256 verification; refusing to install it.'
        }
        Move-Item -LiteralPath $tmpPath -Destination $modelPath -Force
    }
} finally { Pop-Location }
