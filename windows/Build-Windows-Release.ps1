#requires -Version 5.1

[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$ProjectRoot = "",
    [string]$OutputDirectory = "",
    [string]$PythonExecutable = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$versionFilePath = Join-Path (Split-Path -Parent $PSScriptRoot) "VERSION"
if (-not (Test-Path -LiteralPath $versionFilePath -PathType Leaf)) {
    throw "Missing repository VERSION file: $versionFilePath"
}
$ExpectedReleaseVersion = ([System.IO.File]::ReadAllText($versionFilePath)).Trim()
if ([string]::IsNullOrWhiteSpace($Version)) {
    $Version = $ExpectedReleaseVersion
}

$ExpectedMaps = @(
    "de_ancient", "de_anubis", "de_dust2", "de_inferno",
    "de_mirage", "de_nuke", "de_overpass", "de_train"
)
$ExpectedIconFiles = @(
    "flash.svg", "flashbang.svg", "he.svg", "hegrenade.svg",
    "incgrenade.svg", "inferno.svg", "map_smoke.svg", "molotov.svg",
    "molotov_bottle.svg", "smoke.svg", "smokegrenade.svg"
)
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false, $true)
$PathComparison = [System.StringComparison]::OrdinalIgnoreCase

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) {
        throw $Message
    }
}

function Get-NormalizedFullPath([string]$Path, [string]$BasePath = "") {
    if ([string]::IsNullOrWhiteSpace($Path)) {
        throw "A required path was empty."
    }
    if (-not [System.IO.Path]::IsPathRooted($Path)) {
        if ([string]::IsNullOrWhiteSpace($BasePath)) {
            $Path = Join-Path (Get-Location).Path $Path
        }
        else {
            $Path = Join-Path $BasePath $Path
        }
    }
    return [System.IO.Path]::GetFullPath($Path)
}

function Get-ContainedRelativePath([string]$BasePath, [string]$FullPath) {
    $base = [System.IO.Path]::GetFullPath($BasePath).TrimEnd(
        [System.IO.Path]::DirectorySeparatorChar,
        [System.IO.Path]::AltDirectorySeparatorChar
    )
    $candidate = [System.IO.Path]::GetFullPath($FullPath)
    $prefix = $base + [System.IO.Path]::DirectorySeparatorChar
    if (-not $candidate.StartsWith($prefix, $PathComparison)) {
        throw "Path escapes the allowed root: $candidate"
    }
    return $candidate.Substring($prefix.Length).Replace("\", "/")
}

function Assert-NoReparsePoint([string]$RootPath, [string]$TargetPath) {
    $root = [System.IO.Path]::GetFullPath($RootPath).TrimEnd("\", "/")
    $current = [System.IO.Path]::GetFullPath($TargetPath).TrimEnd("\", "/")
    while ($true) {
        $item = Get-Item -LiteralPath $current -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Release sources may not contain links or junctions: $current"
        }
        if ([string]::Equals($current, $root, $PathComparison)) {
            break
        }
        $parent = [System.IO.Path]::GetDirectoryName($current)
        if ([string]::IsNullOrEmpty($parent) -or
            (-not ($current.StartsWith($root + [System.IO.Path]::DirectorySeparatorChar, $PathComparison)))) {
            throw "Release source is outside the project root: $TargetPath"
        }
        $current = $parent.TrimEnd("\", "/")
    }
}

function Read-Utf8Text([string]$Path) {
    try {
        return [System.IO.File]::ReadAllText($Path, $Utf8NoBom)
    }
    catch {
        throw "Text file is not valid UTF-8: $Path"
    }
}

function Assert-PngFile([string]$Path) {
    $expected = [byte[]](137, 80, 78, 71, 13, 10, 26, 10)
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Length -gt $expected.Length) "PNG file is empty or truncated: $Path"
        foreach ($byte in $expected) {
            if ($stream.ReadByte() -ne $byte) {
                throw "File does not have a valid PNG signature: $Path"
            }
        }
    }
    finally {
        $stream.Dispose()
    }
}

function Assert-WebPFile([string]$Path) {
    $bytes = New-Object byte[] 12
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Length -gt 12) "WebP file is empty or truncated: $Path"
        $read = $stream.Read($bytes, 0, $bytes.Length)
        Assert-True ($read -eq 12) "Could not read the WebP header: $Path"
        $riff = [System.Text.Encoding]::ASCII.GetString($bytes, 0, 4)
        $webp = [System.Text.Encoding]::ASCII.GetString($bytes, 8, 4)
        Assert-True ($riff -ceq "RIFF" -and $webp -ceq "WEBP") "File does not have a valid WebP signature: $Path"
    }
    finally {
        $stream.Dispose()
    }
}

function Assert-IcoFile([string]$Path) {
    $bytes = New-Object byte[] 6
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Length -gt 22) "ICO file is empty or truncated: $Path"
        $read = $stream.Read($bytes, 0, $bytes.Length)
        Assert-True ($read -eq 6) "Could not read the ICO header: $Path"
        Assert-True ($bytes[0] -eq 0 -and $bytes[1] -eq 0 -and $bytes[2] -eq 1 -and $bytes[3] -eq 0) `
            "File does not have a valid ICO header: $Path"
        $count = [int]$bytes[4] + ([int]$bytes[5] -shl 8)
        Assert-True ($count -ge 1) "ICO file contains no icon images: $Path"
    }
    finally {
        $stream.Dispose()
    }
}

function Assert-X86Executable([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        Assert-True ($stream.Length -gt 128) "PE file is empty or truncated: $Path"
        $dos = New-Object byte[] 64
        Assert-True ($stream.Read($dos, 0, 64) -eq 64) "Could not read DOS header: $Path"
        Assert-True ($dos[0] -eq 0x4D -and $dos[1] -eq 0x5A) "Missing MZ header: $Path"
        $peOffset = [System.BitConverter]::ToInt32($dos, 0x3C)
        Assert-True ($peOffset -ge 64 -and $peOffset -lt ($stream.Length - 6)) "Invalid PE offset: $Path"
        $null = $stream.Seek($peOffset, [System.IO.SeekOrigin]::Begin)
        $pe = New-Object byte[] 6
        Assert-True ($stream.Read($pe, 0, 6) -eq 6) "Could not read PE header: $Path"
        Assert-True ($pe[0] -eq 0x50 -and $pe[1] -eq 0x45 -and $pe[2] -eq 0 -and $pe[3] -eq 0) "Invalid PE signature: $Path"
        $machine = [System.BitConverter]::ToUInt16($pe, 4)
        Assert-True ($machine -eq 0x014C) "PwaSwapBridge.exe must be compiled as 32-bit x86 (machine=0x014C): $Path"
    }
    finally {
        $stream.Dispose()
    }
}

function Convert-ToFiniteDouble([object]$Value, [string]$Description) {
    $number = 0.0
    $text = [System.Convert]::ToString($Value, [System.Globalization.CultureInfo]::InvariantCulture)
    $ok = [double]::TryParse(
        $text,
        [System.Globalization.NumberStyles]::Float,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [ref]$number
    )
    if (-not $ok -or [double]::IsNaN($number) -or [double]::IsInfinity($number)) {
        throw "$Description must be a finite number."
    }
    return $number
}

function Assert-MapMetadata([string]$Path, [string]$MapName) {
    try {
        $metadata = (Read-Utf8Text $Path) | ConvertFrom-Json
    }
    catch {
        throw "Invalid map metadata JSON for $MapName`: $($_.Exception.Message)"
    }
    Assert-True ($null -ne $metadata) "Map metadata is empty for $MapName."
    Assert-True ($null -ne $metadata.PSObject.Properties["transform"]) "Map metadata has no transform for $MapName."
    $transform = $metadata.transform
    foreach ($propertyName in @("pos_x", "pos_y", "scale")) {
        Assert-True ($null -ne $transform.PSObject.Properties[$propertyName]) "Map metadata has no $propertyName for $MapName."
    }
    [void](Convert-ToFiniteDouble $transform.pos_x "$MapName transform.pos_x")
    [void](Convert-ToFiniteDouble $transform.pos_y "$MapName transform.pos_y")
    $scale = Convert-ToFiniteDouble $transform.scale "$MapName transform.scale"
    Assert-True ($scale -gt 0) "Map scale must be positive for $MapName."
}

function Assert-RuntimeRequirements([string]$Path) {
    $requiredPackages = @(
        "flask", "requests", "urllib3", "pandas", "numpy", "demoparser2",
        "websocket-client", "gunicorn"
    )
    $found = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    $lines = [System.IO.File]::ReadAllLines($Path, $Utf8NoBom)

    foreach ($rawLine in $lines) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#")) {
            continue
        }
        $match = [regex]::Match(
            $line,
            '^([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.+!-]*)(?:\s*;\s*.+)?$'
        )
        if (-not $match.Success) {
            throw "Runtime dependency is not strictly pinned with ==: $line"
        }
        $packageName = $match.Groups[1].Value
        if ($packageName -notin $requiredPackages) {
            throw "Unexpected runtime dependency in the Windows release: $packageName"
        }
        if (-not $found.Add($packageName)) {
            throw "Duplicate runtime dependency: $packageName"
        }
    }

    foreach ($packageName in $requiredPackages) {
        Assert-True ($found.Contains($packageName)) "Missing pinned runtime dependency: $packageName"
    }
    Assert-True ($found.Count -eq $requiredPackages.Count) "Runtime dependency allowlist does not match."

    $gunicornLines = @($lines | Where-Object { $_ -match '^\s*gunicorn==' })
    Assert-True ($gunicornLines.Count -eq 1) "Expected exactly one pinned gunicorn dependency."
    Assert-True ($gunicornLines[0] -match 'platform_system\s*!=\s*["'']Windows["'']') `
        "gunicorn must remain excluded on Windows by an environment marker."
    $websocketLines = @($lines | Where-Object { $_ -match '^\s*websocket-client==' })
    Assert-True ($websocketLines.Count -eq 1) "Expected exactly one pinned websocket-client dependency."
    Assert-True ($websocketLines[0] -match 'platform_system\s*==\s*["'']Windows["'']') `
        "websocket-client must remain limited to the Windows desktop runtime."
}

function Assert-PerfectWorldRequirements([string]$Path) {
    $lines = @([System.IO.File]::ReadAllLines($Path, $Utf8NoBom) | ForEach-Object {
        $_.Trim()
    } | Where-Object { $_ -and -not $_.StartsWith("#") })
    Assert-True ($lines.Count -eq 1) "Perfect World runtime must have one direct dependency."
    Assert-True ($lines[0] -ceq "cryptography==46.0.7") `
        "Perfect World cryptography dependency must remain pinned to 46.0.7."
}

function Assert-BuildRequirements([string]$Path) {
    $lines = @([System.IO.File]::ReadAllLines($Path, $Utf8NoBom) | ForEach-Object {
        $_.Trim()
    } | Where-Object { $_ -and -not $_.StartsWith("#") })
    Assert-True ($lines.Count -ge 1) "windows\requirements-build.txt cannot be empty."
    $hasPyInstaller = $false
    foreach ($line in $lines) {
        $match = [regex]::Match($line, '^([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9_.+!-]+)$')
        Assert-True $match.Success "Build dependency must be strictly pinned with ==: $line"
        if ($match.Groups[1].Value -ieq "pyinstaller") {
            $hasPyInstaller = $true
        }
    }
    Assert-True $hasPyInstaller "windows\requirements-build.txt must pin pyinstaller."
}

function Assert-AllowedRelativePath([string]$RelativePath) {
    $path = $RelativePath.Replace("\", "/")
    $alwaysForbiddenSegment = '(?i)(^|/)(?:\.git|\.github|\.venv|venv|demos_opponents|output|\.pytest[^/]*)(?:/|$)'
    if ($path -match $alwaysForbiddenSegment) {
        throw "Forbidden directory entered the Windows release: $path"
    }
    if ($path -match '(?i)^(?:_internal/(?:server|perfectworld_experiment|windows)/)?(?:__pycache__|tests?|deploy|tools|docs)(?:/|$)') {
        throw "Forbidden repository directory entered the Windows release: $path"
    }
    if ($path -match '(?i)(^|/)(?:\.env(?:\..*)?|secret\.key|credentials\.json|\.demo_index\.json|AGENTS\.md|CLAUDE\.md|replay_test\.html|prep_test\.html|server(?:_run)?\.log)$') {
        throw "Forbidden file entered the Windows release: $path"
    }
    if ($path -match '(?i)\.(?:zip|7z|rar|tar|gz|bz2|xz)$') {
        if ($path -notmatch '(?i)^_internal/' -or $path -match '(?i)^_internal/(?:server|perfectworld_experiment|windows)/') {
            throw "Nested archive entered the Windows release: $path"
        }
    }
}

function Test-IsTextReleaseFile([string]$Path) {
    $extension = [System.IO.Path]::GetExtension($Path).ToLowerInvariant()
    if ($extension -in @(".py", ".js", ".html", ".ps1", ".cmd", ".md", ".txt", ".json", ".svg", ".spec", ".cs")) {
        return $true
    }
    $name = [System.IO.Path]::GetFileName($Path)
    return $name -in @("LICENSE", "THIRD_PARTY_NOTICES", "VERSION")
}

function Assert-NoEmbeddedSecrets([string[]]$ScanPaths, [string]$BaseRoot) {
    $patterns = @(
        [pscustomobject]@{ Name = "private key"; Pattern = '-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----' },
        [pscustomobject]@{ Name = "GitHub token"; Pattern = '(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})' },
        [pscustomobject]@{ Name = "OpenAI-style API key"; Pattern = '(?<![A-Za-z0-9_-])sk-(?:proj-)?[A-Za-z0-9_-]{20,}' },
        [pscustomobject]@{ Name = "AWS access key"; Pattern = '(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])' },
        [pscustomobject]@{ Name = "Google API key"; Pattern = '(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])' },
        [pscustomobject]@{ Name = "Slack token"; Pattern = '(?<![A-Za-z0-9-])xox(?:b|p|a|r|s)-[A-Za-z0-9-]{20,}' },
        [pscustomobject]@{ Name = "JWT"; Pattern = '(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])' },
        [pscustomobject]@{ Name = "credential-bearing URL"; Pattern = 'https?://[^/\s:@]+:[^/\s@]+@' },
        [pscustomobject]@{ Name = "literal CS-Scout secret"; Pattern = '(?im)^\s*(?:\$env:)?CS_SCOUT_SECRET_KEY\s*[:=]\s*["''][0-9a-f]{64}["'']\s*$' },
        [pscustomobject]@{ Name = "cloud account key"; Pattern = '(?i)AccountKey\s*=\s*[A-Za-z0-9+/]{40,}={0,2}' }
    )

    foreach ($scanPath in $ScanPaths) {
        if (-not (Test-Path -LiteralPath $scanPath)) {
            continue
        }
        $files = if (Test-Path -LiteralPath $scanPath -PathType Leaf) {
            @(Get-Item -LiteralPath $scanPath -Force)
        }
        else {
            @(Get-ChildItem -LiteralPath $scanPath -Recurse -File -Force | Where-Object {
                $_.FullName -notmatch '(\\|/)(tests?|__pycache__|\.venv)(\\|/)'
            })
        }
        foreach ($file in $files) {
            if (-not (Test-IsTextReleaseFile $file.FullName)) {
                continue
            }
            $content = Read-Utf8Text $file.FullName
            foreach ($secretPattern in $patterns) {
                if ([regex]::IsMatch($content, $secretPattern.Pattern)) {
                    $relativePath = Get-ContainedRelativePath $BaseRoot $file.FullName
                    throw "Possible $($secretPattern.Name) found in release file: $relativePath"
                }
            }
        }
    }
}

function Resolve-BuildPython([string]$SourceRoot, [string]$ExplicitPython) {
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPython)) {
        $resolved = Get-NormalizedFullPath $ExplicitPython $SourceRoot
        Assert-True (Test-Path -LiteralPath $resolved -PathType Leaf) "Specified Python executable not found: $resolved"
        return $resolved
    }
    $venvPython = Join-Path $SourceRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
        return $venvPython
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    Assert-True ($null -ne $cmd) "Could not find Python executable (checked .venv\Scripts\python.exe and PATH)."
    return $cmd.Source
}

function Resolve-CscCompiler {
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:CS_SCOUT_PWA_CSC)) {
        $candidates += $env:CS_SCOUT_PWA_CSC
    }
    $candidates += "C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    throw "Could not find .NET Framework x86 C# compiler (csc.exe)."
}

function Assert-StagedExeRelease([string]$PackageRoot) {
    foreach ($directory in Get-ChildItem -LiteralPath $PackageRoot -Recurse -Directory -Force) {
        if (($directory.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Link or junction found in staged release: $($directory.FullName)"
        }
    }
    foreach ($file in Get-ChildItem -LiteralPath $PackageRoot -Recurse -File -Force) {
        if (($file.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Linked file found in staged release: $($file.FullName)"
        }
        $relativePath = Get-ContainedRelativePath $PackageRoot $file.FullName
        Assert-AllowedRelativePath $relativePath
    }

    foreach ($rootFile in @("CS-Scout.exe", "README-PLAYER-ZH.md", "LICENSE", "SECURITY.md", "THIRD_PARTY_NOTICES.md")) {
        $path = Join-Path $PackageRoot $rootFile
        Assert-True (Test-Path -LiteralPath $path -PathType Leaf) "Missing release root file: $rootFile"
        Assert-True ((Get-Item -LiteralPath $path -Force).Length -gt 0) "Release root file is empty: $rootFile"
    }

    $internalDir = Join-Path $PackageRoot "_internal"
    Assert-True (Test-Path -LiteralPath $internalDir -PathType Container) "PyInstaller _internal directory is missing."

    foreach ($bundledAsset in @(
        "VERSION",
        "server\templates\index.html",
        "server\static\app.js",
        "server\static\prep.js",
        "server\static\replay.js",
        "server\static\style.css",
        "server\static\logo.webp",
        "perfectworld_experiment\native\PwaSwapBridge.cs",
        "perfectworld_experiment\native\bin\PwaSwapBridge.exe",
        "windows\cs-scout.ico"
    )) {
        $assetPath = Join-Path $internalDir $bundledAsset
        Assert-True (Test-Path -LiteralPath $assetPath -PathType Leaf) "Missing bundled asset in _internal: $bundledAsset"
        Assert-True ((Get-Item -LiteralPath $assetPath -Force).Length -gt 0) "Bundled asset is empty in _internal: $bundledAsset"
    }

    foreach ($mapName in $ExpectedMaps) {
        Assert-MapMetadata (Join-Path $internalDir "server\data\maps\$mapName\meta.json") $mapName
        Assert-PngFile (Join-Path $internalDir "server\data\maps\$mapName\radar.png")
    }
    foreach ($iconFile in $ExpectedIconFiles) {
        $iconPath = Join-Path $internalDir "radar\icons\$iconFile"
        Assert-True ((Read-Utf8Text $iconPath) -match '(?i)<svg\b') "Bundled icon is not valid SVG: $iconFile"
    }
    Assert-X86Executable (Join-Path $internalDir "perfectworld_experiment\native\bin\PwaSwapBridge.exe")

    $polarsDistInfo = @(Get-ChildItem -LiteralPath $internalDir -Directory -Filter "polars-*.dist-info" -Force -ErrorAction SilentlyContinue)
    Assert-True ($polarsDistInfo.Count -ge 1) "Missing bundled Polars metadata (polars-*.dist-info) in _internal."

    $polarsNativePyds = @(
        Get-ChildItem -LiteralPath $internalDir -Recurse -File -Filter "_polars_runtime*.pyd" -Force -ErrorAction SilentlyContinue
    ) + @(
        Get-ChildItem -LiteralPath (Join-Path $internalDir "polars") -Recurse -File -Filter "polars*.pyd" -Force -ErrorAction SilentlyContinue
    )
    Assert-True ($polarsNativePyds.Count -ge 1) "Missing bundled Polars native runtime (.pyd) in _internal."
    foreach ($pyd in $polarsNativePyds) {
        Assert-True ($pyd.Length -gt 0) "Bundled Polars native runtime is empty: $($pyd.FullName)"
    }
}

function Invoke-ExeSmokeTest([string]$PackageRoot, [string]$SmokeWorkRoot) {
    $exePath = Join-Path $PackageRoot "CS-Scout.exe"
    $smokeLocalAppData = Join-Path $SmokeWorkRoot "localappdata"
    [void][System.IO.Directory]::CreateDirectory($smokeLocalAppData)
    $smokeStartupInfo = Join-Path $SmokeWorkRoot "smoke-startup.json"
    $smokeToken = [guid]::NewGuid().ToString("N")

    $envKeys = @(
        "LOCALAPPDATA",
        "CS_SCOUT_HEADLESS_SMOKE",
        "CS_SCOUT_INSTANCE_ID",
        "CS_SCOUT_STARTUP_INFO",
        "CS_SCOUT_STARTUP_TOKEN"
    )
    $savedEnv = @{}
    foreach ($key in $envKeys) {
        $savedEnv[$key] = [System.Environment]::GetEnvironmentVariable($key, [System.EnvironmentVariableTarget]::Process)
    }

    $process = $null
    try {
        [System.Environment]::SetEnvironmentVariable("LOCALAPPDATA", $smokeLocalAppData, [System.EnvironmentVariableTarget]::Process)
        [System.Environment]::SetEnvironmentVariable("CS_SCOUT_HEADLESS_SMOKE", "1", [System.EnvironmentVariableTarget]::Process)
        [System.Environment]::SetEnvironmentVariable("CS_SCOUT_INSTANCE_ID", "smoke-$smokeToken", [System.EnvironmentVariableTarget]::Process)
        [System.Environment]::SetEnvironmentVariable("CS_SCOUT_STARTUP_INFO", $smokeStartupInfo, [System.EnvironmentVariableTarget]::Process)
        [System.Environment]::SetEnvironmentVariable("CS_SCOUT_STARTUP_TOKEN", $smokeToken, [System.EnvironmentVariableTarget]::Process)

        Write-Host "Running standalone EXE smoke test..." -ForegroundColor Cyan
        $process = Start-Process -FilePath $exePath -WorkingDirectory $PackageRoot -PassThru
        Assert-True ($null -ne $process) "Failed to launch CS-Scout.exe for smoke test."

        $deadline = [System.DateTime]::UtcNow.AddSeconds(30)
        $startup = $null
        while ([System.DateTime]::UtcNow -lt $deadline) {
            if ($process.HasExited) {
                throw "CS-Scout.exe exited prematurely during smoke startup (code=$($process.ExitCode))."
            }
            if (Test-Path -LiteralPath $smokeStartupInfo -PathType Leaf) {
                $rawStartup = [System.IO.File]::ReadAllText($smokeStartupInfo, $Utf8NoBom)
                if (-not [string]::IsNullOrWhiteSpace($rawStartup)) {
                    $startup = $rawStartup | ConvertFrom-Json
                    break
                }
            }
            Start-Sleep -Milliseconds 150
        }

        Assert-True ($null -ne $startup) "CS-Scout.exe did not write startup info within 30 seconds."
        Assert-True (([string]$startup.token) -ceq $smokeToken) "Smoke startup token mismatch."
        $port = [int]$startup.port
        Assert-True ($port -ge 1 -and $port -le 65535) "Invalid smoke server port: $port"
        $baseUri = "http://127.0.0.1:$port"

        $ready = $false
        while ([System.DateTime]::UtcNow -lt $deadline) {
            if ($process.HasExited) {
                throw "CS-Scout.exe exited while waiting for /readyz (code=$($process.ExitCode))."
            }
            try {
                $readyDoc = Invoke-RestMethod -UseBasicParsing -Uri "$baseUri/readyz" -TimeoutSec 2
                if ($null -ne $readyDoc -and $readyDoc.status -eq "ready") {
                    $ready = $true
                    break
                }
            }
            catch {
                Start-Sleep -Milliseconds 200
            }
        }
        Assert-True $ready "CS-Scout.exe /readyz did not become ready within 30 seconds."

        $mapsDoc = Invoke-RestMethod -UseBasicParsing -Uri "$baseUri/api/maps" -TimeoutSec 5
        Assert-True ($null -ne $mapsDoc -and $null -ne $mapsDoc.maps) "/api/maps returned invalid JSON."
        foreach ($mapName in $ExpectedMaps) {
            Assert-True ($mapsDoc.maps -contains $mapName) "/api/maps missing expected map: $mapName"
        }

        $statusResp = Invoke-WebRequest -UseBasicParsing -Uri "$baseUri/api/status" -TimeoutSec 5
        Assert-True ($statusResp.StatusCode -eq 200) "/api/status returned HTTP $($statusResp.StatusCode)"

        $fiveeDoc = Invoke-RestMethod -UseBasicParsing -Uri "$baseUri/api/5e/status" -TimeoutSec 5
        Assert-True ($null -ne $fiveeDoc) "/api/5e/status returned empty response."
        Assert-True ($fiveeDoc.phase -eq "standby") `
            "Expected /api/5e/status phase='standby' (no auto-launch), got '$($fiveeDoc.phase)'."

        $shutdownResp = Invoke-WebRequest `
            -UseBasicParsing `
            -Method Post `
            -Uri "$baseUri/api/local/shutdown" `
            -Headers @{ "X-CS-Scout-Request" = "1" } `
            -TimeoutSec 5
        Assert-True ($shutdownResp.StatusCode -eq 200) "/api/local/shutdown returned HTTP $($shutdownResp.StatusCode)"

        $exited = $process.WaitForExit(15000)
        Assert-True $exited "CS-Scout.exe did not exit within 15 seconds after /api/local/shutdown."
        Assert-True ($process.ExitCode -eq 0) "CS-Scout.exe exited with non-zero code $($process.ExitCode)."

        $runtimeInstanceFile = Join-Path $smokeLocalAppData "CS-Scout\runtime-instance.json"
        Assert-True (-not (Test-Path -LiteralPath $runtimeInstanceFile)) `
            "runtime-instance.json was not cleaned up on shutdown."

        Write-Host "EXE smoke test passed on port $port." -ForegroundColor Green
    }
    catch {
        $smokeLog = Join-Path $smokeLocalAppData "CS-Scout\logs\cs-scout.log"
        if (Test-Path -LiteralPath $smokeLog -PathType Leaf) {
            Write-Warning "--- Smoke test log tail ---"
            Get-Content -LiteralPath $smokeLog -Tail 60 | ForEach-Object { Write-Warning $_ }
        }
        throw
    }
    finally {
        if ($null -ne $process -and -not $process.HasExited) {
            try {
                Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            }
            catch {}
        }
        foreach ($key in $envKeys) {
            [System.Environment]::SetEnvironmentVariable($key, $savedEnv[$key], [System.EnvironmentVariableTarget]::Process)
        }
    }
}

function Assert-ZipArchive(
    [string]$ZipPath,
    [string]$PackageDirectoryName,
    [string]$PackageRoot
) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $expectedEntries = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    $expectedLengths = @{}
    foreach ($file in Get-ChildItem -LiteralPath $PackageRoot -Recurse -File -Force) {
        $rel = Get-ContainedRelativePath $PackageRoot $file.FullName
        $entryName = "$PackageDirectoryName/$rel"
        [void]$expectedEntries.Add($entryName)
        $expectedLengths[$entryName] = $file.Length
    }
    Assert-True ($expectedEntries.Contains("$PackageDirectoryName/CS-Scout.exe")) `
        "ZIP archive must contain $PackageDirectoryName/CS-Scout.exe."

    $seen = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    $archive = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        foreach ($entry in $archive.Entries) {
            $name = $entry.FullName.Replace("\", "/")
            if (-not $name -or $name.EndsWith("/")) {
                throw "Directory or empty ZIP entry is not allowed: $name"
            }
            if ($name.StartsWith("/") -or $name.StartsWith("\") -or $name -match '^[A-Za-z]:') {
                throw "Rooted ZIP entry is not allowed: $name"
            }
            $parts = $name.Split('/')
            if ($parts | Where-Object { $_ -eq "" -or $_ -eq "." -or $_ -eq ".." }) {
                throw "ZIP traversal or ambiguous entry detected: $name"
            }
            if ($parts[0] -cne $PackageDirectoryName) {
                throw "ZIP entry is outside the release root directory: $name"
            }
            if (-not $expectedEntries.Contains($name)) {
                throw "Unexpected ZIP entry: $name"
            }
            if (-not $seen.Add($name)) {
                throw "Duplicate ZIP entry: $name"
            }
            if ($entry.Length -ne $expectedLengths[$name]) {
                throw "ZIP entry size mismatch: $name"
            }
        }
    }
    finally {
        $archive.Dispose()
    }
    Assert-True ($seen.Count -eq $expectedEntries.Count) "ZIP entry count does not match staged release."
}

function Remove-OwnedTemporaryFile([string]$Path, [string]$ExpectedDirectory, [string]$BuildId) {
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path)) {
        return
    }
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    $parent = [System.IO.Path]::GetDirectoryName($fullPath)
    $leaf = [System.IO.Path]::GetFileName($fullPath)
    if (-not [string]::Equals($parent, [System.IO.Path]::GetFullPath($ExpectedDirectory), $PathComparison) -or
        $leaf.IndexOf($BuildId, [System.StringComparison]::Ordinal) -lt 0) {
        throw "Refusing to remove an unowned temporary file: $fullPath"
    }
    [System.IO.File]::Delete($fullPath)
}

function Remove-OwnedStagingDirectory([string]$Path, [string]$ExpectedParent, [string]$BuildId) {
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path)) {
        return
    }
    $fullPath = [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
    $parent = [System.IO.Path]::GetDirectoryName($fullPath)
    $leaf = [System.IO.Path]::GetFileName($fullPath)
    $expectedLeaf = "cs-scout-windows-release-$BuildId"
    if (-not [string]::Equals($parent, [System.IO.Path]::GetFullPath($ExpectedParent).TrimEnd("\", "/"), $PathComparison) -or
        -not [string]::Equals($leaf, $expectedLeaf, [System.StringComparison]::Ordinal)) {
        throw "Refusing to remove an unowned staging directory: $fullPath"
    }
    Remove-Item -LiteralPath $fullPath -Recurse -Force
}

function Publish-ArtifactSet([array]$Artifacts, [string]$BuildId) {
    Assert-True ($Artifacts.Count -gt 0) "No release artifacts were supplied for publication."
    $states = @()
    $finalPaths = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)

    foreach ($artifact in $Artifacts) {
        $temporaryPath = [System.IO.Path]::GetFullPath([string]$artifact.Temporary)
        $finalPath = [System.IO.Path]::GetFullPath([string]$artifact.Final)
        Assert-True (Test-Path -LiteralPath $temporaryPath -PathType Leaf) `
            "Temporary release artifact is missing: $temporaryPath"
        Assert-True (-not (Test-Path -LiteralPath $finalPath -PathType Container)) `
            "Release artifact destination is a directory: $finalPath"
        Assert-True ($finalPaths.Add($finalPath)) "Duplicate final release artifact path: $finalPath"

        $temporaryParent = [System.IO.Path]::GetDirectoryName($temporaryPath)
        $finalParent = [System.IO.Path]::GetDirectoryName($finalPath)
        Assert-True ([string]::Equals($temporaryParent, $finalParent, $PathComparison)) `
            "Temporary and final artifacts must share a directory for atomic publication."

        $backupPath = "$finalPath.$BuildId.backup"
        Assert-True (-not (Test-Path -LiteralPath $backupPath)) "Unexpected backup path already exists: $backupPath"
        $states += [pscustomobject]@{
            Temporary = $temporaryPath
            Final = $finalPath
            Backup = $backupPath
            BackedUp = $false
            Published = $false
        }
    }

    try {
        foreach ($state in $states) {
            if (Test-Path -LiteralPath $state.Final -PathType Leaf) {
                [System.IO.File]::Move($state.Final, $state.Backup)
                $state.BackedUp = $true
            }
        }
        foreach ($state in $states) {
            [System.IO.File]::Move($state.Temporary, $state.Final)
            $state.Published = $true
        }
    }
    catch {
        for ($index = $states.Count - 1; $index -ge 0; $index--) {
            $state = $states[$index]
            if ($state.Published -and (Test-Path -LiteralPath $state.Final -PathType Leaf)) {
                [System.IO.File]::Delete($state.Final)
            }
        }
        for ($index = $states.Count - 1; $index -ge 0; $index--) {
            $state = $states[$index]
            if ($state.BackedUp -and (Test-Path -LiteralPath $state.Backup -PathType Leaf)) {
                [System.IO.File]::Move($state.Backup, $state.Final)
            }
        }
        throw
    }

    foreach ($state in $states) {
        if ($state.BackedUp) {
            try {
                [System.IO.File]::Delete($state.Backup)
            }
            catch {
                Write-Warning "Could not remove obsolete artifact backup: $($state.Backup)"
            }
        }
    }
}

$buildId = [guid]::NewGuid().ToString("N")
$temporaryRoot = $null
$temporaryZip = $null
$temporaryPerFileChecksum = $null
$temporaryChecksumSums = $null
$outputRoot = $null
$published = $false

try {
    $semverIdentifier = '(?:(?:0|[1-9][0-9]*)|(?:[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))'
    $semverPattern = "^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-$semverIdentifier(?:\.$semverIdentifier)*)?$"
    if ($Version -notmatch $semverPattern) {
        throw "Version must be a canonical semantic version, optionally with a prerelease suffix (for example, 2.5.0-alpha.4)."
    }
    if (-not [string]::Equals($Version, $ExpectedReleaseVersion, [System.StringComparison]::Ordinal)) {
        throw "This release definition is locked to v$ExpectedReleaseVersion; requested v$Version."
    }

    if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
        $ProjectRoot = Split-Path -Parent $PSScriptRoot
    }
    $sourceRoot = Get-NormalizedFullPath $ProjectRoot
    Assert-True (Test-Path -LiteralPath $sourceRoot -PathType Container) "Project root does not exist: $sourceRoot"
    Assert-NoReparsePoint $sourceRoot $sourceRoot

    if ([string]::IsNullOrWhiteSpace($OutputDirectory)) {
        $OutputDirectory = Join-Path $sourceRoot "dist"
    }
    $outputRoot = Get-NormalizedFullPath $OutputDirectory $sourceRoot
    if (Test-Path -LiteralPath $outputRoot -PathType Leaf) {
        throw "Output directory path is an existing file: $outputRoot"
    }
    [void][System.IO.Directory]::CreateDirectory($outputRoot)
    $outputItem = Get-Item -LiteralPath $outputRoot -Force
    Assert-True (($outputItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) `
        "Output directory may not be a link or junction: $outputRoot"

    $packageDirectoryName = "CS-Scout-v$Version"
    $archiveName = "CS-Scout-Windows-x64-v$Version.zip"
    $perFileChecksumName = "$archiveName.sha256"
    $checksumSumsName = "SHA256SUMS.txt"
    $finalZip = Join-Path $outputRoot $archiveName
    $finalPerFileChecksum = Join-Path $outputRoot $perFileChecksumName
    $finalChecksumSums = Join-Path $outputRoot $checksumSumsName
    $temporaryZip = Join-Path $outputRoot ".$archiveName.$buildId.tmp"
    $temporaryPerFileChecksum = Join-Path $outputRoot ".$perFileChecksumName.$buildId.tmp"
    $temporaryChecksumSums = Join-Path $outputRoot ".$checksumSumsName.$buildId.tmp"

    foreach ($path in @($temporaryZip, $temporaryPerFileChecksum, $temporaryChecksumSums)) {
        Assert-True (-not (Test-Path -LiteralPath $path)) "Temporary output path already exists: $path"
    }

    $systemTemp = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd("\", "/")
    $temporaryRoot = Join-Path $systemTemp "cs-scout-windows-release-$buildId"
    Assert-True (-not (Test-Path -LiteralPath $temporaryRoot)) "Unique staging directory already exists: $temporaryRoot"
    [void][System.IO.Directory]::CreateDirectory($temporaryRoot)
    $stagingParent = Join-Path $temporaryRoot "stage"
    $packageRoot = Join-Path $stagingParent $packageDirectoryName
    $pyInstallerDist = Join-Path $temporaryRoot "pyi-dist"
    $pyInstallerWork = Join-Path $temporaryRoot "pyi-work"
    $smokeWorkRoot = Join-Path $temporaryRoot "smoke"
    foreach ($dir in @($stagingParent, $pyInstallerDist, $pyInstallerWork, $smokeWorkRoot)) {
        [void][System.IO.Directory]::CreateDirectory($dir)
    }

    Write-Host "Building standalone $archiveName via PyInstaller..." -ForegroundColor Cyan

    $rootReadme = Join-Path $sourceRoot "README.md"
    $playerReadme = Join-Path $sourceRoot "windows\README-PLAYER-ZH.md"
    $indexTemplate = Join-Path $sourceRoot "server\templates\index.html"
    $licenseFile = Join-Path $sourceRoot "LICENSE"
    $securityFile = Join-Path $sourceRoot "SECURITY.md"
    $noticesFile = Join-Path $sourceRoot "THIRD_PARTY_NOTICES.md"
    $icoFile = Join-Path $sourceRoot "windows\cs-scout.ico"
    $specFile = Join-Path $sourceRoot "windows\cs-scout.spec"

    foreach ($path in @(
        $rootReadme, $playerReadme, $indexTemplate, $licenseFile,
        $securityFile, $noticesFile, $icoFile, $specFile
    )) {
        Assert-True (Test-Path -LiteralPath $path -PathType Leaf) "Required build file is missing: $path"
    }
    Assert-True ((Read-Utf8Text $rootReadme) -match '(?m)^# CS-Scout ') `
        "README.md does not identify CS-Scout."
    Assert-True ((Read-Utf8Text $playerReadme).Length -gt 0) `
        "Windows player guide is empty."
    Assert-True ((Read-Utf8Text $indexTemplate).Contains("<title>CS-Scout")) `
        "Web UI title does not identify CS-Scout."
    Assert-IcoFile $icoFile

    $requirementsPath = Join-Path $sourceRoot "server\requirements-runtime.txt"
    Assert-True (Test-Path -LiteralPath $requirementsPath -PathType Leaf) `
        "Pinned runtime requirements are missing: $requirementsPath"
    Assert-RuntimeRequirements $requirementsPath

    $perfectWorldRequirementsPath = Join-Path $sourceRoot "perfectworld_experiment\requirements.txt"
    Assert-True (Test-Path -LiteralPath $perfectWorldRequirementsPath -PathType Leaf) `
        "Pinned Perfect World requirements are missing: $perfectWorldRequirementsPath"
    Assert-PerfectWorldRequirements $perfectWorldRequirementsPath

    $buildRequirementsPath = Join-Path $sourceRoot "windows\requirements-build.txt"
    Assert-True (Test-Path -LiteralPath $buildRequirementsPath -PathType Leaf) `
        "Pinned build requirements are missing: $buildRequirementsPath"
    Assert-BuildRequirements $buildRequirementsPath

    foreach ($mapName in $ExpectedMaps) {
        $metaPath = Join-Path $sourceRoot "server\data\maps\$mapName\meta.json"
        $radarPath = Join-Path $sourceRoot "server\data\maps\$mapName\radar.png"
        Assert-True (Test-Path -LiteralPath $metaPath -PathType Leaf) "Missing map metadata: $mapName"
        Assert-True (Test-Path -LiteralPath $radarPath -PathType Leaf) "Missing map radar: $mapName"
        Assert-MapMetadata $metaPath $mapName
        Assert-PngFile $radarPath
    }
    foreach ($iconFile in $ExpectedIconFiles) {
        $iconPath = Join-Path $sourceRoot "radar\icons\$iconFile"
        Assert-True (Test-Path -LiteralPath $iconPath -PathType Leaf) "Missing grenade icon: $iconFile"
        Assert-True ((Read-Utf8Text $iconPath) -match '(?i)<svg\b') "Grenade icon is not valid SVG: $iconFile"
    }
    Assert-WebPFile (Join-Path $sourceRoot "server\static\logo.webp")

    Assert-NoEmbeddedSecrets @(
        (Join-Path $sourceRoot "server"),
        (Join-Path $sourceRoot "perfectworld_experiment"),
        (Join-Path $sourceRoot "windows"),
        $licenseFile,
        $securityFile,
        $noticesFile,
        $rootReadme
    ) $sourceRoot

    $bridgeSource = Join-Path $sourceRoot "perfectworld_experiment\native\PwaSwapBridge.cs"
    $bridgeOutDir = Join-Path $sourceRoot "perfectworld_experiment\native\bin"
    $bridgeOut = Join-Path $bridgeOutDir "PwaSwapBridge.exe"
    Assert-True (Test-Path -LiteralPath $bridgeSource -PathType Leaf) "Missing PwaSwapBridge.cs: $bridgeSource"
    [void][System.IO.Directory]::CreateDirectory($bridgeOutDir)
    $cscPath = Resolve-CscCompiler
    Write-Host "Pre-compiling PwaSwapBridge.exe (x86) via $cscPath..." -ForegroundColor Cyan
    & $cscPath /nologo /target:exe /platform:x86 /optimize+ "/out:$bridgeOut" "$bridgeSource"
    Assert-True ($LASTEXITCODE -eq 0) "Failed to compile PwaSwapBridge.exe (exit code $LASTEXITCODE)."
    Assert-True (Test-Path -LiteralPath $bridgeOut -PathType Leaf) "Compiled PwaSwapBridge.exe not found: $bridgeOut"
    Assert-X86Executable $bridgeOut

    $pythonExe = Resolve-BuildPython $sourceRoot $PythonExecutable
    Write-Host "Using Python: $pythonExe" -ForegroundColor Cyan
    & $pythonExe -m PyInstaller --version | Out-Null
    Assert-True ($LASTEXITCODE -eq 0) "PyInstaller is not installed in $pythonExe. Install windows\requirements-build.txt first."

    & $pythonExe -m PyInstaller `
        --noconfirm `
        --clean `
        --distpath $pyInstallerDist `
        --workpath $pyInstallerWork `
        $specFile
    Assert-True ($LASTEXITCODE -eq 0) "PyInstaller build failed with exit code $LASTEXITCODE."

    $builtDir = Join-Path $pyInstallerDist "CS-Scout"
    Assert-True (Test-Path -LiteralPath (Join-Path $builtDir "CS-Scout.exe") -PathType Leaf) `
        "PyInstaller did not produce CS-Scout.exe in $builtDir"

    Write-Host "Staging $packageDirectoryName..." -ForegroundColor Cyan
    [System.IO.Directory]::Move($builtDir, $packageRoot)

    [System.IO.File]::Copy($playerReadme, (Join-Path $packageRoot "README-PLAYER-ZH.md"), $true)
    [System.IO.File]::Copy($licenseFile, (Join-Path $packageRoot "LICENSE"), $true)
    [System.IO.File]::Copy($securityFile, (Join-Path $packageRoot "SECURITY.md"), $true)
    [System.IO.File]::Copy($noticesFile, (Join-Path $packageRoot "THIRD_PARTY_NOTICES.md"), $true)

    Assert-StagedExeRelease $packageRoot
    Invoke-ExeSmokeTest $packageRoot $smokeWorkRoot

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $stagingParent,
        $temporaryZip,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )
    Assert-True ((Get-Item -LiteralPath $temporaryZip -Force).Length -gt 0) "Generated ZIP is empty."
    Assert-ZipArchive $temporaryZip $packageDirectoryName $packageRoot

    $hash = (Get-FileHash -LiteralPath $temporaryZip -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-True ($hash -match '^[0-9a-f]{64}$') "Generated SHA256 value is invalid."
    $checksumLine = "$hash  $archiveName`r`n"
    [System.IO.File]::WriteAllText(
        $temporaryPerFileChecksum,
        $checksumLine,
        (New-Object System.Text.UTF8Encoding($false))
    )
    [System.IO.File]::WriteAllText(
        $temporaryChecksumSums,
        $checksumLine,
        (New-Object System.Text.UTF8Encoding($false))
    )
    foreach ($checksumPath in @($temporaryPerFileChecksum, $temporaryChecksumSums)) {
        $checksumText = [System.IO.File]::ReadAllText($checksumPath, $Utf8NoBom)
        Assert-True ($checksumText -ceq $checksumLine) "SHA256 sidecar verification failed: $checksumPath"
    }

    $artifacts = @(
        [pscustomobject]@{ Temporary = $temporaryZip; Final = $finalZip },
        [pscustomobject]@{ Temporary = $temporaryPerFileChecksum; Final = $finalPerFileChecksum },
        [pscustomobject]@{ Temporary = $temporaryChecksumSums; Final = $finalChecksumSums }
    )
    Publish-ArtifactSet $artifacts $buildId
    $published = $true

    $publishedHash = (Get-FileHash -LiteralPath $finalZip -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-True ($publishedHash -ceq $hash) "Published ZIP hash changed after the atomic move."

    Write-Host "Windows release built successfully." -ForegroundColor Green
    Write-Host "ZIP:        $finalZip"
    Write-Host "SHA256:     $finalPerFileChecksum"
    Write-Host "Checksums:  $finalChecksumSums"
    Write-Host "Hash:       $hash"
}
finally {
    try {
        if ($null -ne $temporaryZip -and $null -ne $outputRoot) {
            Remove-OwnedTemporaryFile $temporaryZip $outputRoot $buildId
        }
        if ($null -ne $temporaryPerFileChecksum -and $null -ne $outputRoot) {
            Remove-OwnedTemporaryFile $temporaryPerFileChecksum $outputRoot $buildId
        }
        if ($null -ne $temporaryChecksumSums -and $null -ne $outputRoot) {
            Remove-OwnedTemporaryFile $temporaryChecksumSums $outputRoot $buildId
        }
    }
    catch {
        Write-Warning "Could not remove a release temporary file: $($_.Exception.Message)"
    }

    try {
        if ($null -ne $temporaryRoot) {
            $systemTempForCleanup = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd("\", "/")
            Remove-OwnedStagingDirectory $temporaryRoot $systemTempForCleanup $buildId
        }
    }
    catch {
        Write-Warning "Could not remove the release staging directory: $($_.Exception.Message)"
    }

    if (-not $published) {
        Write-Verbose "Release build did not publish new artifacts. Existing final artifacts, if any, were preserved."
    }
}
