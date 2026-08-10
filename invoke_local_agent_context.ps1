[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$entrypoint = Join-Path $projectRoot 'local_agent_context.py'
$requiredVariables = @(
    'CLINICAL_AI_EXTERNAL_NEO4J_URI',
    'CLINICAL_AI_EXTERNAL_NEO4J_USER',
    'CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD',
    'CLINICAL_AI_EXTERNAL_NEO4J_DATABASE',
    'CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED'
)

foreach ($name in $requiredVariables) {
    $value = [Environment]::GetEnvironmentVariable($name, 'User')
    if ([string]::IsNullOrWhiteSpace($value)) {
        [Console]::Out.WriteLine('{"status":"blocked","code":"configuration_missing"}')
        exit 2
    }
    [Environment]::SetEnvironmentVariable($name, $value, 'Process')
}

$PythonPath = [Environment]::GetEnvironmentVariable('CLINICAL_AI_PYTHON', 'User')
if ([string]::IsNullOrWhiteSpace($PythonPath) -or -not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    [Console]::Out.WriteLine('{"status":"blocked","code":"python_missing"}')
    exit 2
}

$payload = [Console]::In.ReadToEnd()
if ([Text.Encoding]::UTF8.GetByteCount($payload) -gt 102400) {
    [Console]::Out.WriteLine('{"status":"blocked","code":"request_too_large"}')
    exit 2
}

$previousOutputEncoding = $OutputEncoding
try {
    $OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $payload | & $PythonPath $entrypoint
    exit $LASTEXITCODE
}
finally {
    $OutputEncoding = $previousOutputEncoding
}
