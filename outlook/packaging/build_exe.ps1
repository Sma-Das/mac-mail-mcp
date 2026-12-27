# Build dist\outlook-mcp.exe: a single-file executable with Python, the
# COM backend (pywin32) and the Graph backend with WAM (msal[broker]).
# Run from the outlook\ directory on Windows:  .\packaging\build_exe.ps1
$ErrorActionPreference = "Stop"

uv sync --locked --group build --extra broker
uv run --no-sync pyinstaller --noconfirm --clean --onefile `
    --name outlook-mcp `
    --distpath dist --workpath build\work --specpath build `
    --collect-submodules outlook_mcp `
    --collect-all fastmcp --copy-metadata fastmcp --copy-metadata mcp `
    --collect-all selectolax `
    --hidden-import win32timezone `
    --collect-all pymsalruntime --copy-metadata msal `
    packaging\entry.py
if ($LASTEXITCODE -ne 0) { throw "pyinstaller failed" }

uv run --no-sync python packaging\smoke.py dist\outlook-mcp.exe
if ($LASTEXITCODE -ne 0) { throw "smoke test failed" }
