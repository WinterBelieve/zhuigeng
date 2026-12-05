# 啟動追庚後端（127.0.0.1:8765）。金鑰從 Windows 使用者環境變數 MERCURY_API_KEY 讀，不寫在這裡。
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
if (-not $env:MERCURY_API_KEY) { $env:MERCURY_API_KEY = [Environment]::GetEnvironmentVariable('MERCURY_API_KEY','User') }
if (-not $env:MERCURY_API_KEY) { Write-Warning '找不到 MERCURY_API_KEY：找重點與 AI 台詞會失敗或改用答案表' }
if (-not $env:HYPERFRAMES_BROWSER_PATH) { $env:HYPERFRAMES_BROWSER_PATH = 'C:\Program Files\Google\Chrome\Application\chrome.exe' }
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
& 'C:\Users\ASUS\AppData\Local\Programs\Python\Python311\python.exe' -u -m server
