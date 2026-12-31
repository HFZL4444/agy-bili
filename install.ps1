# One-line Windows installer for agy-bili v1.0+ (Google Antigravity plugin & MCP server)
# Usage: irm https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.ps1 | iex
# Works even when Git for Windows is NOT installed (automatically falls back to official GitHub ZIP).

$ErrorActionPreference = "Stop"

$repoUrl = "https://github.com/HFZL4444/agy-bili.git"
$zipUrl = "https://github.com/HFZL4444/agy-bili/archive/refs/heads/main.zip"
$installDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\agy-bili"

function Find-Python310Plus {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in @("-3.12", "-3.11", "-3.13", "-3.10", "-3")) {
            try {
                $exe = (& py $v -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null).Trim()
                if ($exe -and (Test-Path $exe)) { return $exe }
            } catch {}
        }
    }
    foreach ($cmd in @("python", "python3")) {
        $c = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($c) {
            try {
                $ok = (& $c.Source -c "import sys; print('OK' if sys.version_info >= (3, 10) else '')" 2>$null).Trim()
                if ($ok -eq "OK") { return $c.Source }
            } catch {}
        }
    }
    throw "Python 3.10+ is required on PATH. Install Python from https://www.python.org/downloads/"
}

$pyExe = Find-Python310Plus
Write-Host "Using Python: $pyExe" -ForegroundColor Cyan

$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("agy-bili-install-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null

try {
    $srcDir = Join-Path $tmpRoot "agy-bili"
    if (Get-Command git -ErrorAction SilentlyContinue) {
        Write-Host "Cloning agy-bili via git..." -ForegroundColor Cyan
        & git clone --depth 1 $repoUrl $srcDir
        if ($LASTEXITCODE -ne 0) { throw "git clone failed." }
    } else {
        Write-Host "Git not found; downloading official GitHub ZIP archive..." -ForegroundColor Cyan
        $zipFile = Join-Path $tmpRoot "agy-bili-main.zip"
        Invoke-WebRequest -UseBasicParsing -Uri $zipUrl -OutFile $zipFile
        Expand-Archive -Path $zipFile -DestinationPath $tmpRoot -Force
        $extracted = Get-ChildItem -Path $tmpRoot -Directory | Where-Object { $_.Name -like "agy-bili*" } | Select-Object -First 1
        if (-not $extracted) { throw "Failed to unpack agy-bili archive." }
        $srcDir = $extracted.FullName
    }

    & $pyExe (Join-Path $srcDir "scripts\install.py") install --python $pyExe --target $installDir
    if ($LASTEXITCODE -ne 0) { throw "agy-bili installation failed." }
} finally {
    if (Test-Path $tmpRoot) {
        Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue
    }
}

$cliExe = Join-Path $installDir ".venv\Scripts\agy-bili.exe"
$mcpExe = Join-Path $installDir ".venv\Scripts\agy-bili-mcp.exe"
Write-Host "`nDone! agy-bili is installed and ready in Google Antigravity." -ForegroundColor Green
Write-Host "Sign in once via QR scan (or use the Antigravity AGY Bili sidebar):" -ForegroundColor Yellow
Write-Host "  `"$cliExe`" login" -ForegroundColor Yellow
if (Get-Command claude -ErrorAction SilentlyContinue) {
    Write-Host "Optional Claude Code registration: claude mcp add agy-bili -- `"$mcpExe`"" -ForegroundColor DarkCyan
}
if (Get-Command codex -ErrorAction SilentlyContinue) {
    Write-Host "Optional Codex CLI registration  : codex mcp add agy-bili -- `"$mcpExe`"" -ForegroundColor DarkCyan
}
