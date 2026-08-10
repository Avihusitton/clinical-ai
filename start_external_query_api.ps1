$ErrorActionPreference = "Stop"

$required = @(
    "CLINICAL_AI_EXTERNAL_API_TOKEN",
    "CLINICAL_AI_EXTERNAL_ALLOWED_QUESTION_HMACS",
    "CLINICAL_AI_EXTERNAL_NEO4J_URI",
    "CLINICAL_AI_EXTERNAL_NEO4J_USER",
    "CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD",
    "CLINICAL_AI_EXTERNAL_NEO4J_DATABASE",
    "CLINICAL_AI_OPENROUTER_KEY",
    "CLINICAL_AI_MODEL",
    "CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED",
    "CLINICAL_AI_PYTHON"
)

# Scheduled tasks and newly opened shells do not always inherit recently saved
# user variables. Copy only the allowlisted runtime settings into this process;
# never print their values or persist them in project files.
foreach ($name in $required) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name, "Process"))) {
        $userValue = [Environment]::GetEnvironmentVariable($name, "User")
        if (-not [string]::IsNullOrWhiteSpace($userValue)) {
            [Environment]::SetEnvironmentVariable($name, $userValue, "Process")
        }
    }
}

$missing = @($required | Where-Object { [string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($_, "Process")) })
if ($missing.Count -gt 0) {
    throw "Missing required process environment variables: $($missing -join ', ')"
}
if ($env:CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED -ne "true") {
    throw "The dedicated Neo4j read-only principal has not been confirmed."
}
if ($env:CLINICAL_AI_MODEL -ne "deepseek/deepseek-v4-pro") {
    throw "The external API must start with the approved DeepSeek V4 Pro model."
}

$pythonPath = $env:CLINICAL_AI_PYTHON
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw "Configured Python executable was not found."
}

Set-Location -LiteralPath $PSScriptRoot
& $pythonPath (Join-Path $PSScriptRoot "external_query_api.py")
exit $LASTEXITCODE
