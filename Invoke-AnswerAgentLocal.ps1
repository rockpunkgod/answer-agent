param(
    [ValidateSet('status','collect','resume','connect-groups','start-configured','inspect-send')]
    [string]$Action = 'status',
    [string]$Stage,
    [string]$TaskId
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$TaskPython = (Get-Command python.exe -ErrorAction Stop).Source
& $TaskPython -X utf8 -B -m tools.answer_agent_ollama start
if ($LASTEXITCODE -ne 0) { throw '本地模型未就绪，请查看具体原因。' }
$TaskArguments = @('-X','utf8','-B','-m','tools.answer_agent_ollama','run',$Action)
if ($Stage) { $TaskArguments += @('--stage',$Stage) }
if ($TaskId) { $TaskArguments += @('--task-id',$TaskId) }
$TaskRaw = & $TaskPython @TaskArguments
if ($LASTEXITCODE -ne 0) { Write-Output $TaskRaw; throw '调用未完成；没有自动重试。' }
$TaskResult = $TaskRaw | ConvertFrom-Json
Write-Output ('本地调用模型：' + $TaskResult.model)
Write-Output '所有决策和教学：网页 DeepSeek；固定步骤：原 Answer Agent。'
Write-Output ('原流程状态：' + ($TaskResult.result | ConvertTo-Json -Depth 8 -Compress))
Write-Output ('本次记录：' + $TaskResult.evidence)
