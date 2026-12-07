param(
    [string]$GrafanaHome,
    [string]$PrometheusHome,
    [switch]$ReloadTriageExporter,
    [switch]$ReloadGrafana
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Split-Path -Parent $PSScriptRoot)).Path
$runtime = Join-Path $project '.local'
$bundles = Join-Path $runtime 'vendor'

function Find-Bundle([string]$specified, [string]$binary) {
    if ($specified) {
        $directory = (Resolve-Path -LiteralPath $specified).Path
        if (Test-Path -LiteralPath (Join-Path $directory $binary)) { return $directory }
        throw "Cannot find $binary in $directory"
    }
    if (Test-Path -LiteralPath $bundles) {
        foreach ($bundle in Get-ChildItem -LiteralPath $bundles -Directory) {
            if (Test-Path -LiteralPath (Join-Path $bundle.FullName $binary)) { return $bundle.FullName }
        }
    }
    throw "Extract the official $binary bundle into $bundles or supply its home path."
}

function Test-Endpoint([string]$url, [string]$marker) {
    try {
        return (Invoke-WebRequest -UseBasicParsing $url -TimeoutSec 2).Content.Contains($marker)
    } catch { return $false }
}

function Start-Component([string]$name, [string]$exe, [string[]]$arguments, [string]$directory, [string]$url, [string]$marker) {
    if (Test-Endpoint $url $marker) { return }
    $log = Join-Path $runtime "observability-$name"
    $process = Start-Process -FilePath $exe -ArgumentList $arguments -WorkingDirectory $directory -WindowStyle Hidden `
        -RedirectStandardOutput "$log.out.log" -RedirectStandardError "$log.err.log" -PassThru
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        if (Test-Endpoint $url $marker) { return }
        if ($process.HasExited) { break }
        Start-Sleep -Milliseconds 300
    }
    throw "$name failed to become ready. Check $log.err.log and $log.out.log."
}

$grafana = Find-Bundle $GrafanaHome 'bin/grafana.exe'
$prometheus = Find-Bundle $PrometheusHome 'prometheus.exe'
$python = (Resolve-Path (Join-Path $project '.venv/Scripts/python.exe')).Path
$prometheusConfig = Join-Path $PSScriptRoot 'prometheus.yml'
$prometheusData = Join-Path $runtime 'prometheus-data'
$grafanaConfig = Join-Path $PSScriptRoot 'grafana.ini'
$env:GF_PATHS_DATA = Join-Path $runtime 'grafana-data'
$env:GF_PATHS_LOGS = Join-Path $runtime 'grafana-logs'
$env:GF_PATHS_PROVISIONING = Join-Path $PSScriptRoot 'provisioning'
$env:TRIAGE_DASHBOARDS = Join-Path $PSScriptRoot 'dashboards'
New-Item -ItemType Directory -Force -Path $env:GF_PATHS_DATA, $env:GF_PATHS_LOGS | Out-Null
$opsDeskTokenPath = Join-Path $runtime 'grafana-opsdesk-token.dpapi'
if (Test-Path -LiteralPath $opsDeskTokenPath) {
    $opsDeskToken = ConvertTo-SecureString -String (Get-Content -LiteralPath $opsDeskTokenPath -Raw).Trim()
    $env:OPSDESK_LOCAL_WEBHOOK_TOKEN = [System.Net.NetworkCredential]::new('', $opsDeskToken).Password
}

$metricsUrl = 'http://127.0.0.1:9418/metrics'
$flowMarker = '# HELP triage_live_flow_info'
if ($ReloadTriageExporter) {
    $listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 9418 -State Listen -ErrorAction SilentlyContinue
    if ($listener) {
        $exporter = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        if ($exporter.Name -ne 'python.exe' -or $exporter.CommandLine -notmatch '\s-m\s+triage\s+serve(\s|$)' -or
            -not (Test-Endpoint $metricsUrl '# HELP triage_runs_total')) {
            throw 'Port 9418 is not occupied by the local triage metrics process.'
        }
        Stop-Process -Id $exporter.ProcessId
        Wait-Process -Id $exporter.ProcessId -Timeout 5 -ErrorAction SilentlyContinue
    }
} elseif ((Test-Endpoint $metricsUrl '# HELP triage_runs_total') -and -not (Test-Endpoint $metricsUrl $flowMarker)) {
    throw 'The running triage exporter predates live flow metrics. Use -ReloadTriageExporter to start the updated exporter.'
}
Start-Component 'triage' $python @('-m', 'triage', 'serve') $project $metricsUrl $flowMarker
Start-Component 'prometheus' (Join-Path $prometheus 'prometheus.exe') @(
    "--config.file=`"$prometheusConfig`"", "--storage.tsdb.path=`"$prometheusData`"",
    '--storage.tsdb.retention.time=7d', '--web.listen-address=127.0.0.1:9098',
    '--config.auto-reload', '--config.auto-reload-interval=5s'
) $prometheus 'http://127.0.0.1:9098/-/ready' 'Ready'
if ($ReloadGrafana) {
    $listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 3300 -State Listen -ErrorAction SilentlyContinue
    if ($listener) {
        $runningGrafana = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        $expectedGrafana = (Resolve-Path -LiteralPath (Join-Path $grafana 'bin/grafana.exe')).Path
        if ($runningGrafana.ExecutablePath -ne $expectedGrafana -or -not $runningGrafana.CommandLine -or
            $runningGrafana.CommandLine.IndexOf($grafanaConfig, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
            throw 'Port 3300 is occupied by a different Grafana instance.'
        }
        Stop-Process -Id $runningGrafana.ProcessId
        Wait-Process -Id $runningGrafana.ProcessId -Timeout 5 -ErrorAction SilentlyContinue
    }
}
Start-Component 'grafana' (Join-Path $grafana 'bin/grafana.exe') @(
    'server', "--homepath=`"$grafana`"", "--config=`"$grafanaConfig`""
) $grafana 'http://127.0.0.1:3300/api/health' '"database"'

Write-Output 'Grafana: http://127.0.0.1:3300/d/triage-live'
