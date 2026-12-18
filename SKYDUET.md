# SkyDuet (Jarvis)

SkyDuet é uma versão personalizada do [Freefall](https://github.com/walidboulanouar/freefall), um agente de voz e tela de código aberto (licença MIT, copyright dos contribuidores do Freefall). Tudo o que o Freefall faz continua igual; este repositório acrescenta um modo de uso por voz, em português do Brasil, para Windows: um assistente chamado "Jarvis" que fica ouvindo, enxerga a tela, age com mouse e teclado e responde falando.

Os ajustes estão marcados no código com o comentário `Ajuste local`. Só valem quando as variáveis de ambiente abaixo estão definidas; sem elas o comportamento é o do Freefall original.

> **Atenção.** Este programa controla o mouse e o teclado de verdade. Leia a seção [Segurança](#segurança) antes de usar. Boa parte dos ajustes foi verificada só por testes automáticos e simulação, não em uso real prolongado.

## Como usar (Windows 11)

1. Python 3.12 e um ambiente virtual na pasta do projeto:
   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\python.exe -m pip install -e ".[voice,local-stt]"
   .venv\Scripts\python.exe -m pip install -r requirements-jarvis.txt
   .venv\Scripts\freefall.exe speech-model install parakeet:v3
   ```
2. A chave da API da Anthropic na variável de usuário `FREEFALL_ANTHROPIC_KEY` (de propósito não é `ANTHROPIC_API_KEY`), e no `%USERPROFILE%\.config\freefall\config.toml`:
   ```toml
   provider = "anthropic:claude-sonnet-5-5"
   decider = "structured:anthropic:claude-haiku-5-5"
   stt = "parakeet:v3"
   stt_language = "pt"
   display = -1            # todos os monitores numa imagem só
   max_edge = 1920
   change_threshold = 0.5  # com dois monitores, o padrão 1.5 não percebe mudanças pequenas
   heartbeat_s = 1.0

   [keys]
   anthropic = "FREEFALL_ANTHROPIC_KEY"
   ```
3. (Opcional) o ajudante de cliques por elemento, em Rust:
   ```powershell
   cd clients
   $env:CARGO_TARGET_DIR = "C:\ft"
   cargo build --release -p freefall-windows --bin freefall-uia
   ```
4. Abrir: `powershell -ExecutionPolicy Bypass -File jarvis.ps1`. Quando ele disser "Jarvis pronto", fale.
5. (Opcional) abrir junto com o Windows: `instalar-inicializacao.ps1` (`-Remover` desfaz).

## O que dizer

| Fala | O que acontece |
|---|---|
| "Jarvis, abre o bloco de notas" | Executa e deixa o Jarvis acordado por 3 minutos |
| "escreve bom dia", "nova aba", "rola para baixo" | Acordado, não precisa repetir o nome. Comandos simples rodam na hora, sem chamar o modelo |
| (outro pedido enquanto ele trabalha) | Entra na fila e roda em seguida |
| "para", "cancela" | Interrompe só a tarefa em andamento |
| "dormir" | Volta a ignorar tudo que não comece com "Jarvis" |
| "encerrar", "tchau Jarvis" | Fecha o assistente |
| "confirma" / "cancela" | Resposta quando ele pergunta antes de apagar, enviar ou fechar |
| Esc duas vezes | Para tudo, sempre |

## O que muda em relação ao Freefall

- **Modo contínuo com microfone sempre aberto** (`FREEFALL_CONTINUOUS=1`): um pedido depois do outro no mesmo processo, com fila.
- **Palavra de ativação** (`FREEFALL_WAKE_WORD`), conferida no próprio computador: dormindo, nada do que é falado vai para a internet.
- **Frases com pausa viram um pedido só**: o pedido começa depois de 1 a 2 s de silêncio.
- **Comandos instantâneos em português** (`FREEFALL_INSTANT_PT=1`, `src/freefall/instant_pt.py`).
- **Cliques por elemento no Windows** (`FREEFALL_ELEMENTS=1`): o ajudante `freefall-uia` lê botões, campos e links da janela da frente pela UI Automation e o modelo age neles pelo nome (`press #N`).
- **Confirmação por voz** (`FREEFALL_VOICE_CONFIRM=1`) no lugar da confirmação no terminal.
- **Voz de resposta** (`FREEFALL_SPEAK=ask|all`, `FREEFALL_VOICE=edge:pt-BR-AntonioNeural`), com a voz do Windows como reserva.
- **Dois monitores numa imagem** (`display = -1`).
- **Leitor de comandos mais tolerante**: aproveita comandos que o modelo escreve em formato de chamada de ferramenta, sem adivinhar coordenadas.
- Ajustes menores de velocidade: `FREEFALL_ANTHROPIC_EFFORT`, `FREEFALL_TRUST_DONE`, `FREEFALL_SETTLE_MS`, `FREEFALL_REPLAN_CHECK`.

Cada variável está explicada em `jarvis.ps1`.

## Segurança

- O `jarvis.ps1` liga `FREEFALL_RISK_CHECK=off`: a nota de risco que um modelo dá a cada clique fica desligada, para ganhar velocidade. Continuam valendo as regras fixas do Freefall (bloqueios, e confirmação antes de atalhos que apagam, enviam ou fecham janelas).
- Com `FREEFALL_ELEMENT_NAME_CHECK=1`, um botão cujo nome indica uma ação sem volta (enviar, excluir, pagar, transmitir, emitir...) pede confirmação por voz quando é pressionado por elemento ou clicado por coordenada dentro dele. **Fora dessa lista, e em janelas que a UI Automation não lê, um clique por coordenada não pede confirmação.**
- A resposta "confirma" só vale se for dita depois de ele terminar de falar a pergunta, e a frase inteira precisa ser um sim.
- Não rode como administrador sem necessidade: ele passaria a poder agir em janelas elevadas.
- A voz neural envia o **texto falado** aos servidores da Microsoft (pacote `edge-tts`, serviço não oficial). O áudio do microfone é transcrito no próprio computador; o texto do pedido e as imagens da tela vão para o modelo escolhido.
- Os registros de cada execução ficam em `runs/` (fora do repositório) e contêm os pedidos e o contexto enviado ao modelo.

## Limitações conhecidas

- Cada passo do modelo leva cerca de 2 s; uma tarefa simples termina em 4 a 8 s.
- O clique por elemento cobre só a janela da frente e não lê janelas de administrador.
- A sequência do menu Iniciar usada por "abre o <programa>" e a verificação de foco do ajudante em Rust não foram exercitadas em uso real.
- Não há "falar por cima" para interromper a voz dele.

## Testes

```powershell
.venv\Scripts\python.exe -m pip install -e ".[dev,voice,local-stt]"
.venv\Scripts\python.exe -m pytest tests\test_jarvis_ajustes.py tests\test_instant_pt.py tests\test_uia_win.py tests\test_element_name_check.py
```

A suíte inteira leva mais de 10 minutos; rode por arquivo. Os testes leem o `config.toml` do usuário: com `stt = "parakeet:v3"` nele, dois casos de `tests/test_cli_task_input.py` falham por não acharem o modelo de voz no ambiente de teste.

## Atualizar a partir do Freefall

```powershell
git remote add upstream https://github.com/walidboulanouar/freefall.git   # uma vez
git fetch upstream
git merge upstream/main
```

Os conflitos, quando houver, ficam nos trechos marcados com `Ajuste local`.
