# Shared Windows ports for setup, launch, status and frontend builds.
$portConfig = Join-Path (Split-Path $PSScriptRoot -Parent) 'config\windows-ports.json'
$ports = @{ backend = 9000; frontend = 3000 }
if (Test-Path -LiteralPath $portConfig) {
    $configuredPorts = Get-Content -Raw -LiteralPath $portConfig | ConvertFrom-Json
    if ($configuredPorts -isnot [pscustomobject]) { throw "$portConfig must contain a JSON object" }
    foreach ($componentName in 'backend', 'frontend') {
        if ($configuredPorts.PSObject.Properties.Name -contains $componentName) {
            $value = $configuredPorts.$componentName
            if (($value -isnot [int] -and $value -isnot [long]) -or $value -lt 1 -or $value -gt 65535) {
                throw "$portConfig ports must be integers between 1 and 65535"
            }
            $ports[$componentName] = [int]$value
        }
    }
}
if ($ports.backend -eq $ports.frontend) { throw "$portConfig backend and frontend ports must differ" }
