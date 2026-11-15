[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'Start-AnswerAgent.ps1') -Silent
Start-Process -FilePath 'http://127.0.0.1:8768/monitor'
