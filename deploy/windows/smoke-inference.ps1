# deploy/windows/smoke-inference.ps1 - end-to-end liveness check of a running Polder stack
# (Windows variant of tools/smoke-inference.sh).
#
# Verifies, against the addresses in tools/run-all.yaml:
#   1. the inference server (:8005) and the shared embedding server (:8010) answer /health;
#   2. fusion (:8001), rerank (:8004), document-tools (:8007) and the API gateway (:3000)
#      answer /healthz;
#   3. every agent answers a real question (POST /v1/ask) through the inference server within
#      the budget: confluence (:8888), jira (:9999) and filesystem (:7777).
#
# It proves liveness only: it does not judge answer quality and sends no data anywhere but the
# loopback services. The agents need an index; an empty one still answers.
#
# Keep this file pure ASCII: Windows PowerShell 5.1 reads a .ps1 without a BOM as ANSI, and a
# typographic character inside a string can then end the string early and break the script.
#
# Usage (after `python tools/run-all.py` is up):
#   powershell -File deploy\windows\smoke-inference.ps1            # everything
#   powershell -File deploy\windows\smoke-inference.ps1 -Quick     # health checks plus confluence
#
# Exit codes: 0 OK, 1 a health check failed, 3 an agent did not answer within the budget.

[CmdletBinding()]
param(
    [switch]$Quick,
    # With api.tls the gateway speaks HTTPS; pass -ApiBase https://127.0.0.1:3000. The probe then
    # skips certificate verification (curl.exe -k): it is a liveness check on loopback only.
    [string]$ApiBase           = "http://127.0.0.1:3000",
    [string]$InferenceBase     = "http://127.0.0.1:8005",
    [string]$EmbeddingBase     = "http://127.0.0.1:8010",
    [string]$FusionBase        = "http://127.0.0.1:8001",
    [string]$RerankBase        = "http://127.0.0.1:8004",
    [string]$DocumentToolsBase = "http://127.0.0.1:8007",
    [string]$FilesystemBase    = "http://127.0.0.1:7777",
    [string]$ConfluenceBase    = "http://127.0.0.1:8888",
    [string]$JiraBase          = "http://127.0.0.1:9999",
    [int]$AskBudgetSec         = 180
)

$ErrorActionPreference = 'Stop'

$Question = '{"question":"What does this collection describe, in short?"}'

function Info  { param($m) Write-Host "[smoke] $m" }
function Ok    { param($m) Write-Host "[smoke] OK  $m" -ForegroundColor Green }
function Fail  {
    param([int]$Code, [string]$Msg)
    Write-Host "[smoke] FAIL: $Msg" -ForegroundColor Red
    exit $Code
}

function Probe-Health {
    param([string]$Name, [string]$Url)
    Info "checking $Name ($Url)"
    # curl.exe ships with Windows 10 1803+. The .NET stack of Windows PowerShell 5.1 may fail
    # the TLS handshake with Node's modern TLS defaults; curl does not.
    $insecure = @()
    if ($Url -like 'https://127.0.0.1*') { $insecure = @('-k') }
    $httpCode = & curl.exe @insecure -s -o NUL -w "%{http_code}" --max-time 5 $Url
    if ($LASTEXITCODE -ne 0 -or $httpCode -ne '200') {
        Fail 1 "$Name unreachable at $Url (curl exit $LASTEXITCODE, HTTP '$httpCode')"
    }
    Ok $Name
}

# POST /v1/ask answers in the response itself.
function Ask-Agent {
    param([string]$Name, [string]$BaseUrl, [int]$BudgetSec)
    Info "asking $Name (/v1/ask, ${BudgetSec}s budget)"
    try {
        $resp = Invoke-RestMethod -Method Post -Uri "$BaseUrl/v1/ask" `
                  -ContentType 'application/json' -Body $Question -TimeoutSec $BudgetSec
    } catch {
        Fail 3 "$Name /v1/ask did not answer within ${BudgetSec}s - $_"
    }
    if (-not $resp) { Fail 3 "$Name /v1/ask returned an empty response" }
    Ok $Name
}

Probe-Health 'inference'      "$InferenceBase/health"
Probe-Health 'embedding'      "$EmbeddingBase/health"
Probe-Health 'fusion'         "$FusionBase/healthz"
Probe-Health 'rerank'         "$RerankBase/healthz"
Probe-Health 'document-tools' "$DocumentToolsBase/healthz"
Probe-Health 'api'            "$ApiBase/healthz"

Ask-Agent 'confluence-agent' $ConfluenceBase $AskBudgetSec

if ($Quick) {
    Ok '-Quick: done after the health checks and one agent'
    exit 0
}

Ask-Agent 'jira-agent'       $JiraBase       $AskBudgetSec
Ask-Agent 'filesystem-agent' $FilesystemBase $AskBudgetSec

Ok 'all checks passed'
exit 0
