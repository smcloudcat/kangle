param(
    [Parameter(Mandatory = $true)][string]$VcpkgRoot,
    [Parameter(Mandatory = $true)][string]$Metadata
)

$ErrorActionPreference = 'Stop'
$sourceRoot = Split-Path $PSScriptRoot -Parent
$pin = Get-Content -LiteralPath (Join-Path $sourceRoot 'deps/windows-ci.json') -Raw | ConvertFrom-Json
$VcpkgRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($VcpkgRoot)
if (!(Test-Path -LiteralPath $VcpkgRoot)) {
    & git clone --filter=blob:none --no-checkout $pin.repository $VcpkgRoot
    if ($LASTEXITCODE -ne 0) { throw 'vcpkg clone failed' }
    & git -C $VcpkgRoot checkout --detach $pin.revision
    if ($LASTEXITCODE -ne 0) { throw 'vcpkg pinned checkout failed' }
}
$revision = & git -C $VcpkgRoot rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -ne $pin.revision) { throw 'vcpkg revision does not match deps/windows-ci.json' }
$changes = & git -C $VcpkgRoot status --porcelain --untracked-files=no
if ($LASTEXITCODE -ne 0 -or $changes) { throw 'vcpkg tracked sources must be clean' }
$vcpkg = Join-Path $VcpkgRoot 'vcpkg.exe'
if (!(Test-Path -LiteralPath $vcpkg -PathType Leaf)) {
    & (Join-Path $VcpkgRoot 'bootstrap-vcpkg.bat') -disableMetrics
    if ($LASTEXITCODE -ne 0) { throw 'vcpkg bootstrap failed' }
}
$packages = @($pin.packages)
& $vcpkg install @packages --triplet $pin.triplet --classic --disable-metrics
if ($LASTEXITCODE -ne 0) { throw 'Windows CI dependencies failed to build' }
$sdk = Join-Path $VcpkgRoot "installed/$($pin.triplet)"
$Metadata = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Metadata)
New-Item -ItemType Directory -Force (Split-Path $Metadata -Parent) | Out-Null
[ordered]@{
    schema_version = 1
    repository = $pin.repository
    revision = $revision
    triplet = $pin.triplet
    packages = $packages
    sdk = $sdk
    vcpkg_sha256 = (Get-FileHash -LiteralPath $vcpkg -Algorithm SHA256).Hash.ToLowerInvariant()
    installed_status_sha256 = (Get-FileHash -LiteralPath (Join-Path $VcpkgRoot 'installed/vcpkg/status') -Algorithm SHA256).Hash.ToLowerInvariant()
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Metadata -Encoding UTF8
Write-Output $sdk
