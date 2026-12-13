# Hidden sign-in worker: one warm Retain HTTP daemon/model for CLI, HTTP, and optional MCP clients.
[CmdletBinding()]
param([string]$Distro = 'Ubuntu', [ValidateRange(1, 65535)][int]$Port = 8765, [switch]$EnableMcp)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\pythonw.exe'
$server = Join-Path $repo 'retain_cli.py'
if (-not (Test-Path -LiteralPath $python)) { throw "Install the virtual environment first: $python" }
$logDirectory = Join-Path $env:LOCALAPPDATA 'project-memory'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logPath = Join-Path $logDirectory 'mcp-autostart.log'
$stdoutPath = Join-Path $logDirectory 'mcp-server.stdout.log'
$stderrPath = Join-Path $logDirectory 'mcp-server.stderr.log'
$env:REDIS_WSL_DISTRO = $Distro
$routes = Join-Path $repo 'memory_routes.local.json'
if (Test-Path -LiteralPath $routes) { $env:MEMORY_ROUTES = $routes }
# This process serves all projects; a user-level override would silently pin all of them.
if ($env:MEMORY_PROJECT) { throw 'Unset MEMORY_PROJECT before starting the shared MCP server.' }
while ($true) {
    foreach ($path in @($logPath, $stdoutPath, $stderrPath)) {
        if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -gt 1MB) {
            Move-Item -LiteralPath $path -Destination "$path.previous" -Force
        }
    }
    $process = $null
    try {
        $mcpFlag = if ($EnableMcp) { ' --mcp' } else { '' }
        Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) Starting Retain daemon on 127.0.0.1:$Port$mcpFlag"
        # pythonw allocates no console, including during restarts. Explicit output handles
        # retain diagnostics; stdin has no pending read (important for scipy on Windows).
        $process = Start-Process -FilePath $python -ArgumentList "-u `"$server`" serve --port $Port --parent-pid $PID$mcpFlag" `
            -WorkingDirectory $repo -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath
        # Retain the handle so Windows PowerShell can read ExitCode after the launcher exits.
        $null = $process.Handle
        $process.WaitForExit()
        Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) MCP exited ($($process.ExitCode)); retrying in 10 seconds"
    } catch {
        Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) $_; retrying in 10 seconds"
    } finally {
        if ($process) {
            if (-not $process.HasExited) { $process.Kill() }
            $process.Dispose()
        }
    }
    Start-Sleep -Seconds 10
}
