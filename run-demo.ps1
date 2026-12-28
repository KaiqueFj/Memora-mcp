param([switch]$Codex)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Create the virtual environment and install requirements.txt first.'
}
$env:PYTHONDONTWRITEBYTECODE = '1'
Push-Location $root
try {
    & $python -B -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw 'Unit tests failed' }
    & $python -B tests\smoke_mcp.py
    if ($LASTEXITCODE -ne 0) { throw 'MCP smoke test failed' }
    if ($Codex) {
        $cmd = $python.Replace('\','/')
        $server = (Join-Path $root 'server.py').Replace('\','/')
        $vault = (Join-Path $root 'demo-vault').Replace('\','/')
        $demoArgs = @(
            'exec','--ephemeral','--no-read-memories','--no-subagents',
            '--web-search','disabled','--sandbox','read-only','--effort','low',
            '-c',"mcp_servers.second_brain_demo.command='$cmd'",
            '-c',"mcp_servers.second_brain_demo.args=['$server']",
            '-c',"mcp_servers.second_brain_demo.env.BRAIN_VAULT='$vault'",
            '-c','mcp_servers.second_brain_demo.startup_timeout_sec=90',
            '-c','mcp_servers.second_brain_demo.required=true',
            '-c','features.mcp_lazy_stdio_startup=false',
            'Only use the synthetic Obsidian demo MCP search_notes and read_note tools. Discover their actual tool names. Find the fictional regression identifier and what should happen when a stale booking confirmation arrives, with its source path. Do not use other data sources, shell commands or edits. If the tools are unavailable say so.'
        )
        '' | codex @demoArgs
        if ($LASTEXITCODE -ne 0) { throw 'Codex demo failed to complete' }
    }
} finally { Pop-Location }
