# 啟動 BreezyVoice 常駐語音程式（127.0.0.1:8766）。模型只載入一次，demo 期間一直開著。
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:BREEZYVOICE_DIR = 'C:\hostenv\breezyvoice\BreezyVoice'
$env:BREEZYVOICE_MODEL_DIR = 'C:\hostenv\models\BreezyVoice'
$env:BREEZYVOICE_SHIMS_DIR = 'C:\hostenv\breezyvoice\shims'
# 參考錄音：BreezyVoice 官方範例語者（AGENTS.md 第 3 節）
$env:BREEZYVOICE_REF_AUDIO = 'C:\hostenv\breezyvoice\BreezyVoice\data\example.wav'
$env:BREEZYVOICE_REF_TEXT = '在密碼學中，加密是將明文資訊改變為難以讀取的密文內容，使之不可讀的方法。只有擁有解密方法的對象,經由解密過程才能將密文還原為正常可讀的內容。'
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
& 'C:\hostenv\venv\breezyvoice\Scripts\python.exe' -u -m stages.voice --serve
