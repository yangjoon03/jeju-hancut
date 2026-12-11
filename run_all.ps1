# =====================================================================
#  제주한컷 — 한 번에 실행
#    3306  MySQL (Docker)          로그인·기록·인기 여행지
#    8001  CLIP 여행지 추천 API     (OpenClip_Jeju-place-recommendation)
#    8002  MODNet 인물 합성 API     (photo_composition\MODNet)
#    8080  웹사이트                 (이 폴더)
#  중지: .\stop_all.ps1   (MySQL까지 내리려면 .\stop_all.ps1 -WithDb)
#  MySQL 접속 정보는 이 폴더의 .env 에서 읽는다.
# =====================================================================

$AppDir    = $PSScriptRoot

# .env 의 값을 읽는다 (이미 설정된 환경변수가 우선). PC마다 다른 경로는 여기에 둔다.
$EnvFile = Join-Path $AppDir ".env"
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content $EnvFile -Encoding UTF8) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$' -and -not $line.TrimStart().StartsWith('#')) {
            $k = $Matches[1]; $v = $Matches[2].Trim().Trim('"').Trim("'")
            if (-not [Environment]::GetEnvironmentVariable($k)) { Set-Item -Path "env:$k" -Value $v }
        }
    }
}
$Parent    = Split-Path $AppDir -Parent
$Python    = if ($env:JEJU_PYTHON) { $env:JEJU_PYTHON } else { "python" }
$ClipDir   = if ($env:CLIP_DIR)    { $env:CLIP_DIR }    else { Join-Path $Parent "OpenClip_Jeju-place-recommendation" }
$ModnetDir = if ($env:MODNET_DIR)  { $env:MODNET_DIR }  else { Join-Path $Parent "photo_composition\MODNet" }

# 로그가 cp949로 깨지지 않게. 오류 원인은 브라우저가 아니라 이 로그로만 나온다.
$env:PYTHONIOENCODING = "utf-8"

if (-not (Get-Command $Python -ErrorAction SilentlyContinue) -and -not (Test-Path $Python)) {
    Write-Error "Python을 찾을 수 없습니다: $Python  (.env 의 JEJU_PYTHON 확인)"; exit 1
}
foreach ($p in @($ClipDir, $ModnetDir)) {
    if (-not (Test-Path $p)) { Write-Error "경로를 찾을 수 없습니다: $p  (.env 의 CLIP_DIR / MODNET_DIR 확인)"; exit 1 }
}
if (-not (Test-Path (Join-Path $AppDir ".env"))) {
    Write-Warning ".env 가 없습니다. MySQL 없이 추천·합성만 동작합니다."
}

# ── MySQL (Docker) ──────────────────────────────────────────────
Write-Host "[0/3] MySQL          : Docker 컨테이너 jeju-mysql" -ForegroundColor Cyan
$dbReady = $false
if (Get-Command docker -ErrorAction SilentlyContinue) {
    & docker info *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "      Docker Desktop 시작 중..." -ForegroundColor DarkGray
        $dd = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
        if (Test-Path $dd) { Start-Process $dd }
        for ($i = 0; $i -lt 45; $i++) {
            Start-Sleep -Seconds 4
            & docker info *> $null
            if ($LASTEXITCODE -eq 0) { break }
        }
    }
    & docker info *> $null
    if ($LASTEXITCODE -eq 0) {
        Push-Location $AppDir
        & docker compose up -d mysql *> $null
        Pop-Location
        for ($i = 0; $i -lt 40; $i++) {
            $h = & docker inspect -f "{{.State.Health.Status}}" jeju-mysql 2>$null
            if ($h -eq "healthy") { $dbReady = $true; break }
            Start-Sleep -Seconds 2
        }
    }
}
if ($dbReady) {
    # 처음 띄운 DB면 테이블이 없다 → 스키마와 관광지 데이터를 넣는다
    $check = & $Python (Join-Path $AppDir "db.py") 2>&1 | Out-String
    if ($check -notmatch "\[ok\]") {
        Write-Host "      처음 실행이라 관광지 데이터를 적재합니다..." -ForegroundColor DarkGray
        & $Python (Join-Path $AppDir "import_csv.py") --schema | Out-Null
    }
    Write-Host "      준비됨" -ForegroundColor Green
} else {
    Write-Host "      MySQL을 띄우지 못했습니다 — 로그인·기록 없이 실행합니다" -ForegroundColor Yellow
}

# ── 모델 API ────────────────────────────────────────────────────
Write-Host "[1/3] CLIP 추천 API  : http://127.0.0.1:8001" -ForegroundColor Cyan
Start-Process -FilePath $Python `
    -ArgumentList "-m", "uvicorn", "server:app", "--app-dir", "$ClipDir\web", "--port", "8001" `
    -WorkingDirectory $ClipDir

Write-Host "[2/3] MODNet 합성 API: http://127.0.0.1:8002" -ForegroundColor Cyan
Start-Process -FilePath $Python `
    -ArgumentList "-m", "uvicorn", "server:app", "--port", "8002" `
    -WorkingDirectory $ModnetDir

Start-Sleep -Seconds 3

# ── 웹사이트 ────────────────────────────────────────────────────
Write-Host "[3/3] 웹사이트       : http://127.0.0.1:8080" -ForegroundColor Green
Start-Process -FilePath $Python -ArgumentList "gateway.py" -WorkingDirectory $AppDir

Start-Sleep -Seconds 3
Start-Process "http://127.0.0.1:8080"
Write-Host ""
Write-Host "브라우저에서 http://127.0.0.1:8080 을 여세요." -ForegroundColor Green
Write-Host "모델은 첫 요청 때 로드되므로 처음 추천·합성은 조금 느릴 수 있습니다."
