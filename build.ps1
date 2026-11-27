# Builds Boighor.exe (one file, nothing else to install).
# Usage:  powershell -ExecutionPolicy Bypass -File C:\Users\Lenovo\BookCatalog\build.ps1
# Output: release\Boighor-<version>.exe   (send this file to your friend)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$version = (Select-String -Path app.py -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
Write-Host "Building Boighor $version"

# 1. Tests first: never ship a broken build
python test_pipeline.py; if ($LASTEXITCODE) { throw "test_pipeline failed" }
python test_app.py;      if ($LASTEXITCODE) { throw "test_app failed" }

# 2. Tesseract (exe + only the DLLs it needs) must be in .\tesseract
if (-not (Test-Path tesseract\tesseract.exe)) { throw "tesseract\ folder missing (see PLAN.md)" }

# zxingcpp loads its C++ runtime from site-packages\zxing_cpp.libs, which PyInstaller doesn't pick up by itself
$zxLibs = python -c "import zxingcpp, os; print(os.path.join(os.path.dirname(os.path.dirname(zxingcpp.__file__)), 'zxing_cpp.libs'))"
if (-not (Test-Path $zxLibs)) { throw "zxing_cpp.libs not found at $zxLibs" }

# 3. One-file exe with templates, OCR engine and Bangla/English language data inside
python -m PyInstaller --noconfirm --clean --onefile --windowed --name Boighor --icon boighor.ico `
  --add-data "templates;templates" `
  --add-data "boighor.ico;." `
  --collect-all pillow_heif `
  --add-binary "$zxLibs\*;zxing_cpp.libs" `
  --add-data "tesseract;tesseract" `
  --add-data "tessdata/ben.traineddata;tessdata" `
  --add-data "tessdata/eng.traineddata;tessdata" `
  --exclude-module tkinter --exclude-module matplotlib --exclude-module pandas --exclude-module scipy `
  --exclude-module IPython --exclude-module PyQt5 --exclude-module PySide6 `
  app.py
if ($LASTEXITCODE) { throw "PyInstaller failed" }

New-Item -ItemType Directory -Force release | Out-Null
Copy-Item dist\Boighor.exe "release\Boighor-$version.exe" -Force
$mb = [math]::Round((Get-Item "release\Boighor-$version.exe").Length / 1MB)
Write-Host "Done: release\Boighor-$version.exe ($mb MB)"

# 4. Installer (setup wizard, shortcuts, uninstall entry)
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup not found (winget install JRSoftware.InnoSetup)" }
& $iscc /Q "/DMyAppVersion=$version" boighor.iss
if ($LASTEXITCODE) { throw "Inno Setup failed" }
$mb = [math]::Round((Get-Item "release\Boighor-Setup-$version.exe").Length / 1MB)
Write-Host "Done: release\Boighor-Setup-$version.exe ($mb MB)  <- send this one"
