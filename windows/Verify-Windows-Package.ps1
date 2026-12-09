#requires -Version 5.1

[CmdletBinding()]
param(
    [string]$ProjectRoot = "",
    [string]$StagedDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false, $true)

function Read-Utf8Text([string]$Path) {
    return [System.IO.File]::ReadAllText($Path, $Utf8NoBom)
}

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) {
        throw $Message
    }
}

function Assert-NonEmptyFile([string]$Path, [string]$RelativePath) {
    Assert-True (Test-Path -LiteralPath $Path -PathType Leaf) "Release package is missing: $RelativePath"
    Assert-True ((Get-Item -LiteralPath $Path).Length -gt 0) "Release package contains an empty file: $RelativePath"
}

function Assert-PngFile([string]$Path, [string]$RelativePath) {
    Assert-NonEmptyFile $Path $RelativePath
    $expected = [byte[]](0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A)
    $actual = New-Object byte[] 8
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Read($actual, 0, 8) -eq 8) "Truncated PNG: $RelativePath"
    }
    finally {
        $stream.Dispose()
    }
    for ($index = 0; $index -lt 8; $index++) {
        Assert-True ($actual[$index] -eq $expected[$index]) "Invalid PNG signature: $RelativePath"
    }
}

function Assert-IcoFile([string]$Path, [string]$RelativePath) {
    Assert-NonEmptyFile $Path $RelativePath
    $header = New-Object byte[] 6
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Read($header, 0, 6) -eq 6) "Truncated ICO: $RelativePath"
    }
    finally {
        $stream.Dispose()
    }
    Assert-True ($header[0] -eq 0 -and $header[1] -eq 0 -and $header[2] -eq 1 -and $header[3] -eq 0) `
        "Invalid ICO signature: $RelativePath"
    $count = [int]$header[4] + ([int]$header[5] -shl 8)
    Assert-True ($count -ge 1) "ICO contains no image entries: $RelativePath"
}

function Assert-MapMetadata([string]$Path, [string]$RelativePath) {
    Assert-NonEmptyFile $Path $RelativePath
    try {
        $metadata = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    }
    catch {
        throw "Invalid map metadata JSON: $RelativePath"
    }
    Assert-True ($null -ne $metadata) "Empty map metadata JSON: $RelativePath"
    Assert-True ($null -ne $metadata.PSObject.Properties["transform"]) "Map transform is missing: $RelativePath"
    foreach ($name in @("pos_x", "pos_y", "scale")) {
        Assert-True ($null -ne $metadata.transform.PSObject.Properties[$name]) "Map transform $name is missing: $RelativePath"
        Assert-True ($null -ne $metadata.transform.$name) "Map transform $name is null: $RelativePath"
        try {
            $number = [double]$metadata.transform.$name
        }
        catch {
            throw "Map transform $name is not numeric: $RelativePath"
        }
        Assert-True (-not [double]::IsNaN($number)) "Map transform $name is NaN: $RelativePath"
        Assert-True (-not [double]::IsInfinity($number)) "Map transform $name is infinite: $RelativePath"
        if ($name -eq "scale") {
            Assert-True ($number -gt 0) "Map scale is not positive: $RelativePath"
        }
    }
}

function Assert-WebpFile([string]$Path, [string]$RelativePath) {
    Assert-NonEmptyFile $Path $RelativePath
    $bytes = New-Object byte[] 12
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Read($bytes, 0, 12) -eq 12) "Truncated WebP: $RelativePath"
    }
    finally {
        $stream.Dispose()
    }
    $ascii = [System.Text.Encoding]::ASCII
    Assert-True ($ascii.GetString($bytes, 0, 4) -eq "RIFF") "Invalid WebP RIFF signature: $RelativePath"
    Assert-True ($ascii.GetString($bytes, 8, 4) -eq "WEBP") "Invalid WebP signature: $RelativePath"
}

if (-not $ProjectRoot) {
    $ProjectRoot = Split-Path -Parent $PSScriptRoot
}
$root = [System.IO.Path]::GetFullPath($ProjectRoot)
$windowsRoot = Join-Path $root "windows"

Assert-True ($PSVersionTable.PSVersion.Major -ge 5) "Use Windows PowerShell 5.1 or newer to verify the package."

$requiredWindowsFiles = @(
    "launcher.py",
    "tray.py",
    "cs-scout.spec",
    "cs-scout.ico",
    "requirements-build.txt",
    "Build-Windows-Release.ps1",
    "Verify-Windows-Package.ps1",
    "Collect-Diagnostics.ps1",
    "Collect-Diagnostics.cmd",
    "README-PLAYER-ZH.md"
)
foreach ($fileName in $requiredWindowsFiles) {
    Assert-NonEmptyFile (Join-Path $windowsRoot $fileName) "windows\$fileName"
}

$obsoleteWindowsFiles = @(
    "Install-CS-Scout.cmd",
    "Install-CS-Scout.ps1",
    "Start-CS-Scout.cmd",
    "Start-CS-Scout.ps1",
    "Windows-Privilege.ps1"
)
foreach ($fileName in $obsoleteWindowsFiles) {
    $obsoletePath = Join-Path $windowsRoot $fileName
    Assert-True (-not (Test-Path -LiteralPath $obsoletePath)) "Obsolete script must be removed: windows\$fileName"
}

Assert-IcoFile (Join-Path $windowsRoot "cs-scout.ico") "windows\cs-scout.ico"

foreach ($fileName in @(
    "Build-Windows-Release.ps1",
    "Verify-Windows-Package.ps1",
    "Collect-Diagnostics.ps1"
)) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $windowsRoot $fileName),
        [ref]$tokens,
        [ref]$errors
    )
    Assert-True ($errors.Count -eq 0) "PowerShell 5.1 syntax error in $fileName`: $($errors -join '; ')"
}

$runtimePython = @(
    "api_client.py", "combat.py", "config.py", "fivee_capture.py",
    "fivee_monitor.py", "fivee_prep.py", "local_demo_pipeline.py", "maps.py",
    "parse.py", "pipeline.py", "player_json.py", "web_server.py"
)
foreach ($fileName in $runtimePython) {
    $relativePath = "server\$fileName"
    Assert-NonEmptyFile (Join-Path $root $relativePath) $relativePath
}

foreach ($relativePath in @(
    "VERSION",
    "LICENSE",
    "SECURITY.md",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "server\requirements-runtime.txt",
    "server\templates\index.html",
    "server\static\app.js",
    "server\static\prep.js",
    "server\static\replay.js",
    "server\static\style.css"
)) {
    Assert-NonEmptyFile (Join-Path $root $relativePath) $relativePath
}

$perfectWorldRuntime = @(
    "perfectworld_experiment\__init__.py",
    "perfectworld_experiment\auto_scout.py",
    "perfectworld_experiment\current_match.py",
    "perfectworld_experiment\demo_io.py",
    "perfectworld_experiment\ipc_cache.py",
    "perfectworld_experiment\native_signer.py",
    "perfectworld_experiment\pipeline.py",
    "perfectworld_experiment\player_stats.py",
    "perfectworld_experiment\prep_panel.py",
    "perfectworld_experiment\pwa_auth.py",
    "perfectworld_experiment\pwa_client.py",
    "perfectworld_experiment\pwa_protocol.py",
    "perfectworld_experiment\pwa_web_api.py",
    "perfectworld_experiment\requirements.txt",
    "perfectworld_experiment\watch_stage.py",
    "perfectworld_experiment\web_server.py",
    "perfectworld_experiment\native\PwaSwapBridge.cs"
)
foreach ($relativePath in $perfectWorldRuntime) {
    Assert-NonEmptyFile (Join-Path $root $relativePath) $relativePath
}
Assert-WebpFile (Join-Path $root "server\static\logo.webp") "server\static\logo.webp"

$replayScript = Get-Content -LiteralPath (Join-Path $root "server\static\replay.js") -Raw
$replayIcons = @(
    "smokegrenade.svg", "flashbang.svg", "hegrenade.svg",
    "incgrenade.svg", "molotov_bottle.svg", "map_smoke.svg", "inferno.svg"
)
foreach ($fileName in $replayIcons) {
    $relativePath = "radar\icons\$fileName"
    $path = Join-Path $root $relativePath
    Assert-NonEmptyFile $path $relativePath
    Assert-True ((Get-Content -LiteralPath $path -Raw) -match '<svg\b') "Replay icon is not SVG: $relativePath"
    Assert-True ($replayScript -match [regex]::Escape($fileName)) "Replay script does not reference expected icon: $fileName"
}

$maps = @(
    "de_ancient", "de_anubis", "de_dust2", "de_inferno",
    "de_mirage", "de_nuke", "de_overpass", "de_train"
)
foreach ($map in $maps) {
    $metaRelative = "server\data\maps\$map\meta.json"
    $pngRelative = "server\data\maps\$map\radar.png"
    Assert-MapMetadata (Join-Path $root $metaRelative) $metaRelative
    Assert-PngFile (Join-Path $root $pngRelative) $pngRelative
}

$specScript = Read-Utf8Text (Join-Path $windowsRoot "cs-scout.spec")
$launcherScript = Read-Utf8Text (Join-Path $windowsRoot "launcher.py")
$trayScript = Read-Utf8Text (Join-Path $windowsRoot "tray.py")
$buildScript = Read-Utf8Text (Join-Path $windowsRoot "Build-Windows-Release.ps1")
$configScript = Read-Utf8Text (Join-Path $root "server\config.py")
$webServerScript = Read-Utf8Text (Join-Path $root "server\web_server.py")
$appScript = Read-Utf8Text (Join-Path $root "server\static\app.js")
$nativeSignerScript = Read-Utf8Text (Join-Path $root "perfectworld_experiment\native_signer.py")
$pwaBridgeSource = Read-Utf8Text (Join-Path $root "perfectworld_experiment\native\PwaSwapBridge.cs")
$runtimeRequirements = Read-Utf8Text (Join-Path $root "server\requirements-runtime.txt")
$buildRequirements = Read-Utf8Text (Join-Path $windowsRoot "requirements-build.txt")

Assert-True ($specScript -match 'exclude_binaries\s*=\s*True' -and $specScript -match 'COLLECT\(') `
    "cs-scout.spec must configure PyInstaller onedir output."
Assert-True ($specScript -match 'console\s*=\s*False') "cs-scout.spec must build a windowed GUI binary (console=False)."
Assert-True ($specScript -match 'cs-scout\.ico') "cs-scout.spec must reference cs-scout.ico."
foreach ($bundled in @(
    "VERSION",
    "server/templates",
    "server/static",
    "server/data/maps",
    "radar/icons",
    "PwaSwapBridge.exe",
    "PwaSwapBridge.cs",
    "demoparser2",
    "polars",
    "_polars_runtime_32",
    "cryptography",
    "websocket"
)) {
    Assert-True ($specScript -match [regex]::Escape($bundled)) "cs-scout.spec is missing bundled asset/import: $bundled"
}
foreach ($fileName in $runtimePython) {
    $modName = [System.IO.Path]::GetFileNameWithoutExtension($fileName)
    Assert-True ($specScript -match [regex]::Escape("`"$modName`"")) "cs-scout.spec hiddenimports missing server module: $modName"
}
foreach ($relativePath in $perfectWorldRuntime) {
    if ($relativePath.EndsWith(".py")) {
        $mod = $relativePath.Replace("\", ".").Substring(0, $relativePath.Length - 3)
        if ($mod.EndsWith(".__init__")) {
            $mod = $mod.Substring(0, $mod.Length - 9)
        }
        Assert-True ($specScript -match [regex]::Escape("`"$mod`"")) "cs-scout.spec hiddenimports missing module: $mod"
    }
}

Assert-True ($buildRequirements -match '(?m)^pyinstaller==') "windows\requirements-build.txt must pin pyinstaller."
Assert-True ($runtimeRequirements -match '(?m)^websocket-client==[^;]+;\s*platform_system\s*==\s*["'']Windows["'']') `
    "Windows runtime must contain one pinned websocket-client dependency."

Assert-True ($launcherScript -match 'multiprocessing\.freeze_support\(\)') "launcher.py must call multiprocessing.freeze_support()."
Assert-True ($launcherScript -match 'privilege_requires_block') "launcher.py must validate Windows privilege elevation."
Assert-True ($launcherScript -match [regex]::Escape('Local\\CS-Scout-')) "launcher.py must acquire Local\\CS-Scout-<UserSID> mutex."
Assert-True ($launcherScript -match 'runtime-instance\.json') "launcher.py must manage runtime-instance.json."
Assert-True ($launcherScript -match '/healthz') "launcher.py must probe /healthz on existing instance."
Assert-True ($launcherScript -match '/readyz') "launcher.py must poll /readyz."
Assert-True ($launcherScript -match 'CS_SCOUT_LOCAL_MODE') "launcher.py must enable CS_SCOUT_LOCAL_MODE=1."
Assert-True ($launcherScript -match 'CS_SCOUT_5E_AUTO_LAUNCH') "launcher.py must configure CS_SCOUT_5E_AUTO_LAUNCH=0."
Assert-True ($launcherScript -match 'CS_SCOUT_HEADLESS_SMOKE') "launcher.py must support CS_SCOUT_HEADLESS_SMOKE."
Assert-True ($launcherScript -match 'verify_parser_runtime') "launcher.py must verify parser runtime in smoke mode."
Assert-True ($launcherScript -match 'RotatingFileHandler') "launcher.py must configure RotatingFileHandler."

Assert-True ($trayScript -match 'Shell_NotifyIconW') "tray.py must use Shell_NotifyIconW."
Assert-True ($trayScript -match 'CreatePopupMenu' -and $trayScript -match 'TrackPopupMenu') `
    "tray.py must build and show a Win32 popup menu."
Assert-True ($trayScript -match 'WM_USER \+ 20') "tray.py must define WM_USER + 20 callback message."
foreach ($escapedLabel in @("\u6253\u5f00 CS-Scout", "\u6253\u5f00\u65e5\u5fd7\u76ee\u5f55", "\u9000\u51fa CS-Scout")) {
    $label = [regex]::Unescape($escapedLabel)
    Assert-True ($trayScript -match [regex]::Escape($label)) "tray.py menu is missing label: $escapedLabel"
}

Assert-True ($buildScript -match 'PwaSwapBridge\.exe') "Build-Windows-Release.ps1 must pre-compile PwaSwapBridge.exe."
Assert-True ($buildScript -match 'CS_SCOUT_HEADLESS_SMOKE') "Build-Windows-Release.ps1 must run headless EXE smoke test."
Assert-True ($buildScript -match '/api/5e/status') "Build-Windows-Release.ps1 smoke test must check /api/5e/status."
Assert-True ($buildScript -match '/api/local/shutdown') "Build-Windows-Release.ps1 smoke test must check /api/local/shutdown."

Assert-True ($webServerScript -match '/api/pwa/dll/select') "Local server must expose /api/pwa/dll/select."
Assert-True ($appScript -match '/api/pwa/dll/select') "Desktop UI must call /api/pwa/dll/select."
Assert-True ($webServerScript -match '/api/5e/exe/select') "Local server must expose /api/5e/exe/select."
Assert-True ($appScript -match '/api/5e/exe/select') "Desktop UI must call /api/5e/exe/select."
Assert-True ($nativeSignerScript -match 'Get-AuthenticodeSignature') "Perfect World DLL validation must verify Authenticode."
Assert-True ($nativeSignerScript -match 'X86_PE_MACHINE') "Perfect World DLL validation must verify x86 PE."
Assert-True ($pwaBridgeSource -match '--probe') "Perfect World bridge must support --probe."
Assert-True ($configScript -match 'CS_SCOUT_PORT') "Server config must accept CS_SCOUT_PORT."
Assert-True ($webServerScript -match 'make_server') "Server must expose make_server."

if (-not [string]::IsNullOrWhiteSpace($StagedDir)) {
    $staged = [System.IO.Path]::GetFullPath($StagedDir)
    Assert-True (Test-Path -LiteralPath $staged -PathType Container) "Staged directory not found: $staged"
    foreach ($rootFile in @("CS-Scout.exe", "README-PLAYER-ZH.md", "LICENSE", "SECURITY.md", "THIRD_PARTY_NOTICES.md")) {
        Assert-NonEmptyFile (Join-Path $staged $rootFile) $rootFile
    }
    $internal = Join-Path $staged "_internal"
    Assert-True (Test-Path -LiteralPath $internal -PathType Container) "Staged _internal directory is missing."
    Assert-NonEmptyFile (Join-Path $internal "VERSION") "_internal\VERSION"
    Assert-NonEmptyFile (Join-Path $internal "perfectworld_experiment\native\bin\PwaSwapBridge.exe") "_internal\perfectworld_experiment\native\bin\PwaSwapBridge.exe"
    $polarsDistInfo = @(Get-ChildItem -LiteralPath $internal -Directory -Filter "polars-*.dist-info" -Force -ErrorAction SilentlyContinue)
    Assert-True ($polarsDistInfo.Count -ge 1) "Staged _internal is missing polars-*.dist-info metadata."
    $polarsNativePyds = @(
        Get-ChildItem -LiteralPath $internal -Recurse -File -Filter "_polars_runtime*.pyd" -Force -ErrorAction SilentlyContinue
    ) + @(
        Get-ChildItem -LiteralPath (Join-Path $internal "polars") -Recurse -File -Filter "polars*.pyd" -Force -ErrorAction SilentlyContinue
    )
    Assert-True ($polarsNativePyds.Count -ge 1) "Staged _internal is missing Polars native runtime (.pyd)."
    foreach ($pyd in $polarsNativePyds) {
        Assert-True ($pyd.Length -gt 0) "Staged Polars native runtime is empty: $($pyd.FullName)"
    }
    foreach ($map in $maps) {
        Assert-MapMetadata (Join-Path $internal "server\data\maps\$map\meta.json") "_internal\server\data\maps\$map\meta.json"
        Assert-PngFile (Join-Path $internal "server\data\maps\$map\radar.png") "_internal\server\data\maps\$map\radar.png"
    }
}

Write-Host "Windows player package validation passed." -ForegroundColor Green
