param([Parameter(Mandatory)][string]$DependencyRoot)

# Dot-source after loading the x64 MSVC compiler environment.
$visionTools = (Resolve-Path -LiteralPath $DependencyRoot).Path
$jpeg = Join-Path $visionTools 'jpeg-turbo-vc'
$library = Join-Path $jpeg 'lib/turbojpeg-static.lib'
$env:TURBOJPEG_INCLUDE_DIR = Join-Path $jpeg 'include'
$env:TURBOJPEG_LIB_DIR = Join-Path $jpeg 'lib-static'
$env:TURBOJPEG_STATIC = '1'
$env:TURBOJPEG_SOURCE = 'explicit'
$env:OPENCV_BUILD = Join-Path $visionTools 'opencv-sdk/opencv/build'
$env:XSS_INCLUDE = Join-Path $visionTools 'x86-simd-sort/src'
$env:FREETYPE_SOURCE = Join-Path $visionTools 'freetype-VER-2-14-3'
$env:ZLIB_NG_BUILD = Join-Path $visionTools 'zlib-ng-build'
$env:CXXFLAGS = "$($env:CXXFLAGS) /EHsc".Trim()
foreach ($expected in @($library, "$env:XSS_INCLUDE/x86simdsort-static-incl.h", "$env:FREETYPE_SOURCE/include/ft2build.h",
                         "$env:ZLIB_NG_BUILD/zlibstatic.lib", "$env:ZLIB_NG_BUILD/zlib.h",
                         "$env:OPENCV_BUILD/x64/vc16/bin/opencv_world4130.dll")) {
    if (-not (Test-Path -LiteralPath $expected -PathType Leaf)) { throw "Missing native dependency $expected" }
}
New-Item -ItemType Directory -Force -Path $env:TURBOJPEG_LIB_DIR | Out-Null
# turbojpeg-sys imports static:turbojpeg. Upstream distinguishes its MSVC import and static libraries by suffix.
Copy-Item -LiteralPath $library -Destination (Join-Path $env:TURBOJPEG_LIB_DIR 'turbojpeg.lib') -Force
$env:PATH = "$(Join-Path $env:OPENCV_BUILD 'x64/vc16/bin');$env:PATH"
