# 仅构建阶段 0 的技术验证包。使用 Expo 生成的开发签名，不能作为正式发布包。
[CmdletBinding()]
param(
    [ValidateSet("arm64-v8a", "x86_64", "arm64-v8a,x86_64")]
    [string]$Architectures = "arm64-v8a",
    [string]$Python = $env:LITE_BUILD_PYTHON
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (!$Python) { $Python = (Get-Command python).Source }
& $Python -c "import sys; sys.exit(sys.version_info[:2] != (3, 13))"
if ($LASTEXITCODE) { throw "请用 -Python 指定 Python 3.13 可执行文件" }
if (!$env:ANDROID_HOME) { throw "缺少 ANDROID_HOME" }
$oldVariant = $env:LITE_VARIANT
$env:LITE_VARIANT = "probe"
$oldNode = $env:NODE_ENV
$oldPython = $env:LITE_BUILD_PYTHON
Push-Location (Join-Path $repo "mobile")
try {
    $env:NODE_ENV = "production"
    $env:LITE_BUILD_PYTHON = $Python
    if (!(Test-Path "node_modules/.bin/expo.cmd")) {
        npm.cmd ci --include=dev --no-audit --no-fund
        if ($LASTEXITCODE) { throw "安装手机端依赖失败" }
    }
    npm.cmd run generate
    if ($LASTEXITCODE) { throw "生成 Android 工程失败" }
    Set-Location android
    ./gradlew.bat :app:assembleRelease "-PreactNativeArchitectures=$Architectures" --max-workers=5 --console=plain
    if ($LASTEXITCODE) { throw "构建验证包失败" }
    $apk = "app/build/outputs/apk/release/app-release.apk"
    $tools = Join-Path $env:ANDROID_HOME "build-tools/36.0.0"
    & "$tools/apksigner.bat" verify $apk
    if ($LASTEXITCODE) { throw "签名校验失败" }
    & "$tools/zipalign.exe" -c -P 16 4 $apk
    if ($LASTEXITCODE) { throw "APK 文件对齐校验失败" }
    & $Python -X utf8 (Join-Path $PSScriptRoot "check_android_probe.py") $apk
    if ($LASTEXITCODE) { throw "原生库加载段检查失败" }
    $dest = Join-Path $repo "dist"
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    $out = Join-Path $dest ("AgentluoChat-Lite-Probe-" + $Architectures.Replace(",", "-") + ".apk")
    Copy-Item -LiteralPath $apk -Destination $out
    Get-FileHash -Algorithm SHA256 -LiteralPath $out
} finally {
    Pop-Location
    $env:LITE_VARIANT = $oldVariant
    $env:NODE_ENV = $oldNode
    $env:LITE_BUILD_PYTHON = $oldPython
}
