param(
    [ValidateSet('Start','Status','Stop','InstallStartup','RemoveStartup')]
    [string]$Action = 'Start',
    [switch]$Silent,
    [switch]$KeepPaused
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$TaskPython = (Get-Command python.exe -ErrorAction Stop).Source
$TaskStateRoot = Join-Path $PSScriptRoot 'data\private\production'
$TaskStartup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\Answer Agent.lnk'
if ($Action -eq 'InstallStartup') {
    $TaskShortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($TaskStartup)
    $TaskShortcut.TargetPath = (Get-Command powershell.exe).Source
    $TaskShortcut.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $PSCommandPath + '" -Action Start -Silent'
    $TaskShortcut.WorkingDirectory = $PSScriptRoot
    $TaskShortcut.WindowStyle = 7
    $TaskShortcut.Save()
    Write-Output '已配置 Windows 登录后启动 Answer Agent。'
    return
}
if ($Action -eq 'RemoveStartup') {
    if (Test-Path -LiteralPath $TaskStartup) { Remove-Item -LiteralPath $TaskStartup }
    Write-Output '已取消 Windows 登录后自动启动。'
    return
}
if ($Action -eq 'Status') {
    & $TaskPython -X utf8 -B -m tools.answer_agent_ollama status
    if ($LASTEXITCODE -ne 0) { Write-Warning '本地调用模型不可用；下方继续检查原答疑后台。' }
    & $TaskPython -X utf8 -B -m tools.production_control status
    if ($LASTEXITCODE -ne 0) { throw '运行状态检查未通过，请查看上方具体原因。' }
    return
}
if ($Action -eq 'Stop') {
    & $TaskPython -X utf8 -B -m tools.workbench_control light-mode on
    if ($LASTEXITCODE -ne 0) { throw '暂停结果未核实，未强制关闭在途任务。' }
    return
}
# Use the installed Windows client and the original workbench. No WSL runtime.
& $TaskPython -X utf8 -B -m tools.answer_agent_ollama start
if ($LASTEXITCODE -ne 0) { Write-Warning '本地调用模型未就绪；原答疑后台继续启动。调用本地模型时会单独报告错误。' }
& $TaskPython -X utf8 -B -m tools.production_control start-zyb
if ($LASTEXITCODE -ne 0) { throw '本机搜题服务未核实；没有重复启动或上传题图。' }
$TaskArguments = & $TaskPython -X utf8 -B -m tools.production_control server-arguments
if ($LASTEXITCODE -ne 0) { throw '未取得有效启动配置；没有创建另一套后台。' }
$TaskOptions = $TaskArguments | ConvertFrom-Json
if (-not $TaskOptions.existing) {
    New-Item -ItemType Directory -Force -Path $TaskStateRoot | Out-Null
    $TaskLaunch = @('-X','utf8','-B','-m','helpdesk.demo_server') + @($TaskOptions.arguments)
    # Start-Process joins arrays without quoting paths. All supplied paths are
    # local workspace-relative paths with no whitespace or shell metacharacters.
    if ($TaskLaunch | Where-Object { $_ -match '[\s"`$;&|<>]' }) { throw '启动参数需要安全引用，请核对本机配置。' }
    $TaskProcess = Start-Process -FilePath $TaskPython -ArgumentList $TaskLaunch -WorkingDirectory $PSScriptRoot `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $TaskStateRoot 'workbench.log') `
        -RedirectStandardError (Join-Path $TaskStateRoot 'workbench-error.log')
    $TaskReady = $false
    for ($TaskIndex = 0; $TaskIndex -lt 30; $TaskIndex++) {
        if ($TaskProcess.HasExited) { throw '后台退出，请查看 data/private/production/workbench-error.log。' }
        try {
            $TaskState = Invoke-RestMethod 'http://127.0.0.1:8768/api/state' -TimeoutSec 1
            if ($TaskState.application -eq 'wecom-english-helpdesk') { $TaskReady = $true; break }
        } catch {}
        Start-Sleep -Milliseconds 300
    }
    if (-not $TaskReady) { throw '后台就绪状态尚未核实；请勿重复启动。' }
}
if (-not $Silent) { Start-Process 'http://127.0.0.1:8768/' }
if (-not $KeepPaused) {
    & $TaskPython -X utf8 -B -m tools.answer_agent_ollama run start-configured
    if ($LASTEXITCODE -ne 0) { throw '自动闭环尚未启动；请查看上方具体原因，原任务和回执已保留。' }
}
Write-Output 'Answer Agent 工作台：http://127.0.0.1:8768/'
