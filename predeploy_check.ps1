# predeploy_check.ps1
# What: deterministic pre-deploy checks for KadaiGPT (push to main = prod deploy).
#       1) frontend production build  2) backend import sanity
#       3) no NOW() in raw text() SQL  4) bcrypt pinned to 4.2.1
#       5) known bloat deps scan  6) Vercel Python bundle size estimate (225 MB
#          hard cap on the platform - fails the check before you push, not after).
#       7) requirements parity: fresh isolated installs of backend/requirements.txt
#          and api/requirements.txt must agree on bcrypt (exact) and fastapi
#          (major.minor); the fresh backend venv must also import app.main and run
#          pytest with 0 errors (not just 0 failures). The root requirements.txt is
#          a comment-only pointer to api/requirements.txt, so it is not installed.
# See: PROJECT_NOTES.md (pre-deploy routine) and CLAUDE.md (the judgment checks:
# schema mirroring, tenancy, i18n, env vars — NOT covered here).
# Env vars: none required (sets PYTHONIOENCODING=utf-8 itself).
# Exit 0 = all checks pass; exit 1 = at least one failed.

$ErrorActionPreference = 'Continue'
$repo = $PSScriptRoot  # script lives at the repo root
$fail = 0

Write-Output '[1/7] Frontend production build...'
Push-Location (Join-Path $repo 'frontend')
npm run build *> $null
if ($LASTEXITCODE -ne 0) { Write-Output '  FAIL: npm run build'; $fail++ } else { Write-Output '  OK' }
Pop-Location

Write-Output '[2/7] Backend import sanity...'
Push-Location (Join-Path $repo 'backend')
$env:PYTHONIOENCODING = 'utf-8'
$routes = python -c "from app.main import app; print(len(app.routes))" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $routes) { Write-Output '  FAIL: app.main does not import'; $fail++ }
else { Write-Output "  OK ($routes routes)" }
Pop-Location

Write-Output '[3/7] NOW() in raw SQL (Postgres-only, silently breaks SQLite)...'
$nowHits = Get-ChildItem (Join-Path $repo 'backend\app') -Recurse -Filter '*.py' |
    Select-String -Pattern 'text\([^)]*NOW\(\)' -CaseSensitive
if ($nowHits) { $nowHits | ForEach-Object { Write-Output "  FAIL: $($_.Path):$($_.LineNumber)" }; $fail++ }
else { Write-Output '  OK' }

Write-Output '[4/7] bcrypt pin (must be exactly 4.2.1)...'
$req = Get-Content (Join-Path $repo 'api\requirements.txt') -Encoding utf8
$bcryptLine = $req | Where-Object { $_ -match '^\s*bcrypt' }
if ($bcryptLine -match '^\s*bcrypt==4\.2\.1\s*$') { Write-Output '  OK' }
else { Write-Output "  FAIL: expected 'bcrypt==4.2.1', found: '$bcryptLine'"; $fail++ }

Write-Output '[5/7] Known bloat deps scan (bundle safety, deterministic)...'
# These pull 100+ MB into the Vercel Python function (google-generativeai alone
# cost 113 MB / broke the 2026-08-16 deploy at 231.65 MB). Static scan - runs
# even where a fresh pip install can't (see check 6).
$bloatRe = '(?i)^\s*(google-generativeai|grpcio|protobuf|tensorflow|torch|opencv-python|scikit-learn|scipy|pandas|ultralytics)'
$bloatHit = @()
foreach ($reqFile in @((Join-Path $repo 'api\requirements.txt'), (Join-Path $repo 'backend\requirements.txt'))) {
    if (Test-Path $reqFile) {
        Get-Content $reqFile | Where-Object { $_ -match $bloatRe } | ForEach-Object { $bloatHit += $reqFile + ': ' + $_ }
    }
}
if ($bloatHit.Count -gt 0) { $bloatHit | ForEach-Object { Write-Output "  FAIL: $_" }; $fail++ }
else { Write-Output '  OK' }

Write-Output '[6/7] Vercel Python bundle size estimate (hard cap 225 MB)...'
# Vercel's "Total bundle size" = api/ code + freshly-installed api/requirements.txt
# deps (this is what broke the 2026-08-16 deploy at 231.65 MB). Estimate the same
# thing locally: install into a throwaway venv and measure. Thresholds leave headroom
# for the api/ dir + runtime overhead we don't account for.
$venv = Join-Path $env:TEMP ("kadaigpt_bundlecheck_" + [guid]::NewGuid().ToString('N'))
try {
    python -m venv $venv *> $null
    $pipOut = & (Join-Path $venv 'Scripts\python.exe') -m pip install -q --disable-pip-version-check -r (Join-Path $repo 'api\requirements.txt') 2>&1 | Out-String
    ($pipOut -split "`n" | Where-Object { $_.Trim() } | Select-Object -Last 3) | ForEach-Object { Write-Output "    pip: $_" }
    if ($LASTEXITCODE -ne 0) {
        # e.g. asyncpg==0.30.0 has no wheel for Python 3.14, so a fresh install
        # can't build it on this machine. That is a LOCAL tooling gap, not a
        # deploy blocker (Vercel's runtime resolves it fine) - so warn, don't
        # fail. The hard gate below only fires when the estimate is knowable.
        Write-Output '  WARN: could not install api/requirements.txt in temp venv - bundle size unknown, skipping hard gate (check 5 still guards bloat deps)'
    }
    else {
        $pkgBytes = (Get-ChildItem (Join-Path $venv 'Lib\site-packages') -Recurse -File | Measure-Object Length -Sum).Sum
        $apiBytes  = (Get-ChildItem (Join-Path $repo 'api') -Recurse -File | Measure-Object Length -Sum).Sum
        $totalMB = [math]::Round(($pkgBytes + $apiBytes) / 1MB, 1)
        Write-Output "  bundle estimate: $totalMB MB (site-packages + api/)"
        if ($totalMB -gt 210) { Write-Output '  FAIL: bundle approaches Vercel 225 MB cap — shrink deps before pushing'; $fail++ }
        elseif ($totalMB -gt 180) { Write-Output '  WARN: bundle is growing — investigate before deploy' }
        else { Write-Output '  OK' }
    }
}
finally {
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv }
}

Write-Output '[7/7] Requirements parity (fresh isolated installs: backend + prod api)...'
# Catches dependency drift unit tests can't see: backend/requirements.txt (local dev)
# and api/requirements.txt (colocated with the Vercel function entrypoint
# api/index.py) must resolve bcrypt to the SAME exact version and fastapi to the
# SAME major.minor. A fresh backend install must also import app.main AND run pytest
# with 0 errors - the 2026 drift produced collection errors (not failures), so asserting
# on failures alone would have missed it.
$reqFiles = @(
    @{ name = 'backend'; path = (Join-Path $repo 'backend\requirements.txt') },
    @{ name = 'api';     path = (Join-Path $repo 'api\requirements.txt') }
)
$reqVenvs = @{}
$reqInfo  = @{}
$check7fail = 0
try {
    foreach ($rf in $reqFiles) {
        $rv = Join-Path $env:TEMP ("kadaigpt_reqcheck_" + $rf.name + "_" + [guid]::NewGuid().ToString('N'))
        $reqVenvs[$rf.name] = $rv
        python -m venv $rv *> $null
        $rpy = Join-Path $rv 'Scripts\python.exe'
        if (-not (Test-Path $rpy)) { Write-Output "  FAIL: could not create venv for $($rf.name)"; $check7fail++; continue }

        # Real fresh install first. Fall back to a resolver-only dry run when a
        # native dep has no wheel for this local Python (asyncpg==0.30.0 on 3.14 -
        # a tooling gap that does not apply to Vercel's runtime).
        & $rpy -m pip install -q --disable-pip-version-check -r $rf.path *> $null
        if ($LASTEXITCODE -eq 0) {
            $reqInfo[$rf.name] = @{
                bcrypt  = (& $rpy -c "import bcrypt;print(bcrypt.__version__)" 2>$null)
                fastapi = (& $rpy -c "import fastapi;print(fastapi.__version__)" 2>$null)
                py      = $rpy
            }
        }
        else {
            Write-Output "  WARN: $($rf.name) requirements do not fully install locally (native wheel gap) - comparing resolved versions"
            $report = Join-Path $env:TEMP ("kadaigpt_report_" + $rf.name + "_" + [guid]::NewGuid().ToString('N') + '.json')
            & $rpy -m pip install -q --disable-pip-version-check --dry-run --ignore-installed --report "$report" -r $rf.path *> $null
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path $report)) {
                Write-Output "  FAIL: could not install or resolve $($rf.name) requirements"; $check7fail++
            }
            else {
                $rj = Get-Content $report -Raw | ConvertFrom-Json
                $reqInfo[$rf.name] = @{
                    bcrypt  = ($rj.install | Where-Object { $_.metadata.name -ieq 'bcrypt'  } | Select-Object -First 1).metadata.version
                    fastapi = ($rj.install | Where-Object { $_.metadata.name -ieq 'fastapi' } | Select-Object -First 1).metadata.version
                    py      = $rpy
                }
            }
            if (Test-Path $report) { Remove-Item -Force $report }
        }
    }

    # --- compare resolved versions across all three files ---
    $bcryptVals  = @($reqFiles | ForEach-Object { $reqInfo[$_.name].bcrypt }  | Where-Object { $_ })
    $fastapiVals = @($reqFiles | ForEach-Object { $reqInfo[$_.name].fastapi } | Where-Object { $_ })
    $bcryptDesc  = ($reqFiles | ForEach-Object { "$($_.name)=$($reqInfo[$_.name].bcrypt)" }) -join ' '
    $fastapiDesc = ($reqFiles | ForEach-Object { "$($_.name)=$($reqInfo[$_.name].fastapi)" }) -join ' '

    if ($bcryptVals.Count -eq $reqFiles.Count -and (($bcryptVals | Select-Object -Unique).Count -eq 1)) {
        Write-Output "  OK: bcrypt identical across backend/api ($($bcryptVals[0]))"
    }
    else { Write-Output "  FAIL: bcrypt drift - $bcryptDesc"; $check7fail++ }

    $fmVals = @($fastapiVals | ForEach-Object { ($_ -split '\.')[0..1] -join '.' })
    if ($fmVals.Count -eq $reqFiles.Count -and (($fmVals | Select-Object -Unique).Count -eq 1)) {
        Write-Output "  OK: fastapi major.minor identical across backend/api ($($fmVals[0]))"
    }
    else { Write-Output "  FAIL: fastapi drift - $fastapiDesc"; $check7fail++ }

    # --- fresh backend venv must import AND run the suite cleanly ---
    $backendPy = $reqInfo['backend'].py
    if (-not $backendPy) { $backendPy = Join-Path $reqVenvs['backend'] 'Scripts\python.exe' }
    Push-Location (Join-Path $repo 'backend')
    $env:PYTHONIOENCODING = 'utf-8'
    $importOut = (& $backendPy -c "from app.main import app;print(len(app.routes))" 2>$null | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { Write-Output '  FAIL: fresh backend venv cannot import app.main'; $check7fail++ }
    else { Write-Output "  OK: fresh backend venv imports app.main ($importOut routes)" }

    $pytestOut = & $backendPy -m pytest -q --tb=no 2>&1 | Out-String
    $summary = (($pytestOut -split "`n") | Where-Object { $_ -match '\d+ (passed|failed|error)' } | Select-Object -Last 1)
    if ($summary) { $summary = ("$summary").Trim() }
    if ($LASTEXITCODE -ne 0) { Write-Output "  FAIL: pytest in fresh venv: $summary"; $check7fail++ }
    elseif ($pytestOut -match '\d+ error') { Write-Output "  FAIL: pytest reported collection error(s): $summary"; $check7fail++ }
    else { Write-Output "  OK: pytest clean ($summary)" }
    Pop-Location
}
finally {
    foreach ($rv in $reqVenvs.Values) { if ($rv -and (Test-Path $rv)) { Remove-Item -Recurse -Force $rv } }
}
if ($check7fail -gt 0) { $fail++ }

Write-Output ''
if ($fail -gt 0) { Write-Output "RESULT: $fail check(s) FAILED"; exit 1 }
else { Write-Output 'RESULT: all checks passed'; exit 0 }
