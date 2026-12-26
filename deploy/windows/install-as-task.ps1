<#
.SYNOPSIS
    Register the Polder inference tiers as Windows scheduled tasks.

.DESCRIPTION
    Windows counterpart of deploy/systemd/polder-inference@.service. Registers one
    scheduled task per tier, each running llama-server on loopback:

        Polder-Inference-Strict    127.0.0.1:8005   offline consumers (agents' /ask, fusion)
        Polder-Inference-General   127.0.0.1:8006   consumers that also reach the network

    Each task first has `tools/download-models.py verify --only <model>` run and starts
    llama-server only when the model file matches its SHA256 pin in tools/models.yaml.

    Both tiers need an API key. The script creates it once in runtime\llama-api-key (a later
    run keeps it) and lets only Administrators, SYSTEM, -User and -ConsumerUser read the file.
    The tasks start llama-server through tools/llama-key.py, which starts nothing without the
    key. After running this script, restart the tasks and then Polder.

    By default the tasks start at boot under the given account with the S4U logon type:
    no stored password, no network credentials, and no interactive session. The script
    also adds a Windows Firewall rule that blocks outbound traffic for the llama-server
    binary (loopback traffic is not filtered, so local consumers still connect).

    Prerequisites, from the repository root:
        $env:UV_PYTHON_INSTALL_DIR = "$PWD\runtime\python"
        $env:UV_LINK_MODE = 'copy'
        uv sync --all-packages --managed-python
        uv run python tools/setup-llama.py
        uv run python tools/download-models.py download --only qwen3.5-4b-q4_k_m
    The two variables and --managed-python put Python and copies of the packages in the
    checkout, because -User cannot read what uv keeps in your own profile.

    Review the parameters, then run in an elevated PowerShell:
        powershell -ExecutionPolicy Bypass -File deploy\windows\install-as-task.ps1

.PARAMETER Tier
    strict, general, or both (default).

.PARAMETER User
    Account the tasks run as. Prefer a dedicated local account without
    administrator rights. Default: the current user.

.PARAMETER ConsumerUser
    Account that runs Polder and so may read the API key. Default: the current user. Set it
    when you elevate with another administrator's account.

.PARAMETER RotateKey
    Replace the API key with a new one.

.PARAMETER AtLogOn
    Start at log-on of -User in its interactive session instead of at boot (S4U).

.PARAMETER SkipFirewallRule
    Do not add the outbound block rule for llama-server.

.PARAMETER CacheRam
    Prompt-cache cap in MiB passed to llama-server as --cache-ram. Default: 1024.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\install-as-task.ps1 -Tier strict -User polder
#>

[CmdletBinding()]
param(
    [ValidateSet('strict', 'general', 'both')]
    [string]$Tier = 'both',
    [string]$RepoRoot = '',
    [string]$ModelName = 'qwen3.5-4b-q4_k_m',
    [string]$ModelRel = 'models\Qwen3.5-4B-Q4_K_M.gguf',
    [string]$LlamaServerExe = '',
    [string]$Python = '',
    [string]$User = $env:USERNAME,
    [string]$ConsumerUser = '',
    [switch]$RotateKey,
    [int]$StrictPort = 8005,
    [int]$GeneralPort = 8006,
    [int]$Threads = 4,
    [int]$CtxSize = 8192,
    [int]$NPredict = 2048,
    [ValidateRange(0, 65536)]
    [int]$CacheRam = 1024,
    [switch]$AtLogOn,
    [switch]$SkipFirewallRule
)

# Not a param() default: Windows PowerShell 5.1 can leave $PSScriptRoot empty there.
if (-not $RepoRoot) {
    $here = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
    $RepoRoot = (Resolve-Path (Join-Path $here '..\..')).Path
}

$ErrorActionPreference = 'Stop'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = ([Security.Principal.WindowsPrincipal]$identity
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this script from a PowerShell started as administrator.' }

function Resolve-LlamaServer {
    param([string]$Root)
    $installRoot = Join-Path $Root 'runtime\llama.cpp'
    $activeFile = Join-Path $installRoot 'active.json'
    if (-not (Test-Path $activeFile)) {
        throw "No $activeFile. Run 'uv run python tools/setup-llama.py' first."
    }
    $active = Get-Content -Raw -Path $activeFile | ConvertFrom-Json
    $exe = Join-Path (Join-Path $installRoot $active.dir) $active.server
    if (-not (Test-Path $exe)) {
        throw "llama-server not found at $exe. Re-run tools/setup-llama.py."
    }
    return (Resolve-Path $exe).Path
}

$customServer = [bool]$LlamaServerExe
if (-not $LlamaServerExe) { $LlamaServerExe = Resolve-LlamaServer -Root $RepoRoot }
if (-not $Python) { $Python = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path $Python)) {
    throw "Python not found at $Python. Run 'uv sync --all-packages' first."
}
$Python = (Resolve-Path $Python).Path
$ModelPath = Join-Path $RepoRoot $ModelRel
if (-not (Test-Path $ModelPath)) {
    throw "Model not found: $ModelPath. Run 'uv run python tools/download-models.py download --only $ModelName' first."
}
$KeyTool = Join-Path $RepoRoot 'tools\llama-key.py'

function Register-InferenceTier {
    param([string]$Name, [int]$Port, [string]$Description)

    # llama-key.py has the model verified first; llama-server starts only if it passes.
    # Python itself is the task's action, because ending it ends llama-server.
    # Loopback only: the host is fixed here, not a parameter. --log-disable keeps
    # prompts and answers out of any log. --reasoning off keeps thinking-mode chat
    # templates from emitting <think> blocks; --no-chat-input-special keeps chat-template
    # markup in a message plain text; --cache-ram caps the prompt cache.
    # --no-slots hides prompts in progress, --no-ui serves no web UI, and
    # --no-cors-credentials stops reflecting a web page's Origin with credentials.
    # llama-key.py starts llama-server with the API key in its environment, and starts
    # nothing without a usable key.
    $server = @(
        "`"$LlamaServerExe`"",
        "--model `"$ModelPath`"",
        '--host 127.0.0.1',
        "--port $Port",
        "--ctx-size $CtxSize",
        "--n-predict $NPredict",
        "--threads $Threads",
        "--cache-ram $CacheRam",
        '--log-disable',
        '--jinja',
        '--reasoning off',
        '--no-chat-input-special',
        '--no-slots',
        '--no-ui',
        '--no-cors-credentials'
    ) -join ' '
    $arguments = "`"$KeyTool`" run --verify `"$ModelName`" -- $server"

    $action = New-ScheduledTaskAction -Execute $Python -Argument $arguments -WorkingDirectory $RepoRoot

    if ($AtLogOn) {
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
        $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive
    } else {
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
    }

    # Restart after a crash: up to 5 times, one minute apart (the minimum interval).
    $settings = New-ScheduledTaskSettingsSet `
        -RestartCount 5 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -StartWhenAvailable `
        -DontStopOnIdleEnd `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero)

    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Description $Description -Force | Out-Null
    Write-Host "[install] registered $Name (127.0.0.1:$Port, runs as $User)" -ForegroundColor Green
}

function Resolve-AccountSid {
    param([string]$Account, [string]$Parameter)
    $accountName = $Account -replace '^\.\\', "$env:COMPUTERNAME\"
    $ntAccount = New-Object System.Security.Principal.NTAccount($accountName)
    try {
        return $ntAccount.Translate([System.Security.Principal.SecurityIdentifier]).Value
    } catch {
        throw "Windows does not know the account '$Account'. Pass an existing one with $Parameter."
    }
}

# Whether the access list of a file lets the account read it, or also run it with -Execute.
function Test-AccountCanRead {
    param([string]$Path, [string]$Sid, [switch]$Execute)
    $acl = Get-Acl -LiteralPath $Path
    $sidType = [Security.Principal.SecurityIdentifier]
    # The account and the groups it is in: Everyone, Authenticated Users and Users.
    $sids = @($Sid, 'S-1-1-0', 'S-1-5-11', 'S-1-5-32-545')
    # OWNER RIGHTS stands for the owner of the file.
    if ($acl.GetOwner($sidType).Value -eq $Sid) { $sids += 'S-1-3-4' }
    $needed = [int][Security.AccessControl.FileSystemRights]'Read'
    $denying = [int][Security.AccessControl.FileSystemRights]'ReadData'
    if ($Execute) {
        $needed = [int][Security.AccessControl.FileSystemRights]'ReadAndExecute'
        $denying = [int][Security.AccessControl.FileSystemRights]'ReadData, ExecuteFile'
    }
    $allowed = 0
    foreach ($rule in $acl.GetAccessRules($true, $true, $sidType)) {
        if ($sids -notcontains $rule.IdentityReference.Value) { continue }
        # An inherit-only rule is for the children of a folder, not for this item.
        if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
        if ($rule.AccessControlType -eq 'Allow') {
            $allowed = $allowed -bor [int]$rule.FileSystemRights
        } elseif ([int]$rule.FileSystemRights -band $denying) {
            return $false
        }
    }
    return ($allowed -band $needed) -eq $needed
}

# The key first: a task registered without one would not start. An unknown account stops the
# script here, before anything has changed.
$consumerSid = $identity.User.Value
if ($ConsumerUser) { $consumerSid = Resolve-AccountSid -Account $ConsumerUser -Parameter '-ConsumerUser' }
$taskSid = Resolve-AccountSid -Account $User -Parameter '-User'

# Checked before anything changes: a task cannot start when its account cannot read these.
# By default uv puts Python in the installing account's profile and links the packages to its
# cache there, and those files keep the access list of that profile.
$pythonFiles = @($Python)
$venv = Split-Path -Parent (Split-Path -Parent $Python)
$venvConfig = Join-Path $venv 'pyvenv.cfg'
if (Test-Path -LiteralPath $venvConfig) {
    $homeLine = @(Get-Content -LiteralPath $venvConfig -Encoding UTF8) -match '^home\s*=' |
        Select-Object -First 1
    if ($homeLine) {
        $pythonFiles += Join-Path ($homeLine -replace '^home\s*=\s*', '').TrimEnd() 'python.exe'
    }
    $sitePackages = Join-Path $venv 'Lib\site-packages'
    $pythonFiles += @(Get-ChildItem -LiteralPath $sitePackages -Filter '*.pth' -File |
        ForEach-Object { $_.FullName })
    $yaml = Join-Path $sitePackages 'yaml\__init__.py'
    if (Test-Path -LiteralPath $yaml) { $pythonFiles += $yaml }
}
foreach ($file in $pythonFiles) {
    if (-not (Test-AccountCanRead -Path $file -Sid $taskSid -Execute:($file -like '*.exe'))) {
        throw ("'$User' has no access to $file. Keep the checkout outside your user profile, " +
            'delete .venv, set UV_PYTHON_INSTALL_DIR and UV_LINK_MODE, and run ' +
            "'uv sync --all-packages --managed-python' (docs/deployment.md, section 7). If only a " +
            'group that the account is in has access, give the account itself read access. ' +
            'Nothing was changed.')
    }
}
$otherFiles = @($KeyTool, $ModelPath)
# The script changes no access list of a llama-server that was passed with -LlamaServerExe.
if ($customServer) { $otherFiles += $LlamaServerExe }
foreach ($file in $otherFiles) {
    if (-not (Test-AccountCanRead -Path $file -Sid $taskSid -Execute:($file -like '*.exe'))) {
        throw ("'$User' has no access to $file. Give that account read access to it (read and " +
            'execute for a program). Nothing was changed.')
    }
}

$keyArgs = @($KeyTool, 'create') + @('--reader', $taskSid, '--reader', $consumerSid)
if ($RotateKey) { $keyArgs += '--rotate' }
& $Python @keyArgs
if ($LASTEXITCODE -ne 0) { throw 'The API key of the inference tiers could not be created.' }

# setup-llama.py builds llama.cpp in a temporary folder and moves it into place, so the build
# keeps an access list that leaves other accounts out.
if (-not (Test-AccountCanRead -Path $LlamaServerExe -Sid $taskSid -Execute)) {
    $serverFolder = Split-Path -Parent $LlamaServerExe
    & "$env:SystemRoot\System32\icacls.exe" $serverFolder /grant "*${taskSid}:(OI)(CI)RX" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "'$User' could not be given access to $serverFolder." }
    Write-Host "[install] $User may now read and run llama-server in $serverFolder" -ForegroundColor Green
}

if ($Tier -in @('strict', 'both')) {
    Register-InferenceTier -Name 'Polder-Inference-Strict' -Port $StrictPort `
        -Description "Polder inference, strict tier: llama-server on 127.0.0.1:$StrictPort"
}
if ($Tier -in @('general', 'both')) {
    Register-InferenceTier -Name 'Polder-Inference-General' -Port $GeneralPort `
        -Description "Polder inference, general tier: llama-server on 127.0.0.1:$GeneralPort"
}

if (-not $SkipFirewallRule) {
    $ruleName = 'Polder inference: block outbound'
    Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $ruleName -Direction Outbound -Action Block `
        -Program $LlamaServerExe -Profile Any | Out-Null
    Write-Host "[install] firewall: outbound traffic blocked for $LlamaServerExe" -ForegroundColor Green
}

$hintTask = 'Polder-Inference-Strict'
$hintPort = $StrictPort
if ($Tier -eq 'general') {
    $hintTask = 'Polder-Inference-General'
    $hintPort = $GeneralPort
}
Write-Host "[install] start now:  Start-ScheduledTask -TaskName $hintTask"
Write-Host "[install] health:     Invoke-RestMethod http://127.0.0.1:$hintPort/health  (needs no key)"
Write-Host '[install] already running: restart the tasks (Stop-ScheduledTask, then Start-ScheduledTask),'
Write-Host '[install]             then restart Polder. Until then it sends the old key and gets 401.'
Write-Host "[install] key check:  curl.exe -s -o NUL -w '%{http_code}' http://127.0.0.1:$hintPort/v1/models  (must print 401)"
Write-Host '[install]             200 means that a llama-server from before still has the port: end that llama-server.exe'
Write-Host '[install]             and start the task again.'
Write-Host '[install] after a llama.cpp upgrade, re-run this script: the binary path changes.'
Write-Host '[install] remove:     Get-ScheduledTask Polder-Inference-* | Unregister-ScheduledTask -Confirm:$false'
Write-Host '[install]             and delete runtime\llama-api-key, or run-all keeps using that key.'
