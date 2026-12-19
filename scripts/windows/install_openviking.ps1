# Install or update OpenViking (Hermes long-term memory) on Windows -- the
# install_openviking.sh equivalent, minus the service manager.
#   install_openviking.ps1 [-OvHome <path>] [-ProfileId <id>] [-EmbedApiBase <url>]
#                          [-VlmApiBase <url>] [-VlmModel <name>] [-LocalEmbed] [-DryRun]
#
# Two differences from the Linux script are deliberate (docs/windows-port-scope.md):
#
#   * No Windows service. openviking ships a win_amd64 wheel, so the package
#     installs; who RUNS it is the Manager's choice, not this script's: the card's
#     'Run with Manager' mode starts the server (and the embedder, if any) as the
#     Manager's own children -- supervised, restarted if they die, stopped when the
#     Manager closes. The Manager itself already starts at logon through its
#     scheduled task, so memory comes back with it.
#   * Embedding is STATED, not defaulted: -EmbedApiBase points at any
#     OpenAI-compatible embeddings endpoint (this machine or another one), and
#     -LocalEmbed builds one here. Local embedding needs llama-cpp-python, which
#     publishes no Windows wheel -- it compiles from source and wants CMake plus
#     a C++ toolchain -- so the local download and embed_server.py steps only run
#     when -LocalEmbed asks for them. With neither flag the script probes the
#     local default (http://127.0.0.1:8091/v1) and uses it only if something is
#     answering; otherwise it stops and says so, rather than writing an ov.conf
#     whose embedding is a dead address.
#
# Hermes profile wiring (openviking plugin, memory.provider, OPENVIKING_* in the
# profile .env) is done here, step for step with install_openviking.sh step 7,
# with HERMES_HOME pinned to the chosen profile. Re-running this script is safe:
# venv, ov.conf, ovcli.conf, models and embed_server.py are all kept if present.
param(
    [string]$OvHome = (Join-Path $HOME '.openviking'),
    [string]$ProfileId = '',
    [string]$EmbedApiBase = '',
    [string]$VlmApiBase = 'http://127.0.0.1:8000/v1',
    [string]$VlmModel = 'Qwen3.8',
    [string]$VlmApiKey = 'local',
    [string]$EmbedApiKey = 'local',
    [switch]$LocalEmbed,
    [switch]$DryRun
)
# Continue, not Stop: pip writes progress to stderr, which Windows PowerShell
# 5.1 would otherwise turn into terminating errors. Exit codes are checked.
$ErrorActionPreference = 'Continue'
function Log($m) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" }
function Fail($m) { Log "ERROR: $m"; exit 1 }
function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    # Sentinel first: a command that is not on PATH never sets LASTEXITCODE, and
    # with ErrorActionPreference=Continue execution goes on, so a stale 0 read
    # as PASS for a command that never ran.
    $global:LASTEXITCODE = -1
    & $cmd
    if ($LASTEXITCODE -ne 0) { Fail "$what failed (exit $LASTEXITCODE)" }
}

$OvHome = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OvHome)
$venv = Join-Path $OvHome 'venv'
$venvPy = Join-Path $venv 'Scripts\python.exe'
$serverExe = Join-Path $venv 'Scripts\openviking-server.exe'
$conf = Join-Path $OvHome 'ov.conf'
$cliConf = Join-Path $OvHome 'ovcli.conf'
$embedPy = Join-Path $OvHome 'embed_server.py'
$modelFile = Join-Path $OvHome 'models\bge-small-en-v1.5-f16.gguf'
$modelUrl = 'https://huggingface.co/CompendiumLabs/bge-small-en-v1.5-gguf/resolve/main/bge-small-en-v1.5-f16.gguf'
$ovPort = 1934
$embedPort = 8091

# Prefer uv when it is on PATH (the same fast path the POSIX installer uses), and
# 3.12 first either way: the openviking wheel is abi3 for cp310+, and its
# dependency tree is best tested on recent CPythons.
$uv = Get-Command uv -ErrorAction SilentlyContinue
$py = @()
if (-not $uv) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in '3.12', '3.11', '3.13') {
            & py "-$v" --version *> $null
            if ($LASTEXITCODE -eq 0) { $py = @('py', "-$v"); break }
        }
    }
    if (-not $py -and (Get-Command python -ErrorAction SilentlyContinue)) { $py = @('python') }
    if (-not $py) { Fail 'no Python found (install Python 3.12 from python.org, or uv)' }
}

Log '=== OpenViking install (Windows) ==='
Log "home: $OvHome"
Log "venv: $venv"
Log "python: $(if ($uv) { 'uv' } else { $py -join ' ' })"
# Embedding has to be STATED, not guessed. OpenViking cannot write a memory
# without an embedding endpoint; llama-cpp-python publishes no Windows wheel (so
# -LocalEmbed wants CMake and a C++ toolchain); and the embedder that already
# exists is usually on another machine. The old default pointed ov.conf at
# 127.0.0.1:8091 on a host where nothing listens -- the install finished happily
# and the first memory write failed somewhere the log never looked.
$embedDefault = 'http://127.0.0.1:8091/v1'
# Update/re-run inheritance: the card's Update button re-runs this script with
# NO params (Update All passes none either), and ov.conf from the first
# install is kept below. Re-reading it here is the difference between an
# idempotent update and a hard stop: the guest's Update All failed with
# "no embedding endpoint" while a working ov.conf sat three lines away --
# the endpoints it already agreed to are the honest defaults for a re-run,
# even when the tailnet bridge behind them happens to be down right now.
$prevCfg = $null
if (Test-Path $conf) {
    try { $prevCfg = Get-Content $conf -Raw | ConvertFrom-Json } catch { }
}
if (-not $EmbedApiBase) {
    if ($prevCfg -and $prevCfg.embedding.dense.api_base) {
        $EmbedApiBase = $prevCfg.embedding.dense.api_base
        Log "embedding: reusing $EmbedApiBase from existing ov.conf (update run)"
    }
}
if (-not $EmbedApiBase) {
    if ($LocalEmbed) {
        # We are about to start one here, so the address is the one it will sit on.
        $EmbedApiBase = $embedDefault
    } else {
        $answered = $false
        try {
            $answered = (Invoke-WebRequest "$embedDefault/models" -TimeoutSec 4 -UseBasicParsing).StatusCode -eq 200
        } catch { }
        if ($answered) {
            $EmbedApiBase = $embedDefault
            Log "embedding: using the endpoint already answering at $embedDefault"
        } elseif ($DryRun) {
            $EmbedApiBase = "(not stated -- $embedDefault is silent, so a real run would stop here)"
        } else {
            throw "no embedding endpoint: pass -EmbedApiBase <url> for any OpenAI-compatible embeddings endpoint (this machine or another one, e.g. over the tailnet), or -LocalEmbed to build one here (llama-cpp-python has no Windows wheel, so that needs CMake and a C++ toolchain)"
        }
    }
}
Log "embedding: $EmbedApiBase$(if ($LocalEmbed) { ' (LOCAL embed requested)' })"
# VLM defaults are POSIX shapes (:8000, 'Qwen3.8') -- on an update run the
# existing ov.conf is the truth. Only param-free re-runs inherit; explicit
# -Vlm* args always win (that is how a user repoints the card).
if ($prevCfg) {
    if (-not $PSBoundParameters.ContainsKey('VlmApiBase') -and $prevCfg.vlm.api_base) {
        $VlmApiBase = $prevCfg.vlm.api_base
        Log "vlm: reusing $VlmApiBase from existing ov.conf (update run)"
    }
    if (-not $PSBoundParameters.ContainsKey('VlmModel') -and $prevCfg.vlm.model) {
        $VlmModel = $prevCfg.vlm.model
    }
    # Keys too: the conf holds the ones that actually authenticate. The
    # 'local' param default would probe (and later write) a wrong key.
    if (-not $PSBoundParameters.ContainsKey('VlmApiKey') -and $prevCfg.vlm.api_key) {
        $VlmApiKey = $prevCfg.vlm.api_key
    }
    if (-not $PSBoundParameters.ContainsKey('EmbedApiKey') -and $prevCfg.embedding.dense.api_key) {
        $EmbedApiKey = $prevCfg.embedding.dense.api_key
    }
}
Log "vlm: $VlmApiBase ($VlmModel)"
if ($DryRun) { Log 'Dry run -- nothing written'; exit 0 }

# --- 1. venv (created once; update reuses it) ---
if (-not (Test-Path $venvPy)) {
    if ($uv) {
        # --python 3.12 fails when that interpreter is not installed; fall back
        # to uv's default rather than killing the job (Invoke-Checked would).
        & uv venv $venv --python 3.12
        if ($LASTEXITCODE -ne 0) {
            Log "uv venv --python 3.12 failed (exit $LASTEXITCODE); retrying with uv's default"
            Invoke-Checked 'venv (uv, default python)' { & uv venv $venv }
        }
    } else {
        $pyExe = $py[0]
        $pyArgs = @($py | Select-Object -Skip 1)
        Invoke-Checked 'venv' { & $pyExe @pyArgs -m venv $venv }
    }
}
if (-not (Test-Path $venvPy)) { Fail "venv python missing after venv step: $venvPy" }

# --- 2. packages (openviking + its SDK; the embedder only when asked) ---
if ($uv) {
    Invoke-Checked 'openviking install' { & uv pip install -p $venv openviking openviking-sdk }
} else {
    Invoke-Checked 'pip upgrade' { & $venvPy -m pip install -q -U pip wheel }
    Invoke-Checked 'openviking install' { & $venvPy -m pip install openviking openviking-sdk }
}
if ($LocalEmbed) {
    # No Windows wheel upstream: this compiles llama.cpp, so it needs CMake and a
    # C++ toolchain. Announce that before it looks like a hang.
    Log 'llama-cpp-python has no Windows wheel -- building it now (needs CMake + a C++ compiler)'
    if ($uv) {
        Invoke-Checked 'llama-cpp-python build' { & uv pip install -p $venv llama-cpp-python }
    } else {
        Invoke-Checked 'llama-cpp-python build' { & $venvPy -m pip install llama-cpp-python }
    }
}

# --- 3. embedding model + service script (only for a local embedder) ---
if ($LocalEmbed) {
    New-Item -ItemType Directory -Force -Path (Join-Path $OvHome 'models') | Out-Null
    if (-not (Test-Path $modelFile)) {
        Log "Downloading bge-small-en-v1.5 GGUF to $modelFile"
        $part = "$modelFile.part"
        Invoke-Checked 'model download' { & curl.exe -fL --retry 3 -o $part $modelUrl }
        if (-not (Test-Path $part)) { Fail 'model download produced no file' }
        Move-Item -Force $part $modelFile
    } else {
        Log 'Embedding model already present (keeping it)'
    }
    $template = Join-Path $PSScriptRoot '..\templates\embed_server.py'
    if (-not (Test-Path $embedPy)) {
        if (-not (Test-Path $template)) { Fail "embed template missing: $template" }
        Copy-Item $template $embedPy
        Log "Wrote $embedPy"
    } else {
        Log 'embed_server.py present (keeping a tuned one)'
    }
}

# --- 4. server config (never overwrite an existing one) ---
New-Item -ItemType Directory -Force -Path (Join-Path $OvHome 'workspace') | Out-Null
if (-not (Test-Path $conf)) {
    Log "Writing $conf"
    # ConvertTo-Json, not a here-string: the workspace path carries backslashes,
    # and '\U' inside a JSON string is an escape that is not valid JSON.
    $apiKey = -join ((1..16) | ForEach-Object { '{0:x2}' -f (Get-Random -Maximum 256) })
    $cfg = [ordered]@{
        server = [ordered]@{
            host = '127.0.0.1'
            port = $ovPort
            auth_mode = 'trusted'
            root_api_key = $apiKey
        }
        storage = [ordered]@{ workspace = (Join-Path $OvHome 'workspace') }
        embedding = [ordered]@{
            dense = [ordered]@{
                provider = 'openai'
                model = 'bge-small-en-v1.5'
                api_key = $EmbedApiKey
                api_base = $EmbedApiBase
                dimension = 384
            }
        }
        vlm = [ordered]@{
            provider = 'openai'
            model = $VlmModel
            api_key = $VlmApiKey
            api_base = $VlmApiBase
            temperature = 0.0
            max_retries = 2
        }
    }
    # WriteAllText, not Set-Content: Windows PowerShell's -Encoding UTF8 writes
    # a byte-order mark, and the RAGFS Rust binding's config parser refuses a
    # leading U+FEFF -- the server then dies during storage init with an
    # exception the structured logger swallows whole. Found on the first real
    # Windows install: the server exe, auth, and studio all came up fine and
    # died on ov.conf's first three bytes.
    [System.IO.File]::WriteAllText($conf, ($cfg | ConvertTo-Json -Depth 6))
} else {
    Log 'Server config present (keeping existing)'
}

# --- 5. CLI config (never overwrite) ---
if (-not (Test-Path $cliConf)) {
    $rootKey = 'local'
    if (Test-Path $conf) {
        try {
            $rootKey = (Get-Content $conf -Raw | ConvertFrom-Json).server.root_api_key
        } catch {
            Log 'WARNING: could not read root_api_key from ov.conf; CLI config will need it by hand'
        }
    }
    Log "Writing $cliConf"
    $cliJson = [ordered]@{
        url = "http://127.0.0.1:$ovPort"
        api_key = $rootKey
        root_api_key = $rootKey
        account = $env:USERNAME
        user = $env:USERNAME
    } | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText($cliConf, $cliJson)
} else {
    Log 'CLI config present (keeping existing)'
}

# --- 5b. BOM self-heal (installs from before the WriteAllText fix) ---
# Windows PowerShell's Set-Content -Encoding UTF8 wrote a BOM into both configs;
# the Rust binding refuses ov.conf outright and the Python CLI json reader
# chokes on ovcli.conf the same way. Rewriting the same bytes without the mark
# is invisible to everything else, so do it unconditionally when found.
foreach ($f in @($conf, $cliConf)) {
    if (Test-Path $f) {
        $bytes = [System.IO.File]::ReadAllBytes($f)
        if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
            Log "Stripping UTF-8 BOM from $(Split-Path $f -Leaf)"
            [System.IO.File]::WriteAllBytes($f, $bytes[3..($bytes.Length - 1)])
        }
    }
}

# --- 6. verify: the package must import and the launcher must exist ---
Invoke-Checked 'openviking import' { & $venvPy -c "import openviking, importlib.metadata as m; print('openviking', m.version('openviking'))" }
if (-not (Test-Path $serverExe)) { Fail "launcher not found after install: $serverExe" }
Log "Config: $conf"

# --- 6b. Probe the configured endpoints. A VLM/embedder that will never answer
#          is the worst silent failure this stack has: the server runs, the queue
#          reports zero errors, and every 'find' returns 0 results (100% zero
#          rate in ov status). An auth rejection is loud and fatal; an endpoint
#          that is merely DOWN at install time (a common first-run state) is a
#          warning, because the engine may start later.
#          Invoke-WebRequest, not curl.exe: a Bearer key in argv is visible to
#          any process query on the box; headers stay in memory.
function Probe-Endpoint([string]$label, [string]$base, [string]$key) {
    if (-not $base) { return }
    $u = $base.TrimEnd('/') + '/models'
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $u -Headers @{ Authorization = "Bearer $key" } -TimeoutSec 12
        Log "$label endpoint answers at $base (HTTP $($r.StatusCode))"
    } catch {
        $sc = $null
        if ($_.Exception.Response) { $sc = [int]$_.Exception.Response.StatusCode }
        if ($sc -eq 401 -or $sc -eq 403) {
            Fail "$label endpoint at $base REJECTED the configured key (HTTP $sc). Pass vlm_api_key/embed_api_key (card fields pending) or fix the api_key in ov.conf by hand -- Viking would otherwise queue summaries that never finish and answer nothing."
        }
        Log "WARNING: $label endpoint at $base not answering now (HTTP $sc / unreachable); Viking will queue nothing until it does -- check 'ov status' zero-result rate after starting the engine."
    }
}
Probe-Endpoint 'VLM' $VlmApiBase $VlmApiKey
Probe-Endpoint 'embedding' $EmbedApiBase $EmbedApiKey

# --- 7. Hermes profile wiring (install_openviking.sh step 7) ---
# Same end state as the POSIX installer: openviking plugin enabled,
# memory.provider=openviking, the built-in MEMORY.md/USER.md injection switched
# off (files stay on disk), and OPENVIKING_* in the PROFILE's .env. HERMES_HOME is
# pinned for every call, because writing memory settings into the wrong profile is
# worse than writing none.
# Windows Hermes home: %LOCALAPPDATA%\hermes (config.yaml sits directly in it --
# verified against a real 1.0.7 install.ps1 install). ~/.hermes is the POSIX
# layout and stays only as a fallback. HERMES_HOME always wins.
$hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME }
              elseif (Test-Path (Join-Path $env:LOCALAPPDATA 'hermes\config.yaml')) { Join-Path $env:LOCALAPPDATA 'hermes' }
              else { Join-Path $HOME '.hermes' }
$activeFile = Join-Path $hermesHome 'active_profile'
if (-not $ProfileId -and (Test-Path $activeFile)) {
    $ProfileId = ((Get-Content $activeFile -TotalCount 1) -as [string]).Trim()
}
if (-not $ProfileId) { $ProfileId = 'default' }
if ($ProfileId -eq 'default') { $profileHome = $hermesHome }
else { $profileHome = Join-Path $hermesHome "profiles\$ProfileId" }
$profileConf = Join-Path $profileHome 'config.yaml'
if (-not (Test-Path $profileConf)) { Fail "no Hermes profile '$ProfileId' (expected $profileConf)" }
Log "Hermes profile: $ProfileId -> $profileHome"
$env:HERMES_HOME = $profileHome

$hermesCmd = $null
# The official Windows Hermes (install.ps1 / MSIX) lives in %LOCALAPPDATA%\hermes\bin
# and reaches PATH only through a NEW shell -- a service or ssh session carries the
# old environment, so Get-Command 'hermes' alone misses it right after install.
foreach ($cand in @('hermes',
                    (Join-Path $env:LOCALAPPDATA 'hermes\bin\hermes.exe'),
                    (Join-Path $HOME '.local\bin\hermes.exe'),
                    (Join-Path $profileHome 'bin\hermes.exe'),
                    (Join-Path $profileHome 'hermes-agent\.hermes\bin\hermes.exe'))) {
    $found = Get-Command $cand -ErrorAction SilentlyContinue
    if ($found) { $hermesCmd = $found.Source; break }
}
if (-not $hermesCmd) { Fail 'hermes not found -- install Hermes first' }

# A service process (the Manager) holds the PATH it had at START -- it never sees
# a Node/npm CLI installed afterwards. Hermes then silently skips Node deps
# ("run plugins install again to retry"), and the openviking plugin's MCP bridge
# is exactly the part that needs them. Put standard Node homes on PATH for this
# job before invoking hermes.
foreach ($nd in @(($env:ProgramFiles + '\nodejs'),
                  ($env:LOCALAPPDATA + '\hermes\node'),
                  ($env:APPDATA + '\nvm\current'))) {
    if ((Test-Path (Join-Path $nd 'node.exe')) -and ($env:PATH -notlike "*$nd*")) {
        $env:PATH = "$nd;$env:PATH"
        Log "Node home added to this job's PATH: $nd"
    }
}

# 7a. plugin. 'plugins list' misses a disabled or failed-load plugin, and
# 'plugins install' then dies with "already exists" -- which killed a whole
# update job on POSIX even though the server had updated fine. So: try, and if it
# says it exists, refresh in place instead of failing.
$listed = & $hermesCmd plugins list 2>&1
if ($LASTEXITCODE -eq 0 -and ($listed -match '(?i)openviking')) {
    Log 'Hermes openviking plugin already installed -- refreshing from upstream'
    & $hermesCmd plugins update openviking 2>&1 | ForEach-Object { Write-Output $_ }
    if ($LASTEXITCODE -ne 0) { Log 'WARNING: plugin refresh failed -- keeping the existing plugin' }
} else {
    Log 'Installing Hermes openviking plugin'
    $pout = (& $hermesCmd plugins install openviking --enable --yes-deps 2>&1) -join "`n"
    Log $pout
    if ($pout -match '(?i)already exists') {
        Log 'Plugin present but not listed -- refreshing via plugins update'
        & $hermesCmd plugins update openviking 2>&1 | ForEach-Object { Write-Output $_ }
        if ($LASTEXITCODE -ne 0) { Log 'WARNING: plugin refresh failed -- keeping the existing plugin' }
    } elseif ($pout -match '(?i)\berror\b') {
        Fail 'openviking plugin install failed'
    }
}

# 7b. memory provider (the plugin install sets it; verify and fall back)
$prov = & $hermesCmd config get memory.provider 2>&1
if (-not ($prov -match 'openviking')) {
    Log 'Setting memory provider: openviking'
    & $hermesCmd config set memory.provider openviking 2>&1 | ForEach-Object { Write-Output $_ }
}

# 7c. built-in memory off for this profile (files stay on disk)
& $hermesCmd config set memory.memory_enabled false 2>&1 | Out-Null
& $hermesCmd config set memory.user_profile_enabled false 2>&1 | Out-Null
& $hermesCmd config set memory.nudge_interval 0 2>&1 | Out-Null
Log "Built-in memory disabled for $ProfileId (files kept on disk)"

# 7d. env vars in the PROFILE's .env, never overwriting existing values
$envFile = Join-Path $profileHome '.env'
if (-not (Test-Path $envFile)) { New-Item -ItemType File -Force -Path $envFile | Out-Null }
$rootKey = ''
try { $rootKey = (Get-Content $conf -Raw | ConvertFrom-Json).server.root_api_key } catch { }
$who = $env:USERNAME
$kv = [ordered]@{
    OPENVIKING_ENDPOINT = "http://127.0.0.1:$ovPort"
    OPENVIKING_API_KEY = $rootKey
    OPENVIKING_ACCOUNT = $who
    OPENVIKING_USER = $who
}
foreach ($key in $kv.Keys) {
    if ((Get-Content $envFile -ErrorAction SilentlyContinue) -match "^$key=") {
        Log "$key already set in .env (keeping existing)"
    } else {
        Add-Content -Path $envFile -Value "$key=$($kv[$key])"
        Log "$key set in .env"
    }
}

# --- 8. what happens next ---
if ($LocalEmbed) {
    Log "Embedder: $venvPy $embedPy (port $embedPort); the server uses it through ov.conf"
} else {
    # The config points at an embedding endpoint that may be on another machine.
    # Say out loud when nothing answers, because memory writes fail later on
    # exactly this, and a silent install would leave the user hunting for it.
    $reachable = $false
    try {
        $probe = (Invoke-WebRequest -Uri "$EmbedApiBase/models" -TimeoutSec 5 -UseBasicParsing).StatusCode
        $reachable = ($probe -eq 200)
    } catch { }
    if ($reachable) {
        Log "Embedding endpoint answers: $EmbedApiBase"
    } else {
        Log "WARNING: nothing answers at $EmbedApiBase -- OpenViking will not be able to"
        Log "embed memories until it does. Either re-run with -EmbedApiBase pointing at an"
        Log "OpenAI-compatible embeddings endpoint (for example your Linux box's :$embedPort"
        Log "over the tailnet), or re-run with -LocalEmbed to build one on this machine."
    }
}
Log "Start it from the Manager card (Run with Manager: the Manager supervises it"
Log 'and stops it on exit), or run it yourself:'
Log "  $serverExe --config $conf"
