$ErrorActionPreference = "Stop"

$required = @(
    "CLINICAL_AI_EXTERNAL_API_TOKEN",
    "CLINICAL_AI_EXTERNAL_ALLOWED_QUESTION_HMACS",
    "CLINICAL_AI_EXTERNAL_NEO4J_URI",
    "CLINICAL_AI_EXTERNAL_NEO4J_USER",
    "CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD",
    "CLINICAL_AI_EXTERNAL_NEO4J_DATABASE",
    "CLINICAL_AI_OPENROUTER_KEY"
)

$missing = @($required | Where-Object { [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($_, "Process")) })
if ($missing.Count -gt 0) {
    throw "Missing required process environment variables: $($missing -join ', ')"
}
if ($env:CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED -ne "true") {
    throw "The dedicated Neo4j read-only principal has not been confirmed."
}

$pythonPath = $env:CLINICAL_AI_PYTHON
if ([string]::IsNullOrWhiteSpace($pythonPath)) {
    $pythonPath = (Get-Command python -ErrorAction Stop).Source
}
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw "Configured Python executable was not found."
}

Set-Location -LiteralPath $PSScriptRoot
& $pythonPath (Join-Path $PSScriptRoot "external_query_api.py")
exit $LASTEXITCODE
