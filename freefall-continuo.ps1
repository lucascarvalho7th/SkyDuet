# Freefall contínuo por voz: depois de cada pedido, volta a ouvir o próximo.
#   Encerrar: diga "encerrar" (ou "tchau Freefall") ou aperte Ctrl+C. "para"/"cancela" interrompem só a tarefa.
#   Parar só a tarefa em andamento: Esc duas vezes (ele volta a ouvir em seguida).
# Uso:  powershell -ExecutionPolicy Bypass -File freefall-continuo.ps1
#   Opções extras vão direto para o freefall, ex.: -File freefall-continuo.ps1 --display 2

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
# Usa a chave que já estiver nesta janela; senão a variável do usuário; senão a da máquina.
if (-not $env:FREEFALL_ANTHROPIC_KEY) { $env:FREEFALL_ANTHROPIC_KEY = [Environment]::GetEnvironmentVariable("FREEFALL_ANTHROPIC_KEY", "User") }
if (-not $env:FREEFALL_ANTHROPIC_KEY) { $env:FREEFALL_ANTHROPIC_KEY = [Environment]::GetEnvironmentVariable("FREEFALL_ANTHROPIC_KEY", "Machine") }
if (-not $env:FREEFALL_ANTHROPIC_KEY) { Write-Host "Chave FREEFALL_ANTHROPIC_KEY não encontrada." -ForegroundColor Red; exit 1 }
$exe = Join-Path $PSScriptRoot ".venv\Scripts\freefall.exe"

# Modo contínuo dentro do próprio Freefall (ajuste local em cli.py): um pedido
# depois do outro no mesmo processo, então o modelo de voz carrega uma vez só.
$env:FREEFALL_CONTINUOUS = "1"
# Velocidade:
# - Sem confirmações (--no-confirm), a nota de risco que o Haiku dá a cada clique
#   não muda nada (todo "perguntar" vira "permitir"), só custa ~1,5 s por comando.
#   As regras que BLOQUEIAM ações perigosas e o aviso antes de fechar janelas continuam.
$env:FREEFALL_RISK_CHECK = "off"
# - Esforço baixo: o modelo pensa menos antes de cada passo (resposta mais rápida).
#   Para tarefas complicadas, troque para "medium" ou "high".
$env:FREEFALL_ANTHROPIC_EFFORT = "low"

Write-Host "Freefall contínuo: espere aparecer 'voice: microphone' e fale um pedido." -ForegroundColor Cyan
Write-Host "Diga 'encerrar' ou aperte Ctrl+C para sair. Esc duas vezes para só a tarefa atual." -ForegroundColor Cyan
& $exe run --voice --live --yes-live --no-confirm @args
