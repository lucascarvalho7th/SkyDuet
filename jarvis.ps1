# Jarvis: o Freefall por voz, sempre ouvindo, que só age quando você diz "Jarvis".
#   "Jarvis, abra o bloco de notas"   -> executa e ACORDA o Jarvis
#   Acordado: "escreva bom dia", "minimiza o Chrome"... sem repetir o nome.
#     Ele volta a dormir após 3 min sem pedidos, ou quando você diz "dormir".
#   Dormindo: conversa sem "Jarvis" é ignorada, nada vai para a internet
#   "Jarvis, encerrar"                 -> fecha o Jarvis (ou Ctrl+C). Sem o nome, só "encerrar" fecha.
#   "para" / "cancela" / "Jarvis, para o que está fazendo" -> interrompe só a tarefa em andamento
#   Pode falar o próximo pedido enquanto ele trabalha: entra na fila. Uma frase dita com
#   pausas vira um pedido só (ele espera 1 a 2 s de silêncio antes de começar).
#   Antes de apagar, enviar ou fechar janela por atalho ele apita e pergunta:
#     diga "confirma" ou "cancela" (sem resposta em 20 s = não faz).
#   Esc duas vezes                     -> para só a tarefa em andamento (sempre funciona)
# Uso:  powershell -ExecutionPolicy Bypass -File jarvis.ps1   (opções extras vão para o freefall)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$Host.UI.RawUI.WindowTitle = "Jarvis"
# Usa a chave que já estiver nesta janela; senão a variável do usuário; senão a da máquina.
if (-not $env:FREEFALL_ANTHROPIC_KEY) { $env:FREEFALL_ANTHROPIC_KEY = [Environment]::GetEnvironmentVariable("FREEFALL_ANTHROPIC_KEY", "User") }
if (-not $env:FREEFALL_ANTHROPIC_KEY) { $env:FREEFALL_ANTHROPIC_KEY = [Environment]::GetEnvironmentVariable("FREEFALL_ANTHROPIC_KEY", "Machine") }
if (-not $env:FREEFALL_ANTHROPIC_KEY) { Write-Host "Chave FREEFALL_ANTHROPIC_KEY não encontrada." -ForegroundColor Red; exit 1 }
$exe = Join-Path $PSScriptRoot ".venv\Scripts\freefall.exe"

$env:FREEFALL_ASSISTANT_NAME = "Jarvis"   # nome com que o modelo se apresenta
$env:FREEFALL_WAKE_WORD = "jarvis"        # só age em frases que começam com esse nome
$env:FREEFALL_WAKE_AWAKE_S = "180"        # depois do nome, fica acordado 3 min sem precisar repeti-lo
$env:FREEFALL_CONTINUOUS = "1"            # um pedido depois do outro, sem fechar
$env:FREEFALL_TRUST_DONE = "1"            # aceita o "terminei" do modelo (evita repetir a ação)
# Velocidade (veja freefall-continuo.ps1): sem a nota de risco por clique e com pouco "pensar".
$env:FREEFALL_RISK_CHECK = "off"
$env:FREEFALL_ANTHROPIC_EFFORT = "low"
# Confirmação por voz no lugar do terminal (por isso saiu o --no-confirm lá embaixo).
# Com FREEFALL_RISK_CHECK=off ela cobre os ATALHOS de apagar/enviar/fechar; cliques em
# botões "Enviar"/"Pagar" só são conferidos com FREEFALL_RISK_CHECK ligado (~1,5 s por clique).
# Para voltar ao comportamento antigo (nunca perguntar): acrescente --no-confirm na última linha.
$env:FREEFALL_VOICE_CONFIRM = "1"
# Depois de Enter/duplo clique, espera a tela ficar parada por esse tempo (ms) antes do
# próximo passo, em vez de gastar um passo inteiro só esperando. 0 desliga.
$env:FREEFALL_SETTLE_MS = "700"
# Voz de resposta (voz do Windows, "Microsoft Maria"): "ask" fala as perguntas dele e os avisos
# de "não consegui"; tarefa concluída dá só um bipe. "all" fala também o resumo de cada tarefa.
# "off" volta ao silêncio. O que o microfone captar enquanto ele fala é ignorado.
$env:FREEFALL_SPEAK = "ask"
# Qual voz: "edge:pt-BR-AntonioNeural" (masculina) ou "edge:pt-BR-FranciscaNeural" (feminina) são as
# vozes neurais da Microsoft; o texto falado vai para os servidores dela. Sem internet, ou com a
# linha apagada, vale a voz do próprio Windows (Microsoft Maria), que não sai do computador.
$env:FREEFALL_VOICE = "edge:pt-BR-AntonioNeural"
# Sem a conferência "a tela mudou sozinha?" no meio de cada passo: com os dois monitores ela
# disparava com página carregando e cancelava o passo (3 a 4 s perdidos). Apague a linha para religar.
$env:FREEFALL_REPLAN_CHECK = "off"
# Comandos instantâneos em português: "abre a calculadora", "rola para baixo", "nova aba",
# "escreve bom dia", "aperta enter", "aumenta o volume"... rodam na hora, sem chamar o modelo
# (passam pelo mesmo portão de segurança e pela confirmação por voz). Apague a linha para desligar.
# Outros programas para o "abre ...": $env:FREEFALL_INSTANT_PT_APPS = "spotify=Spotify;vs code=Visual Studio Code"
$env:FREEFALL_INSTANT_PT = "1"
# Cliques por elemento (Rust): o ajudante freefall-uia lê os botões, campos e links da janela
# da frente e o Jarvis age neles pelo nome ("press #N"), sem depender de acertar o pixel.
# Para compilar o ajudante (uma vez), na pasta clients:
#   $env:CARGO_TARGET_DIR='C:\ft'; cargo build --release -p freefall-windows --bin freefall-uia
# Apague a linha FREEFALL_ELEMENTS para voltar a usar só coordenadas.
$env:FREEFALL_UIA_EXE = "C:\ft\release\freefall-uia.exe"
if (Test-Path -LiteralPath $env:FREEFALL_UIA_EXE) { $env:FREEFALL_ELEMENTS = "1" }
else { Write-Host "Aviso: freefall-uia.exe não encontrado; cliques por elemento desligados." -ForegroundColor Yellow }
# Com a nota de risco desligada, um botão chamado Enviar/Excluir/Pagar/Comprar... pressionado
# por elemento pede confirmação por voz (o nome do botão é conhecido). Apague para não perguntar.
$env:FREEFALL_ELEMENT_NAME_CHECK = "1"
# Palavras extras (separadas por vírgula, sem diferença de acento) cujo nome de botão pede confirmação:
# $env:FREEFALL_RISKY_NAMES = "retificar, encerrar exercicio, zerar"
# Com um modelo Whisper (em vez do Parakeet), fixa nele o idioma do config.toml em vez de deixá-lo adivinhar.
$env:FREEFALL_STT_FORCE_LANGUAGE = "1"

Write-Host "Jarvis: carregando (uns 10 s)... quando ele disser 'Jarvis pronto', diga 'Jarvis' e o pedido." -ForegroundColor Cyan
Write-Host "Diga 'Jarvis, encerrar' ou aperte Ctrl+C para sair. Esc duas vezes para só a tarefa atual." -ForegroundColor Cyan
& $exe run --voice --live --yes-live @args
