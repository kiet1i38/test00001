param(
    [ValidateSet('build', 'package', 'test', 'demo', 'login', 'restore', 'run')]
    [string]$Action = 'demo'
)

$ErrorActionPreference = 'Stop'
function Invoke-CheckedCommand {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}

Push-Location (Split-Path -Parent $PSScriptRoot)
$saved = @{}
foreach ($key in 'PATH','CC','CGO_ENABLED','PYTHONUTF8','PYTHONPATH') {
    $saved[$key] = [Environment]::GetEnvironmentVariable($key)
}
try {
    $env:PYTHONUTF8 = '1'
    Invoke-CheckedCommand uv @('sync', '--frozen')
    $python = '.\.venv\Scripts\python.exe'
    if ($Action -in 'build','test','package') {
        $env:CGO_ENABLED = '1'
        if (!$env:CC -and !(Get-Command gcc.exe -ErrorAction SilentlyContinue)) {
            $zig = Join-Path $PWD '.venv\toolchain\ziglang'
            if (!(Test-Path "$zig\zig.exe")) {
                Invoke-CheckedCommand uv @('pip','install','--target','.venv/toolchain','ziglang==0.14.1')
            }
            $env:PATH = "$zig;$env:PATH"
            $env:CC = 'zig cc'
        }
        Invoke-CheckedCommand go @('build','-o','bin/m-tui-protocol.exe','./native')
        if ($Action -eq 'test') {
            Invoke-CheckedCommand go @('test','./...')
            Invoke-CheckedCommand $python @('-m','pytest','-q')
        } elseif ($Action -eq 'package') {
            Invoke-CheckedCommand uv @('pip','install','--target','.venv/packaging','pyinstaller==6.22.3')
            $env:PYTHONPATH = Join-Path $PWD '.venv\packaging'
            Invoke-CheckedCommand $python @(
                '-m','PyInstaller','--noconfirm','--onedir','--console','--name','m-tui',
                '--distpath','build/windows-dist','--paths','.','--specpath','build','--collect-all','textual',
                '--collect-all','textual_image','--copy-metadata','textual',
                '--add-binary',"$PWD\bin\m-tui-protocol.exe;bin",
                '--hidden-import','win32timezone','tools/windows_entry.py'
            )
            Invoke-CheckedCommand $python @('tools/zip_windows.py')
        }
    } elseif ($Action -eq 'demo') {
        Invoke-CheckedCommand $python @('-m','m_tui','--demo')
    } elseif ($Action -eq 'login') {
        Invoke-CheckedCommand $python @('-m','playwright','install','--no-shell','chromium')
        Invoke-CheckedCommand $python @('-m','m_tui','login')
    } else {
        if (!(Test-Path 'bin/m-tui-protocol.exe')) {
            throw 'Build the helper first with .\tools\windows.ps1 build'
        }
        $cli = @('-m','m_tui')
        if ($Action -eq 'restore') { $cli += 'restore' }
        Invoke-CheckedCommand $python $cli
    }
} finally {
    foreach ($key in $saved.Keys) {
        [Environment]::SetEnvironmentVariable($key, $saved[$key])
    }
    Pop-Location
}
