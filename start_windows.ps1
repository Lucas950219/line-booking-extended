$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = "1"

Write-Host "=== LINE 餐廳訂位延伸系統（Windows 啟動腳本） ===" -ForegroundColor Cyan

# 1. 尋找 Python 3.11+
$pythonCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $pythonCmd = @("py", "-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $pythonCmd = @("python")
} else {
    Write-Error "找不到 Python，請先安裝 Python 3.11 以上版本：https://www.python.org/downloads/"
}

# 2. 建立虛擬環境並安裝套件
$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "[1/3] 建立 Python 虛擬環境 .venv..." -ForegroundColor Yellow
    if ($pythonCmd.Length -eq 2) {
        & $pythonCmd[0] $pythonCmd[1] -m venv .venv
    } else {
        & $pythonCmd[0] -m venv .venv
    }
}

Write-Host "[2/3] 檢查並安裝相依套件..." -ForegroundColor Yellow
& $venvPython -m pip install --quiet -r requirements.txt

# 3. 檢查 .env
$envFile = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path -LiteralPath $envFile)) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot ".env.example") -Destination $envFile
    Write-Host ""
    Write-Host "[提醒] 已自動建立 .env 檔案！" -ForegroundColor Yellow
    Write-Host "       請用記事本或 VS Code 打開 .env，填入：" -ForegroundColor Yellow
    Write-Host "       - LINE_CHANNEL_SECRET" -ForegroundColor Yellow
    Write-Host "       - LINE_CHANNEL_ACCESS_TOKEN" -ForegroundColor Yellow
    Write-Host "       （填完後若要讓 LINE Webhook 生效，請重新啟動本腳本）" -ForegroundColor Yellow
    Write-Host ""
}

Write-Host "[3/3] 啟動訂位服務與網頁看板..." -ForegroundColor Green
Write-Host "  • 訂位網頁看板：http://127.0.0.1:8000/dashboard/" -ForegroundColor Green
Write-Host "  • 若要連 LINE，請另開一個 PowerShell 執行：" -ForegroundColor Cyan
Write-Host "      ngrok http 8000" -ForegroundColor White
Write-Host "    並將 https://<你的ngrok網址>/webhook 貼到 LINE Developers Console" -ForegroundColor Cyan
Write-Host ""

& $venvPython -X utf8 bot.py serve --port 8000
