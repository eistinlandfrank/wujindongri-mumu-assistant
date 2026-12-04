param([string]$OutputRoot="release",[switch]$SkipRuntime)
$ErrorActionPreference="Stop"
$repo=Split-Path $PSScriptRoot -Parent
Set-Location $repo
$OutputRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputRoot)
$versionMatch=[regex]::Match((Get-Content 'src/wjdr_backend.py' -Raw),'(?m)^APP_VERSION = "(\d+\.\d+\.\d+)"')
$version=$versionMatch.Groups[1].Value
if (-not $version) { throw "APP_VERSION must be MAJOR.MINOR.PATCH" }
$output=Join-Path $OutputRoot "WJDRMuMuAssistant_v${version}_Portable.exe"
if (Test-Path -LiteralPath $output) {
    throw "Portable already exists at $output. Use a new build directory or version."
}
if(-not $SkipRuntime) {
    & python scripts\run_bounded.py --seconds 25 powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build_release.ps1 -OutputRoot $OutputRoot -Incremental
    if($LASTEXITCODE -ne 0){throw "Runtime build failed"}
}
$runtime=Join-Path $OutputRoot 'dist\WJDRMuMuAssistant'
$runtimeVersion = (Get-Item -LiteralPath (Join-Path $runtime 'WJDRMuMuAssistant.exe')).VersionInfo
if ($runtimeVersion.ProductVersion -ne $version -or $runtimeVersion.FileVersion -ne "$version.0") {
    throw "Runtime product and file versions must match APP_VERSION"
}
& python scripts\run_bounded.py --seconds 22 python packaging\verify_frozen_source.py $runtime
if($LASTEXITCODE -ne 0){throw "Runtime does not match the current source"}
$payload=Join-Path $OutputRoot 'portable_payload'
& python scripts\run_bounded.py --seconds 25 python packaging\make_portable_payload.py $runtime $payload
if($LASTEXITCODE -ne 0){throw "Payload generation failed"}
$compiler=Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$launcherVersion=Join-Path $payload 'LauncherVersion.cs'
@"
[assembly: System.Reflection.AssemblyVersion("$version.0")]
[assembly: System.Reflection.AssemblyFileVersion("$version.0")]
"@ | Set-Content -LiteralPath $launcherVersion -Encoding ascii
$candidate = Join-Path $payload ("build-" + [guid]::NewGuid().ToString("N") + ".exe")
try {
    & python scripts\run_bounded.py --seconds 25 $compiler /nologo /target:winexe /platform:x64 /optimize+ /win32icon:assets/app_icon.ico /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll "/resource:$payload\payload.zip,payload.zip" "/resource:$payload\payload.sha256,payload.sha256" "/resource:$payload\files.sha256,files.sha256" "/out:$candidate" packaging\PortableLauncher.cs $launcherVersion
    if($LASTEXITCODE -ne 0){throw "Portable compile failed"}
    [IO.File]::Move($candidate, $output)
} finally {
    if (Test-Path -LiteralPath $candidate) { Remove-Item -LiteralPath $candidate }
}
& python -c "import hashlib,sys; print(hashlib.file_digest(open(sys.argv[1],'rb'),'sha256').hexdigest(),sys.argv[1])" $output
if($LASTEXITCODE -ne 0){throw "Portable hashing failed"}
