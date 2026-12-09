Set-Location "E:\MyProject"
New-Item -ItemType Directory -Force -Path "logs" | Out-Null

# 분석 시작은 한국시간 22:30 고정 (스케줄러 트리거). 매매는 orchestrator 가
# config.yaml schedule.trade_time_et(09:31 ET = EST 23:31 / EDT 22:31 KST)까지 기다렸다가 실행하고,
# 분석이 그 시각을 넘겨 끝나면(EDT 기간) 분석 직후 바로 매매한다.

# 로그 로테이션: 날짜별 파일로 남기고, 30일보다 오래된 로그는 삭제
$logFile = "logs\run-$(Get-Date -Format 'yyyy-MM-dd').log"
Get-ChildItem -Path "logs" -Filter "run-*.log" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force

# run_analysis.py/decision_mapping.py 는 이미지에 구워져 있으므로(docker/Dockerfile)
# 매 실행 전 빌드해 최신 스크립트를 반영한다 (변경 없으면 캐시로 수 초).
# config.yaml analysis.source: api 일 때만 필요 -- file 모드(기본)는 도커를 쓰지 않는다.
if ((Get-Content "config.yaml" -Raw) -match '(?m)^analysis:\s*\r?\n\s+source:\s*api\b') {
    docker compose build -q *>> $logFile
}

& ".\venv\Scripts\python.exe" "-m" "orchestrator.main" *>> $logFile
