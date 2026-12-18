# Remove the llama.cpp binaries install_llamacpp.ps1 put in <Dir>\bin and
# take that folder off the user PATH. Models are never touched.
param([string]$Dir = (Join-Path $env:USERPROFILE 'llama.cpp'))
$ErrorActionPreference = 'Stop'
$bin = Join-Path $Dir 'bin'
Get-CimInstance Win32_Process -Filter "Name='llama-server.exe'" |
    Where-Object { "$($_.ExecutablePath)".StartsWith($bin, [StringComparison]::OrdinalIgnoreCase) } |
    ForEach-Object { Write-Output "stopping llama-server pid $($_.ProcessId)"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
if (Test-Path $bin) { Remove-Item -Recurse -Force $bin; Write-Output "removed $bin" }
Remove-Item -Force (Join-Path $Dir '.llama_cpp_version') -ErrorAction SilentlyContinue
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$parts = @($userPath -split ';' | Where-Object { $_ -and $_ -ne $bin })
[Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User')
Write-Output 'llama.cpp removed'
