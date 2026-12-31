@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Runs one hook of the plugin Claude's directory points at, on a Windows without
rem Git. Claude Code runs hooks in PowerShell there, and setup.sh and run-hook.sh
rem cannot run. So this does their work with cmd.exe and the curl, certutil and
rem findstr that Windows 10 and 11 come with. The files in hooks\, written by
rem scripts/assemble-claude-plugin.sh, start it.
rem
rem It always exits 0: Claude Code blocks the tool call of a hook that ends with
rem anything else.

set "ROOT=%~dp0..\.."
set "DATA=%CLAUDE_PLUGIN_DATA%"
if not defined DATA (
    echo clover: CLAUDE_PLUGIN_DATA is not set 1>&2
    exit /b 0
)

rem The options Claude Code asks for, under the names the program reads.
if defined CLAUDE_PLUGIN_OPTION_CLIENT_ID set "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_ID=%CLAUDE_PLUGIN_OPTION_CLIENT_ID%"
if defined CLAUDE_PLUGIN_OPTION_CLIENT_SECRET set "CLOVER_SECURITY_KURA_PLUGIN_CLIENT_SECRET=%CLAUDE_PLUGIN_OPTION_CLIENT_SECRET%"
if defined CLAUDE_PLUGIN_OPTION_AUTH_URL set "CLOVER_SECURITY_KURA_PLUGIN_AUTH_URL=%CLAUDE_PLUGIN_OPTION_AUTH_URL%"
if defined CLAUDE_PLUGIN_OPTION_SERVER_URL set "CLOVER_SECURITY_KURA_PLUGIN_SERVER_URL=%CLAUDE_PLUGIN_OPTION_SERVER_URL%"

set "BIN=%DATA%\bin\clover-hook.exe"
set "VERSION_FILE=%DATA%\bin\.version"
set "VERSION="
for /f "usebackq tokens=1,2 delims=:, " %%A in ("%ROOT%\.claude-plugin\plugin.json") do if "%%~A"=="version" if not defined VERSION set "VERSION=%%~B"
set "STARTED=%DATA%\bin\.download-started"
set "SUB=%~1"

rem The program is always downloaded in the background: no hook waits for it, and Kura
rem starts working once it is there.
if "%SUB%"=="background" (
    rem One at a time: a second cannot open the file while the first writes to it.
    call :deploy 2>"%STARTED%" && del /q "%STARTED%"
    exit /b 0
)
if not exist "%BIN%" goto no_program
if not "%SUB%"=="setup" (
    "%BIN%" %SUB%
    exit /b 0
)
set "DEPLOYED="
call :read_deployed 2>nul
if "%DEPLOYED%"=="%VERSION%" exit /b 0
goto start_background

rem Every session's start tries. Another hook does only when the plugin was switched on
rem mid-session, and session-baseline never, since it runs beside setup.
:no_program
if "%SUB%"=="session-baseline" exit /b 0
if not "%SUB%"=="setup" if exist "%STARTED%" exit /b 0
if not exist "%DATA%\bin" mkdir "%DATA%\bin" 2>nul
rem Another hook may be writing the same file.
2>nul (>"%STARTED%" echo started)

rem Start-Process hands down none of this hook's pipes, which the agent waits on.
rem Without its module's name PowerShell can search 12s for it.
:start_background
set "SELF=%~f0"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "$q=[char]34; Microsoft.PowerShell.Management\Start-Process -WindowStyle Hidden $env:ComSpec ('/d /s /c '+$q+$q+$env:SELF+$q+' background'+$q)" <nul >nul 2>nul
exit /b 0

:read_deployed
for /f "usebackq" %%A in ("%VERSION_FILE%") do set "DEPLOYED=%%A"
exit /b 0

rem Downloads the program, checks it against the plugin's checksum and only then moves
rem it into place. Whatever fails, the program deployed before stays. The address is
rem download.sh's: the release this plugin belongs to, or the mirror
rem CLOVER_UPDATE_TREE_URL names.
:deploy
set "ARCH=amd64"
if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "ARCH=arm64"
if /I "%PROCESSOR_ARCHITEW6432%"=="ARM64" set "ARCH=arm64"
set "NAME=clover-hook-windows-%ARCH%.exe"
set "NEW=%DATA%\bin\.clover-download.exe"
set "LISTED_REPO=agentic-security-marketplace"
if not "%VERSION:-beta=%"=="%VERSION%" set "LISTED_REPO=clover-security-marketplace-beta"
set "TREE_URL=%CLOVER_UPDATE_TREE_URL%"
if not defined TREE_URL set "TREE_URL=https://raw.githubusercontent.com/clover-security-public/%LISTED_REPO%/v%VERSION%"
if "%TREE_URL:~-1%"=="/" set "TREE_URL=%TREE_URL:~0,-1%"
"%SystemRoot%\System32\curl.exe" -fsSL --connect-timeout 5 --max-time 300 "%TREE_URL%/bin/%NAME%" -o "%NEW%" || exit /b 1
set "EXPECTED=none"
for /f "usebackq tokens=1,2" %%A in ("%ROOT%\programs\checksums.sha256") do (
    if "%%B"=="%NAME%" set "EXPECTED=%%A"
    if "%%B"=="*%NAME%" set "EXPECTED=%%A"
)
"%SystemRoot%\System32\certutil.exe" -hashfile "%NEW%" SHA256 | "%SystemRoot%\System32\findstr.exe" /i /x /c:"%EXPECTED%" >nul
if errorlevel 1 (
    echo clover: the downloaded program does not match its checksum 1>&2
    del /q "%NEW%"
    exit /b 1
)
rem Windows refuses to replace a program that is running, so this waits for a prompt's
rem hook to end.
for /l %%N in (1,1,20) do if exist "%NEW%" (
    move /y "%NEW%" "%BIN%" >nul || "%SystemRoot%\System32\ping.exe" -n 2 127.0.0.1 >nul
)
if exist "%NEW%" del /q "%NEW%" & exit /b 1
<nul set /p "=%VERSION%" >"%VERSION_FILE%"
exit /b 0
