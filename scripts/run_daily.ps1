param(
    # open: 장 시작 직후 세션(기본, KST 22:30 트리거)
    # close: 장 마감 전 세션(KST 04:30 트리거, 화~토) -- config.yaml schedule.close_session
    [ValidateSet("open", "close")][string]$Session = "open"
)

Set-Location (Split-Path -Parent $PSScriptRoot)
New-Item -ItemType Directory -Force -Path "logs" | Out-Null

# 분석 시작은 한국시간 22:30 고정 (스케줄러 트리거). 매매는 orchestrator 가
# config.yaml schedule.trade_time_et(09:31 ET = EST 23:31 / EDT 22:31 KST)까지 기다렸다가 실행하고,
# 분석이 그 시각을 넘겨 끝나면(EDT 기간) 분석 직후 바로 매매한다.
# close 세션은 KST 04:30 트리거 -> close_session.trade_time_et(14:45 ET = EST 04:45 / EDT 03:45 KST)까지 대기.
# 트리거는 KST 고정이라 DST 자동 조정 없음: 서머타임(EDT) 땐 close 트리거를 KST 03:30 으로 당겨야 한다.

# 로그 로테이션: 날짜별 파일로 남기고, 30일보다 오래된 로그는 삭제
$suffix = if ($Session -eq "close") { "-close" } else { "" }
$logFile = "logs\run-$(Get-Date -Format 'yyyy-MM-dd')$suffix.log"
Get-ChildItem -Path "logs" -Filter "run-*.log" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force

# run_analysis.py/decision_mapping.py 는 이미지에 구워져 있으므로(docker/Dockerfile)
# 매 실행 전 빌드해 최신 스크립트를 반영한다 (변경 없으면 캐시로 수 초).
# config.yaml analysis.source: api 일 때만 필요 -- file 모드(기본)는 도커를 쓰지 않는다.
if ($Session -eq "open" -and (Get-Content "config.yaml" -Raw) -match '(?m)^analysis:\s*\r?\n\s+source:\s*api\b') {
    docker compose build -q *>> $logFile
}

& ".\venv\Scripts\python.exe" "-m" "orchestrator.main" "--session" $Session *>> $logFile
