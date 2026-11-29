@echo off
rem Map data tool. Usage: tools\hkmap.bat doctor ^| fetch ^| extract ^| prepare ^| build ^| status ^| clean
rem Downloads go to D:\HKData\raw, working files to E:\HKWork (tools\hkmap\config.toml;
rem override in hkmap.local.toml or with HK_RAW_DIR / HK_WORK_DIR). hkmap itself is standard-library
rem Python 3.11+; uv only supplies the interpreter, installed on D: rather than C:.
rem uv pins 3.12 (one ~30 MB download to D:\HKData\uv\python on first use); 3.11+ is what the code needs.
rem Get the repo with `git clone`, not GitHub's Download ZIP, so this file has CRLF line endings.
setlocal
set "ROOT=%~dp0.."
if not defined UV_INSTALL_DIR set "UV_INSTALL_DIR=D:\HKData\uv\bin"
if not defined UV_CACHE_DIR set "UV_CACHE_DIR=D:\HKData\uv\cache"
if not defined UV_PYTHON_INSTALL_DIR set "UV_PYTHON_INSTALL_DIR=D:\HKData\uv\python"
set "PATH=%UV_INSTALL_DIR%;%PATH%"
pushd "%ROOT%"
where uv >nul 2>nul
if not errorlevel 1 (
  uv run --no-project --python 3.12 python -m tools.hkmap %*
  goto :done
)
where python >nul 2>nul
if not errorlevel 1 (
  python -c "import sys; sys.exit(sys.version_info < (3, 11))" && (
    python -m tools.hkmap %*
    goto :done
  )
)
echo hkmap needs uv or Python 3.11+. To install uv on D: run:
echo   powershell -ExecutionPolicy ByPass -c "$env:UV_INSTALL_DIR='%UV_INSTALL_DIR%'; irm https://astral.sh/uv/install.ps1 ^| iex"
popd
exit /b 2
:done
set "RC=%errorlevel%"
popd
exit /b %RC%
