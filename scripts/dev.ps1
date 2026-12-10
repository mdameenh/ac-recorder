<#
.SYNOPSIS
  Development environment: create .venv if needed, install requirements, activate it.

.DESCRIPTION
  Dot-source it so the activation stays in your current PowerShell session:

      . .\scripts\dev.ps1

  Running it without the leading dot still prepares .venv, but cannot activate it for you.
  Packages are installed again only when requirements-dev.txt changes.
  If PowerShell refuses to run scripts, allow it for this window only:

      Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
#>

$devRoot  = Split-Path -Parent $PSScriptRoot
$devVenv  = Join-Path $devRoot '.venv'
$devPy    = Join-Path $devVenv 'Scripts\python.exe'
$devReq   = Join-Path $devRoot 'requirements-dev.txt'
$devStamp = Join-Path $devVenv '.requirements.sha256'
$devDotSourced = $MyInvocation.InvocationName -eq '.'
$devOldPref = $ErrorActionPreference
$ErrorActionPreference = 'Stop'

try {
    if (-not (Test-Path $devPy)) {
        $launcher = $null
        foreach ($candidate in @('py', 'python')) {
            if (Get-Command $candidate -ErrorAction SilentlyContinue) { $launcher = $candidate; break }
        }
        if (-not $launcher) { throw 'Python 3.10+ was not found. Install it from python.org and try again.' }
        Write-Host "dev: creating .venv"
        if ($launcher -eq 'py') { & py -3 -m venv $devVenv } else { & python -m venv $devVenv }
        if ($LASTEXITCODE -ne 0) { throw 'could not create .venv' }
    }

    $want = (Get-FileHash -Algorithm SHA256 $devReq).Hash
    $have = if (Test-Path $devStamp) { (Get-Content $devStamp -Raw).Trim() } else { '' }
    if ($want -ne $have) {
        Write-Host "dev: installing requirements-dev.txt"
        & $devPy -m pip install --quiet --disable-pip-version-check --upgrade pip
        if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed' }
        & $devPy -m pip install --disable-pip-version-check -r $devReq
        if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
        Set-Content -Path $devStamp -Value $want
    }

    if ($devDotSourced) {
        & (Join-Path $devVenv 'Scripts\Activate.ps1')
        Write-Host "dev: .venv active ($(& python --version)). Try: python -m pytest -q"
    } else {
        Write-Host 'dev: .venv is ready. Activate it with:  . .\scripts\dev.ps1'
    }
}
catch {
    Write-Host "dev: $($_.Exception.Message)" -ForegroundColor Red
}
finally {
    $ErrorActionPreference = $devOldPref
    Remove-Variable devRoot, devVenv, devPy, devReq, devStamp, devDotSourced, devOldPref -ErrorAction SilentlyContinue
}
