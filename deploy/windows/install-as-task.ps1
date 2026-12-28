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
    no stored password, no network credentials, and no interactive session. When -User is an
    account other than the one that runs the script, Windows registers such a task only with
    the password of that account, and runs it only when the account has the right "Log on as a
    batch job": the script asks for the password on each run (Windows does not store it, so
    keep it) and gives the account that right. The script also adds a Windows Firewall rule
    that blocks outbound traffic for the llama-server binary (loopback traffic is not
    filtered, so local consumers still connect).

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

.PARAMETER UserPassword
    Password of -User as a SecureString, for a script that calls this one. Without it the
    script asks when it needs the password: on each run without -AtLogOn for an account other
    than the one that runs the script. It is used to register the tasks and is not stored.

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
    [switch]$SkipFirewallRule,
    [securestring]$UserPassword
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

# A task as Task Scheduler's COM interface describes it; nothing is registered here.
function New-InferenceTaskDefinition {
    param($Service, $Action, [string]$Account, [string]$Description, [switch]$AtLogOn)

    $task = $Service.NewTask(0)
    $task.RegistrationInfo.Description = $Description

    # Logon type 3 is the interactive token, 2 is S4U. Run level 0 is limited.
    $task.Principal.UserId = $Account
    $task.Principal.LogonType = if ($AtLogOn) { 3 } else { 2 }
    $task.Principal.RunLevel = 0

    # Trigger type 9 is log-on, 8 is boot.
    if ($AtLogOn) {
        $task.Triggers.Create(9).UserId = $Account
    } else {
        [void]$task.Triggers.Create(8)
    }

    $exec = $task.Actions.Create(0)
    $exec.Path = $Action.Execute
    $exec.Arguments = $Action.Arguments
    $exec.WorkingDirectory = $Action.WorkingDirectory

    $settings = $task.Settings
    # Windows 7 compatibility and its scheduling engine, as the ScheduledTasks cmdlets set them.
    $settings.Compatibility = 3
    $settings.UseUnifiedSchedulingEngine = $true
    # Restart after a crash: up to 5 times, one minute apart (the minimum interval).
    $settings.RestartCount = 5
    $settings.RestartInterval = 'PT1M'
    $settings.StartWhenAvailable = $true
    $settings.IdleSettings.StopOnIdleEnd = $false
    $settings.DisallowStartIfOnBatteries = $false
    $settings.StopIfGoingOnBatteries = $false
    # 2: ignore a new start while the task runs.
    $settings.MultipleInstances = 2
    $settings.ExecutionTimeLimit = 'PT0S'

    return $task
}

# Creates the task or replaces the one with that name (flag 6). The COM interface takes the
# password of another account and still registers an S4U task.
function Register-TaskDefinition {
    param($Folder, [string]$Name, $Definition, [string]$Account, [securestring]$Password)

    # The password is plain text only for this call. It goes into no message.
    $bstr = [IntPtr]::Zero
    $plain = $null
    try {
        if ($Password) {
            $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Password)
            $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
        }
        [void]$Folder.RegisterTaskDefinition(
            $Name, $Definition, 6, $Account, $plain, $Definition.Principal.LogonType)
    } catch {
        # ERROR_LOGON_FAILURE
        if ($Password -and $_.Exception.GetBaseException().HResult -eq 0x8007052E) {
            throw ("The password of '$Account' is wrong, so $Name was not registered. " +
                'Run this script again; that is safe.')
        }
        throw
    } finally {
        $plain = $null
        if ($bstr -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        }
    }
}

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

    $definition = New-InferenceTaskDefinition -Service $service -Action $action `
        -Account $taskAccount -Description $Description -AtLogOn:$AtLogOn
    Register-TaskDefinition -Folder $service.GetFolder('\') -Name $Name -Definition $definition `
        -Account $taskAccount -Password $taskPassword
    Write-Host "[install] registered $Name (127.0.0.1:$Port, runs as $taskAccount)" `
        -ForegroundColor Green
}

# Task Scheduler registers an S4U task of another account only with its password. SYSTEM, LOCAL
# SERVICE and NETWORK SERVICE have none, and a task that starts at log-on needs none.
function Test-PasswordNeeded {
    param([string]$Sid, [string]$OwnSid, [switch]$AtLogOn)
    return -not $AtLogOn -and $Sid -ne $OwnSid -and
        @('S-1-5-18', 'S-1-5-19', 'S-1-5-20') -notcontains $Sid
}

# Adds the right "Log on as a batch job" to an account and leaves all other rights as they are.
# Registering a task does not grant it, and without it an S4U task of the account never runs.
$batchRightSource = @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

public static class PolderBatchRight
{
    [StructLayout(LayoutKind.Sequential)]
    struct ObjectAttributes
    {
        public int Length;
        public IntPtr RootDirectory, ObjectName;
        public int Attributes;
        public IntPtr SecurityDescriptor, SecurityQualityOfService;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct UnicodeString
    {
        public ushort Length, MaximumLength;
        public IntPtr Buffer;
    }

    [DllImport("advapi32.dll")]
    static extern int LsaOpenPolicy(
        IntPtr system, ref ObjectAttributes attributes, int access, out IntPtr policy);

    [DllImport("advapi32.dll")]
    static extern int LsaAddAccountRights(
        IntPtr policy, byte[] sid, UnicodeString[] rights, int count);

    [DllImport("advapi32.dll")]
    static extern int LsaClose(IntPtr policy);

    [DllImport("advapi32.dll")]
    static extern int LsaNtStatusToWinError(int status);

    public static void Add(string sid)
    {
        var account = new SecurityIdentifier(sid);
        var bytes = new byte[account.BinaryLength];
        account.GetBinaryForm(bytes, 0);

        var attributes = new ObjectAttributes();
        attributes.Length = Marshal.SizeOf(typeof(ObjectAttributes));
        IntPtr policy;
        // POLICY_CREATE_ACCOUNT and POLICY_LOOKUP_NAMES
        Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x10 | 0x800, out policy));

        const string name = "SeBatchLogonRight";
        var right = new UnicodeString();
        right.Buffer = Marshal.StringToHGlobalUni(name);
        right.Length = (ushort)(name.Length * 2);
        right.MaximumLength = (ushort)(right.Length + 2);
        try
        {
            Check(LsaAddAccountRights(policy, bytes, new[] { right }, 1));
        }
        finally
        {
            Marshal.FreeHGlobal(right.Buffer);
            LsaClose(policy);
        }
    }

    static void Check(int status)
    {
        if (status != 0) throw new Win32Exception(LsaNtStatusToWinError(status));
    }
}
'@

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
# Without -User it is the caller's own SID: Windows can resolve a bare user name to a local
# account that has the name of a domain account.
$taskSid = $identity.User.Value
if ($PSBoundParameters.ContainsKey('User')) {
    $taskSid = Resolve-AccountSid -Account $User -Parameter '-User'
}
# DOMAIN\name, also when -User was given as '.\name' or a bare name.
$taskAccount = (New-Object System.Security.Principal.SecurityIdentifier($taskSid)).Translate(
    [System.Security.Principal.NTAccount]).Value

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

# Asked after the checks, so that a refusal costs no typing, and before anything changes.
$needsPassword = Test-PasswordNeeded -Sid $taskSid -OwnSid $identity.User.Value -AtLogOn:$AtLogOn
$taskPassword = $null
if ($needsPassword) {
    # Compiled now, so that a blocked compiler stops the script before anything changes.
    Add-Type -TypeDefinition $batchRightSource
    if (-not $UserPassword) {
        try {
            $UserPassword = Read-Host -AsSecureString "Password of '$taskAccount' (not stored)"
        } catch {
            throw ("This PowerShell cannot ask for the password of '$taskAccount'. Pass it with " +
                '-UserPassword. Nothing was changed.')
        }
    }
    if ($UserPassword.Length -eq 0) {
        throw "No password for '$taskAccount'. Nothing was changed."
    }
    $taskPassword = $UserPassword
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

$service = New-Object -ComObject Schedule.Service
$service.Connect()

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

# Last: registering does not need the right, Windows has checked the password by now, and a
# registration that fails leaves no right behind.
if ($needsPassword) {
    try {
        [PolderBatchRight]::Add($taskSid)
    } catch {
        throw ("The tasks are registered, but will not run without the right 'Log on as a batch " +
            "job', and '$taskAccount' could not be given it: " +
            "$($_.Exception.GetBaseException().Message) Running this script again is safe.")
    }
    Write-Host "[install] $taskAccount has the right to run as a batch job" -ForegroundColor Green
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
if ($needsPassword) {
    Write-Host ("[install]             and take the right 'Log on as a batch job' away from " +
        "$taskAccount in secpol.msc.")
}
