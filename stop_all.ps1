# 8001 / 8002 / 8080 서버를 내린다.  -WithDb 를 주면 MySQL 컨테이너도 멈춘다(데이터는 남음).
param([switch]$WithDb)

foreach ($port in 8001, 8002, 8080) {
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        try {
            Stop-Process -Id $c.OwningProcess -Force -ErrorAction Stop
            Write-Host "포트 $port 종료 (PID $($c.OwningProcess))"
        } catch { Write-Warning "포트 $port 종료 실패: $_" }
    }
}

if ($WithDb) {
    Push-Location $PSScriptRoot
    & docker compose stop mysql
    Pop-Location
} else {
    Write-Host "MySQL(jeju-mysql)은 계속 실행 중입니다. 멈추려면: .\stop_all.ps1 -WithDb"
}
