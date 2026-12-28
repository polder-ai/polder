"""The Windows scripts do not locate themselves in a ``param()`` default.

Windows PowerShell 5.1 can leave ``$PSScriptRoot`` empty while it evaluates the defaults of a
script's ``param()`` block, so ``powershell -File deploy\\windows\\install-as-task.ps1`` died in
``Join-Path`` before it did anything. The scripts resolve such paths after the block instead.
Windows PowerShell 5.1 also reads a script without a byte order mark as ANSI, so such a script
holds ASCII only.

``install-as-task.ps1`` also checks, before it creates the API key, that the task account can read
what the task needs, and gives it access to llama-server. Registering a task of another account
needs the password of that account and the right "Log on as a batch job".

Offline: reads the files in the repository. On Windows, PowerShell also parses them and runs single
parts of that script: the access check on temporary files, the account and password lines, a task
definition that stays in memory, and the registration against a stand-in. No script is started, no
task is registered, and no right is granted.

    uv run pytest tools/tests/test_windows_installers.py -q
"""

from __future__ import annotations

import codecs
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from polder_sdk import runfile

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WINDOWS_DIR = REPO_ROOT / "deploy" / "windows"
SCRIPTS = sorted(WINDOWS_DIR.glob("*.ps1"))
TASK_SCRIPT = WINDOWS_DIR / "install-as-task.ps1"

# Automatic variables that describe the running script.
SELF_LOCATION = ("$PSScriptRoot", "$MyInvocation")


def _param_block(script: str) -> str:
    """The script-level ``param(...)`` block: it opens and closes at the start of a line."""
    block = re.search(r"^param\s*\((.*?)^\)", script, re.M | re.S | re.I)
    assert block, "no script-level param(...) block"
    return block.group(1)


def _function(name: str) -> str:
    """A function of the task script, as written there."""
    script = TASK_SCRIPT.read_text(encoding="utf-8")
    function = re.search(rf"^function {name} \{{.*?^\}}", script, re.M | re.S)
    assert function, f"no {name} in install-as-task.ps1"
    return function.group(0)


def _needs_password_block(containing: str) -> str:
    """The one top-level ``if ($needsPassword)`` block of the task script that holds the text."""
    script = TASK_SCRIPT.read_text(encoding="utf-8")
    blocks = re.findall(r"^if \(\$needsPassword\) \{$.*?^\}$", script, re.M | re.S)
    found = [block for block in blocks if containing in block]
    assert len(found) == 1, f"no single if ($needsPassword) block with {containing}"
    return found[0]


def _batch_right_source() -> str:
    """The statement of the task script that holds the C# source of the grant."""
    script = TASK_SCRIPT.read_text(encoding="utf-8")
    source = re.search(r"^\$batchRightSource = @'$.*?^'@$", script, re.M | re.S)
    assert source, "no $batchRightSource in install-as-task.ps1"
    return source.group(0)


def _run_powershell(tmp_path: Path, *lines: str) -> subprocess.CompletedProcess[str]:
    """Run the lines as a script in Windows PowerShell."""
    check = tmp_path / "check.ps1"
    check.write_text("\n".join(["$ErrorActionPreference = 'Stop'", *lines]), encoding="utf-8-sig")
    powershell = shutil.which("powershell")
    assert powershell
    return subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", check],
        # Windows PowerShell cannot load Get-Acl with the module path of PowerShell 7.
        env={k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
        check=False,
    )


def test_there_are_windows_scripts_to_check():
    assert SCRIPTS


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_param_defaults_do_not_use_the_script_location(path: Path):
    block = _param_block(path.read_text(encoding="utf-8")).lower()

    for variable in SELF_LOCATION:
        assert variable.lower() not in block, f"{path.name} uses {variable} inside param()"


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_a_script_is_pure_ascii_or_has_a_byte_order_mark(path: Path):
    content = path.read_bytes()

    assert content.isascii() or content.startswith(codecs.BOM_UTF8)


def test_the_task_script_checks_access_before_the_key_and_grants_it_before_the_tasks():
    script = TASK_SCRIPT.read_text(encoding="utf-8")

    check = script.index("Test-AccountCanRead -Path $file")
    key = script.index("& $Python @keyArgs")
    grant = script.index('/grant "*${taskSid}:(OI)(CI)RX"')
    assert check < key < grant < script.index("Register-InferenceTier -Name")


def test_the_task_script_asks_the_password_after_the_checks_and_before_it_changes_anything():
    script = TASK_SCRIPT.read_text(encoding="utf-8")

    account = script.index("$taskAccount = (")
    last_check = script.rindex("Test-AccountCanRead -Path $file")
    block = _needs_password_block("Read-Host -AsSecureString")
    start = script.index(block)
    assert account < last_check < start < start + len(block) < script.index("& $Python @keyArgs")
    # A compiler that is blocked stops the script here too, and only a run that needs it compiles.
    assert "Add-Type -TypeDefinition $batchRightSource" in block
    assert script.count("Add-Type -TypeDefinition $batchRightSource") == 1


def test_the_task_script_grants_the_batch_right_only_when_needed_and_after_the_tasks():
    script = TASK_SCRIPT.read_text(encoding="utf-8")

    grant = script.index(_needs_password_block("[PolderBatchRight]::Add($taskSid)"))
    assert script.rindex("Register-InferenceTier -Name") < grant
    assert script.index("New-NetFirewallRule") < grant < script.index("[install] start now:")


def test_the_tiers_are_registered_for_the_checked_account_with_its_password():
    # Continued lines joined, so that each call is one line.
    body = _function("Register-InferenceTier").replace("`\n", "")

    definition = re.search(r"New-InferenceTaskDefinition .*", body)
    registration = re.search(r"Register-TaskDefinition .*", body)
    assert definition
    assert registration
    assert re.search(r"-Account \$taskAccount\b", definition.group(0))
    assert re.search(r"-Account \$taskAccount\b", registration.group(0))
    assert re.search(r"-Password \$taskPassword\b", registration.group(0))


def test_the_task_script_registers_through_com_only():
    script = TASK_SCRIPT.read_text(encoding="utf-8")

    # Not Unregister-ScheduledTask, which the script names in its removal hint.
    assert not re.search(r"(?<![\w-])Register-ScheduledTask\b", script, re.I)
    assert ".RegisterTaskDefinition(" in script


def _icacls(path: Path, *args: str) -> None:
    program = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    done = subprocess.run(
        [str(program), str(path), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows access lists")
def test_the_access_check_of_the_task_script_reads_the_access_list(tmp_path: Path):
    me = runfile.current_user_sid()
    other = "S-1-5-21-1-2-3-1001"
    users = "S-1-5-32-545"

    shared = tmp_path / "shared"
    shared.mkdir()
    _icacls(shared, "/inheritance:r", "/grant:r", f"*{me}:(OI)(CI)F", f"*{users}:(OI)(CI)R")
    inherited, denied = shared / "inherited.py", shared / "denied.py"
    private = tmp_path / "private.py"
    for file in (inherited, denied, private):
        file.write_text("", encoding="utf-8")
    _icacls(denied, "/deny", f"*{users}:(RD)")
    _icacls(private, "/inheritance:r", "/grant:r", f"*{me}:F")
    cases = [
        (inherited, other, "", True),
        (inherited, other, "-Execute", False),
        (denied, other, "", False),
        (private, other, "", False),
        (private, me, "", True),
    ]

    lines = [_function("Test-AccountCanRead")]
    for file, sid, switch, _ in cases:
        quoted = str(file).replace("'", "''")
        lines.append(f"Test-AccountCanRead -Path '{quoted}' -Sid '{sid}' {switch}")
    done = _run_powershell(tmp_path, *lines)

    assert done.stdout.split() == [str(case[-1]) for case in cases], done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
def test_only_another_user_account_needs_a_password(tmp_path: Path):
    me = "S-1-5-21-1-2-3-1001"
    other = "S-1-5-21-1-2-3-1002"
    cases = [
        (me, "", False),
        (other, "", True),
        ("S-1-5-18", "", False),
        ("S-1-5-19", "", False),
        ("S-1-5-20", "", False),
        (other, "-AtLogOn", False),
    ]

    done = _run_powershell(
        tmp_path,
        _function("Test-PasswordNeeded"),
        *(f"Test-PasswordNeeded -Sid '{sid}' -OwnSid '{me}' {switch}" for sid, switch, _ in cases),
    )

    assert done.stdout.split() == [str(case[-1]) for case in cases], done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
def test_without_user_the_tasks_get_the_account_of_the_caller(tmp_path: Path):
    script = TASK_SCRIPT.read_text(encoding="utf-8")
    lines = re.search(
        r"^\$taskSid = .*?\[System\.Security\.Principal\.NTAccount\]\)\.Value$", script, re.M | re.S
    )
    assert lines, "no $taskSid and $taskAccount lines in install-as-task.ps1"
    me = runfile.current_user_sid()
    named = "S-1-5-19"

    # A function has its own $PSBoundParameters, as the script has. A name that is looked up
    # gives another account here, as a local account with the name of a domain account would.
    done = _run_powershell(
        tmp_path,
        "$identity = [Security.Principal.WindowsIdentity]::GetCurrent()",
        f"function Resolve-AccountSid {{ param($Account, $Parameter) '{named}' }}",
        "function Select-Account {",
        "    param([string]$User = $env:USERNAME)",
        lines.group(0),
        "    $taskSid",
        "    $account = New-Object System.Security.Principal.NTAccount($taskAccount)",
        "    $account.Translate([System.Security.Principal.SecurityIdentifier]).Value",
        "}",
        "Select-Account",
        "Select-Account -User 'someone'",
    )

    assert done.stdout.split() == [me, me, named, named], done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize(
    ("given", "outcome"),
    [
        ("$null", "cannot ask for the password of 'HOST\\polder'. Pass it with -UserPassword"),
        ("(New-Object Security.SecureString)", "No password for 'HOST\\polder'"),
        ("(ConvertTo-SecureString 'x' -AsPlainText -Force)", "taken 1"),
    ],
    ids=["cannot ask", "empty", "passed by the caller"],
)
def test_the_password_step_without_a_prompt(tmp_path: Path, given: str, outcome: str):
    # The tests run PowerShell with -NonInteractive, so Read-Host fails here.
    done = _run_powershell(
        tmp_path,
        _batch_right_source(),
        "$needsPassword = $true; $taskAccount = 'HOST\\polder'; $taskPassword = $null",
        f"$UserPassword = {given}",
        "try {",
        _needs_password_block("Read-Host -AsSecureString"),
        '    "taken $($taskPassword.Length)"',
        "} catch { $_.Exception.Message }",
    )

    assert outcome in done.stdout, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
def test_the_batch_right_type_compiles_in_windows_powershell(tmp_path: Path):
    # Compiled only: calling Add would change the rights of an account in an elevated test run.
    done = _run_powershell(
        tmp_path,
        _batch_right_source(),
        "Add-Type -TypeDefinition $batchRightSource",
        "[PolderBatchRight].GetMethod('Add').Name",
    )

    assert done.stdout.split() == ["Add"], done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows Task Scheduler")
@pytest.mark.parametrize(
    ("switch", "logon_type", "trigger"),
    [
        ("", "S4U", {"BootTrigger/Enabled": "true"}),
        (
            "-AtLogOn",
            "InteractiveToken",
            {"LogonTrigger/Enabled": "true", "LogonTrigger/UserId": "HOST\\polder"},
        ),
    ],
    ids=["at boot", "at log-on"],
)
def test_the_task_definition_keeps_the_settings_of_the_tasks(
    tmp_path: Path, switch: str, logon_type: str, trigger: dict[str, str]
):
    done = _run_powershell(
        tmp_path,
        _function("New-InferenceTaskDefinition"),
        "$service = New-Object -ComObject Schedule.Service",
        "$service.Connect()",
        "$action = [pscustomobject]@{ Execute = 'polder\\python.exe'",
        "    Arguments = 'llama-key.py run'; WorkingDirectory = 'polder' }",
        "(New-InferenceTaskDefinition -Service $service -Action $action -Account 'HOST\\polder' `",
        f"    -Description 'Polder test' {switch}).XmlText",
    )
    assert done.returncode == 0, done.stderr

    values: dict[str, str] = {}

    def collect(element: ET.Element, prefix: str) -> None:
        for child in element:
            name = prefix + child.tag.rpartition("}")[2]
            if len(child):
                collect(child, f"{name}/")
            else:
                values[name] = child.text or ""

    # The declaration says UTF-16; the text that arrives here is decoded already.
    collect(ET.fromstring(re.sub(r"<\?xml[^>]*\?>", "", done.stdout).strip()), "")
    settings = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true",
        "StartWhenAvailable": "true",
        "RunOnlyIfNetworkAvailable": "false",
        "IdleSettings/Duration": "PT10M",
        "IdleSettings/WaitTimeout": "PT1H",
        "IdleSettings/StopOnIdleEnd": "false",
        "IdleSettings/RestartOnIdle": "false",
        "AllowStartOnDemand": "true",
        "Enabled": "true",
        "Hidden": "false",
        "RunOnlyIfIdle": "false",
        "DisallowStartOnRemoteAppSession": "false",
        "UseUnifiedSchedulingEngine": "true",
        "WakeToRun": "false",
        "ExecutionTimeLimit": "PT0S",
        "Priority": "7",
        "RestartOnFailure/Interval": "PT1M",
        "RestartOnFailure/Count": "5",
    }
    assert values == {
        "RegistrationInfo/Description": "Polder test",
        **{f"Triggers/{name}": value for name, value in trigger.items()},
        "Principals/Principal/UserId": "HOST\\polder",
        "Principals/Principal/LogonType": logon_type,
        "Principals/Principal/RunLevel": "LeastPrivilege",
        **{f"Settings/{name}": value for name, value in settings.items()},
        "Actions/Exec/Command": "polder\\python.exe",
        "Actions/Exec/Arguments": "llama-key.py run",
        "Actions/Exec/WorkingDirectory": "polder",
    }


# Task Scheduler is replaced by an object that records the call, or fails as Windows would.
_REGISTER = """
$folder = New-Object psobject
$folder | Add-Member -MemberType ScriptMethod -Name RegisterTaskDefinition -Value {
    param($Name, $Definition, $Flags, $Account, $Password, $LogonType)
    $given = if ($null -eq $Password) { 'none' } elseif ($Password -ceq $secret) { 'the secret' }
    Write-Host "$Name|$Flags|$Account|$given|$LogonType"
    if ($failure) { throw (New-Object Runtime.InteropServices.COMException 'refused', $failure) }
}
$definition = [pscustomobject]@{ Principal = [pscustomobject]@{ LogonType = 2 } }
$secure = New-Object Security.SecureString
foreach ($c in $secret.ToCharArray()) { $secure.AppendChar($c) }
"""

_SECRET = "Synthetic-Passw0rd"

# HRESULTs as the signed numbers .NET holds: ERROR_LOGON_FAILURE and E_ACCESSDENIED.
_LOGON_FAILURE = 0x8007052E - 2**32
_ACCESS_DENIED = 0x80070005 - 2**32


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize(("argument", "given"), [("$secure", "the secret"), ("$null", "none")])
def test_the_task_is_registered_with_the_password_and_replaces_one_of_that_name(
    tmp_path: Path, argument: str, given: str
):
    done = _run_powershell(
        tmp_path,
        _function("Register-TaskDefinition"),
        f"$secret = '{_SECRET}'; $failure = 0",
        _REGISTER,
        "Register-TaskDefinition -Folder $folder -Name 'Task' -Definition $definition `",
        f"    -Account 'HOST\\polder' -Password {argument}",
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [f"Task|6|HOST\\polder|{given}|2"]


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize(
    ("argument", "failure", "message"),
    [
        ("$secure", _LOGON_FAILURE, "The password of 'HOST\\polder' is wrong"),
        ("$secure", _ACCESS_DENIED, "refused"),
        ("$null", _LOGON_FAILURE, "refused"),
    ],
    ids=["wrong password", "other failure", "logon failure without a password"],
)
def test_a_failed_registration_says_why_without_the_password(
    tmp_path: Path, argument: str, failure: int, message: str
):
    done = _run_powershell(
        tmp_path,
        _function("Register-TaskDefinition"),
        f"$secret = '{_SECRET}'; $failure = {failure}",
        _REGISTER,
        "try {",
        "    Register-TaskDefinition -Folder $folder -Name 'Task' -Definition $definition `",
        f"        -Account 'HOST\\polder' -Password {argument}",
        "} catch { $_.Exception.Message }",
    )

    assert done.returncode == 0, done.stderr
    assert message in done.stdout
    assert ("Run this script again" in done.stdout) == message.startswith("The password")
    assert _SECRET not in done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_windows_powershell_parses_the_script(path: Path):
    powershell = shutil.which("powershell")
    assert powershell
    quoted = str(path).replace("'", "''")
    command = (
        "$errors = $null; [void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{quoted}', [ref]$null, [ref]$errors); $errors | ForEach-Object {{ $_.ToString() }}; "
        "exit $errors.Count"
    )
    done = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
