<#
.SYNOPSIS
    경력직 채용공고 무인 자동 수집(run_crawl.bat)을 Windows 작업 스케줄러에 등록/해제합니다.
    관리자 권한 없이 현재 로그인한 사용자 계정 권한으로 매일 지정 시각(기본 08:30)에 실행됩니다.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\register_scheduler.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\register_scheduler.ps1 -Time "08:30" -TaskName "RecruitDailyCrawl"
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\register_scheduler.ps1 -Unregister
#>
param(
    [string]$TaskName = "RecruitDailyCrawl",
    [string]$Time = "08:30",
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$CrawlBat = Join-Path $ScriptDir "run_crawl.bat"

if ($Unregister) {
    Write-Host "[안내] 작업 스케줄러에서 '$TaskName' 작업을 제거합니다..." -ForegroundColor Yellow
    schtasks.exe /Delete /TN $TaskName /F
    if ($LASTEXITCODE -eq 0) {
        Write-Host "[완료] '$TaskName' 작업이 삭제되었습니다." -ForegroundColor Green
    } else {
        Write-Error "작업 삭제에 실패했습니다 (ExitCode=$LASTEXITCODE)."
    }
    exit $LASTEXITCODE
}

if (-not (Test-Path $CrawlBat)) {
    Write-Error "run_crawl.bat 파일을 찾을 수 없습니다: $CrawlBat"
    exit 1
}

# 로그 폴더 사전 생성
$LogsDir = Join-Path $ScriptDir "logs"
if (-not (Test-Path $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir | Out-Null
}

# 콘솔 창 최소화/숨김 실행을 위해 cmd.exe /c 경유 호출 (관리자 권한 불필요)
$TaskCommand = "cmd.exe /c `"`"$CrawlBat`"`""

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Windows 작업 스케줄러 자동 수집 등록" -ForegroundColor Cyan
Write-Host " - 작업 이름 : $TaskName"
Write-Host " - 실행 주기 : 매일 $Time"
Write-Host " - 실행 파일 : $CrawlBat"
Write-Host " - 실행 권한 : 현재 사용자 ($env:USERNAME)"
Write-Host "============================================================" -ForegroundColor Cyan

schtasks.exe /Create /SC DAILY /ST $Time /TN $TaskName /TR $TaskCommand /F

if ($LASTEXITCODE -ne 0) {
    Write-Error "작업 스케줄러 등록 실패 (ExitCode=$LASTEXITCODE)."
    exit $LASTEXITCODE
}

Write-Host "`n[완료] 작업 스케줄러 등록이 완료되었습니다. 등록 상태 확인:" -ForegroundColor Green
schtasks.exe /Query /TN $TaskName /FO LIST
Write-Host "`n[팁] 즉시 테스트 실행: schtasks /Run /TN `"$TaskName`"" -ForegroundColor Gray
Write-Host "[팁] 스케줄 삭제     : powershell -ExecutionPolicy Bypass -File .\register_scheduler.ps1 -Unregister" -ForegroundColor Gray
