$ErrorActionPreference = "Stop"

$projectRoot = $PSScriptRoot
$demoDbPath = Join-Path $projectRoot "demo.db"
$demoVectorDir = Join-Path $projectRoot "data/vector_db_demo"
$mainScript = Join-Path $projectRoot "src/main.py"

$envOverrides = @{
    "DB_TYPE"               = "sqlite"
    "DB_NAME"               = $demoDbPath
    "RAG_PERSIST_DIRECTORY" = $demoVectorDir
    "OLLAMA_MODEL"          = if ($env:OLLAMA_MODEL) { $env:OLLAMA_MODEL } else { "sqlcoder:7b" }
}

$savedEnv = @{}
foreach ($key in $envOverrides.Keys) {
    $savedEnv[$key] = [System.Environment]::GetEnvironmentVariable($key, "Process")
    [System.Environment]::SetEnvironmentVariable($key, $envOverrides[$key], "Process")
}

Write-Host "Starting SQL RAG Demo Application..."
Write-Host "Database: $demoDbPath"
Write-Host "Type: sqlite"
Write-Host "Vector DB: $demoVectorDir"
Write-Host "Model: $($envOverrides['OLLAMA_MODEL'])"
Write-Host "----------------------------------------"

Push-Location $projectRoot
try {
    python $mainScript
}
finally {
    Pop-Location
    foreach ($key in $savedEnv.Keys) {
        [System.Environment]::SetEnvironmentVariable($key, $savedEnv[$key], "Process")
    }
}
