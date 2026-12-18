# Faz o Jarvis abrir sozinho, minimizado, quando voce entra no Windows.
#   Instalar:  powershell -ExecutionPolicy Bypass -File instalar-inicializacao.ps1
#   Remover:   powershell -ExecutionPolicy Bypass -File instalar-inicializacao.ps1 -Remover
# Cria (ou apaga) so um atalho "Jarvis.lnk" na pasta Inicializar do seu usuario.
# Nao precisa de administrador e nao mexe em mais nada.
param([switch]$Remover)

$ErrorActionPreference = "Stop"
$pasta = [Environment]::GetFolderPath("Startup")
$atalho = Join-Path $pasta "Jarvis.lnk"

if ($Remover) {
    if (Test-Path -LiteralPath $atalho) { Remove-Item -LiteralPath $atalho; Write-Host "Removido: $atalho" }
    else { Write-Host "Nao havia atalho em $pasta" }
    exit 0
}

$script = Join-Path $PSScriptRoot "jarvis.ps1"
if (-not (Test-Path -LiteralPath $script)) { Write-Host "Nao achei $script" -ForegroundColor Red; exit 1 }

$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($atalho)
$lnk.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$lnk.Arguments = "-NoExit -ExecutionPolicy Bypass -File `"$script`""
$lnk.WorkingDirectory = $PSScriptRoot
$lnk.WindowStyle = 7          # 7 = abre minimizado na barra de tarefas
$lnk.IconLocation = Join-Path $env:SystemRoot "System32\shell32.dll,138"
$lnk.Description = "Jarvis (Freefall por voz), abre minimizado ao entrar no Windows"
$lnk.Save()
Write-Host "Criado: $atalho"
Write-Host "O Jarvis vai abrir minimizado no proximo login. Para desfazer, rode este arquivo com -Remover."
