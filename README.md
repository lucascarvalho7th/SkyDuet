# SkyDuet (Jarvis)

Assistente de voz em português do Brasil para Windows: você fala, ele enxerga a tela, usa o mouse e o teclado e responde falando.

SkyDuet é uma versão personalizada do [Freefall](https://github.com/walidboulanouar/freefall), um agente de voz e tela de código aberto. Tudo o que o Freefall faz continua igual; este fork acrescenta o modo "Jarvis", pensado para quem usa Windows 11 e quer comandar o computador por voz, em português.

> **Atenção.** Este programa controla o mouse e o teclado de verdade. Leia a seção de segurança em [SKYDUET.md](SKYDUET.md#segurança) antes de usar.

## Principais funcionalidades

- **Sempre ouvindo, com palavra de ativação** ("Jarvis"), conferida no próprio computador: dormindo, nada do que é falado vai para a internet.
- **Modo contínuo com fila**: um pedido depois do outro, sem fechar o programa.
- **Comandos instantâneos em português** ("nova aba", "rola para baixo"), que rodam na hora sem chamar o modelo.
- **Cliques por elemento no Windows** (UI Automation), com um ajudante opcional em Rust.
- **Confirmação por voz** antes de apagar, enviar ou fechar ("confirma" / "cancela").
- **Resposta falada** com voz neural (`edge-tts`) ou a voz do Windows.
- **Dois monitores numa imagem só**.
- Os ajustes ficam marcados no código com `Ajuste local` e só valem quando as variáveis de ambiente estão definidas; sem elas, o comportamento é o do Freefall original.

## Como rodar (Windows 11)

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[voice,local-stt]"
.venv\Scripts\python.exe -m pip install -r requirements-jarvis.txt
.venv\Scripts\freefall.exe speech-model install parakeet:v3
```

Defina a chave da API da Anthropic na variável de usuário `FREEFALL_ANTHROPIC_KEY` e crie o `%USERPROFILE%\.config\freefall\config.toml` (exemplo completo em [SKYDUET.md](SKYDUET.md#como-usar-windows-11)). Depois:

```powershell
powershell -ExecutionPolicy Bypass -File jarvis.ps1
```

Quando ele disser "Jarvis pronto", fale. Para abrir junto com o Windows: `instalar-inicializacao.ps1` (com `-Remover` desfaz).

### O que dizer

| Fala | O que acontece |
|---|---|
| "Jarvis, abre o bloco de notas" | Executa e deixa o Jarvis acordado por 3 minutos |
| "para", "cancela" | Interrompe só a tarefa em andamento |
| "dormir" | Volta a ignorar o que não começa com "Jarvis" |
| "encerrar", "tchau Jarvis" | Fecha o assistente |
| Esc duas vezes | Para a tarefa, sempre |

A lista completa, as variáveis de ambiente, as limitações e os testes estão em [SKYDUET.md](SKYDUET.md).

## Estrutura de pastas

```
src/freefall/            código Python (cérebro, captura, voz, ações; instant_pt.py = comandos em português)
clients/                 clientes nativos (inclui o ajudante freefall-uia para Windows, em Rust)
app/                     app de macOS do Freefall original
tests/                   testes automáticos (pytest)
jarvis.ps1               inicia o Jarvis com todas as opções explicadas
freefall-continuo.ps1    modo contínuo sem palavra de ativação
instalar-inicializacao.ps1  atalho para abrir com o Windows
SKYDUET.md               guia completo do fork
README.en.md             README original do Freefall (em inglês)
```

## Tecnologias

Python 3.12, PowerShell, Rust (ajudante opcional de UI Automation), transcrição local com Parakeet (`onnx-asr`), `edge-tts` para voz, modelos da Anthropic via API.

## Créditos e licença

Baseado no [Freefall](https://github.com/walidboulanouar/freefall), dos contribuidores do Freefall. Licença MIT, mantida no arquivo [LICENSE](LICENSE). A documentação original está em [README.en.md](README.en.md).

Para trazer novidades do Freefall: `git fetch upstream && git merge upstream/main` (detalhes em [SKYDUET.md](SKYDUET.md#atualizar-a-partir-do-freefall)).
