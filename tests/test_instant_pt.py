"""Ajuste local (Jarvis): comandos instantâneos em português (instant_pt.py).
A gramática é pura; o executor usa um Brain de teste em simulação (sem modelo,
sem rede, sem microfone e sem enviar nada para a área de trabalho)."""

import asyncio

import pytest

from brain_host import as_brain_host

from freefall import instant, instant_pt
from freefall.act.executor import Executor
from freefall.act.keys import parse_combo
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig, RunResult
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import Command, parse_line
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

W, H = 1280, 720


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    # O Jarvis roda no Windows: nomes de tecla e portão lidos como lá, seja qual
    # for o sistema que roda os testes.
    as_brain_host(monkeypatch, "windows")


CHROME = "chrome.exe"
OPEN = lambda name: ["press win", "wait 500", f'type "{name}"', "wait 800", "press return"]  # noqa: E731


def lines(text, app=None, maximized=False, pointer=None, **kw):
    intent = instant_pt.match_pt(text, app=app, **kw)
    return None if intent is None else instant_pt.plan_pt(intent, W, H, pointer, maximized=maximized)


POSITIVE = [
    # abrir aplicativo conhecido: sequência do menu Iniciar
    ("abre o bloco de notas", None, OPEN("Bloco de notas")),
    ("Abre o bloco de notas.", None, OPEN("Bloco de notas")),
    ("abra a calculadora", None, OPEN("Calculadora")),
    ("abrir o chrome", None, OPEN("Google Chrome")),
    ("Abra o Chrome, por favor.", None, OPEN("Google Chrome")),
    ("abre o explorador de arquivos", None, OPEN("Explorador de Arquivos")),
    ("Abre o Word", None, OPEN("Word")),
    ("abre o excel pra mim", None, OPEN("Excel")),
    ("abre o PowerShell", None, OPEN("Windows PowerShell")),
    ("Abre o Paint.", None, OPEN("Paint")),
    ("abre as configurações", None, OPEN("Configurações")),
    ("abre as configuracoes", None, OPEN("Configurações")),
    ("abre o programa bloco de notas", None, OPEN("Bloco de notas")),
    # edição
    ("desfaz", None, ["press control+z"]),
    ("Desfazer.", None, ["press control+z"]),
    ("refaz", None, ["press control+y"]),
    ("copia", None, ["press control+c"]),
    ("Cola aqui.", None, ["press control+v"]),
    ("recorta", None, ["press control+x"]),
    ("Seleciona tudo", None, ["press control+a"]),
    ("salva", None, ["press control+s"]),
    ("salvar o arquivo", None, ["press control+s"]),
    # abas e navegador
    ("Próxima aba.", None, ["press control+tab"]),
    ("proxima aba", None, ["press control+tab"]),
    ("vai para a próxima aba", None, ["press control+tab"]),
    ("aba anterior", None, ["press control+shift+tab"]),
    ("Nova aba", CHROME, ["press control+t"]),
    ("abre uma nova aba", "Google Chrome", ["press control+t"]),
    ("fecha a aba", CHROME, ["press control+w"]),
    ("Fecha essa aba.", "msedge.exe", ["press control+w"]),
    ("Volta.", CHROME, ["press alt+left"]),
    ("volta a página", "msedge.exe", ["press alt+left"]),
    ("avança", "firefox.exe", ["press alt+right"]),
    ("Atualiza a página.", CHROME, ["press control+r"]),
    ("recarrega", CHROME, ["press control+r"]),
    ("busca na página", CHROME, ["press control+f"]),
    ("tela cheia", CHROME, ["press f11"]),
    ("aumenta o zoom", CHROME, ["press control+="]),
    ("diminui o zoom", "msedge.exe", ["press control+-"]),
    # janelas
    ("fecha a janela", None, ["press alt+f4"]),
    ("Maximiza", None, ["press win+up"]),
    ("maximiza essa janela aí", None, ["press win+up"]),
    ("minimiza a janela", None, ["press win+down"]),
    ("minimiza tudo", None, ["press win+d"]),
    ("mostra a área de trabalho", None, ["press win+d"]),
    ("troca de janela", None, ["press alt+tab"]),
    # rolagem (sem ponteiro: centro da imagem)
    ("rola para baixo", None, ["scroll 640 360 0 360"]),
    ("Rola pra baixo.", None, ["scroll 640 360 0 360"]),
    ("Por favor, rola para baixo agora.", None, ["scroll 640 360 0 360"]),
    ("rola para baixo, por favor", None, ["scroll 640 360 0 360"]),
    ("desce a página", None, ["scroll 640 360 0 360"]),
    ("rola pra cima", None, ["scroll 640 360 0 -360"]),
    ("sobe um pouco", None, ["scroll 640 360 0 -120"]),
    ("rola a página para baixo bastante", None, ["scroll 640 360 0 960"]),
    ("rola pra cima 5 vezes", None, ["scroll 640 360 0 -600"]),
    ("rola para baixo duas vezes", None, ["scroll 640 360 0 240"]),
    ("desce uma página", None, ["scroll 640 360 0 612"]),
    ("desce meia página", None, ["scroll 640 360 0 306"]),
    ("sobe duas páginas", None, ["scroll 640 360 0 -1224"]),
    ("página abaixo", None, ["scroll 640 360 0 612"]),
    ("vai para o topo", None, ["press control+home"]),
    ("vai pro final da página", None, ["press control+end"]),
    # teclas
    ("aperta enter", None, ["press return"]),
    ("Aperta a tecla Enter.", None, ["press return"]),
    ("aperta esc", None, ["press escape"]),
    ("aperta control s", None, ["press control+s"]),
    ("pressiona control mais c", None, ["press control+c"]),
    ("Aperta Ctrl+Shift+T", None, ["press control+shift+t"]),
    ("aperta alt f4", None, ["press alt+f4"]),
    ("aperta seta para baixo", None, ["press down"]),
    ("aperta f5", None, ["press f5"]),
    ("aperta delete", None, ["press forwarddelete"]),
    ("aperta backspace", None, ["press backspace"]),
    ("aperta espaço", None, ["press space"]),
    ("dá um enter", None, ["press return"]),
    ("Enter.", None, ["press return"]),
    # digitação: o texto mantém maiúsculas e acentos, sem o ponto final da fala
    ("escreve bom dia", None, ['type "bom dia"']),
    ("Escreve bom dia pessoal.", None, ['type "bom dia pessoal"']),
    ("Digita: Olá mundo.", None, ['type "Olá mundo"']),
    ("Digite 12345", None, ['type "12345"']),
    ("por favor, escreve obrigado", None, ['type "obrigado"']),
    # volume
    ("aumenta o volume", None, ["press volumeup"] * 5),
    ("diminui o volume", None, ["press volumedown"] * 5),
    ("abaixa o som", None, ["press volumedown"] * 5),
    # "digita enter" pede a tecla, não a palavra (PT-5)
    ("Digita enter", None, ["press return"]),
    ("digita tab.", None, ["press tab"]),
    ("escreve oi tudo bem", None, ['type "oi tudo bem"']),
]


@pytest.mark.parametrize("text, app, expected", POSITIVE)
def test_frase_vira_linhas(text, app, expected):
    assert lines(text, app) == expected


NEGATIVE = [
    "abre o excel e soma a coluna",
    "abre o arquivo do cliente",
    "abre o arquivo do cliente no excel e soma a coluna",
    "abre o chrome e entra no gmail",
    "abre o chrome, depois o word",
    "abre o relatório",
    "abre a planilha de vendas",
    "abre a pasta downloads",
    "abre o site do banco",
    "abre",
    "abre o spotify",  # aplicativo fora da tabela
    "escreve um e-mail para o João",
    "escreve uma resposta educada",
    "digita meu endereço",
    "escreve bom dia, tudo bem?",
    'escreve "bom dia"',
    "escreve obrigado e envia",
    "escreve bom dia e aperta enter",
    "escreve no campo de busca jarvis",
    "escreve bom dia para o João no WhatsApp",
    "escreve obrigado por favor",
    "escreve",
    "volta para a caixa de entrada",
    "volta pro começo do vídeo",
    "fecha tudo",
    "fecha o chrome",
    "fecha",
    "pode fechar a aba do youtube",
    "copia o texto do primeiro parágrafo",
    "cola no word",
    "seleciona tudo e apaga",
    "rola para baixo até achar o botão comprar",
    "rola até o preço",
    "rola para baixo 99 vezes",
    "desce o volume do vídeo",
    "atualiza a planilha",
    "atualiza o windows",
    "minimiza o chrome",
    "maximiza o word",
    "aperta o botão azul",
    "aperta enviar",
    "aperta s t",
    "clica no botão enviar",
    "clica em salvar",
    "clica",
    "salva como pdf",
    "desfaz as últimas três alterações",
    "próxima aba e fecha",
    "nova aba com o gmail",
    "procura jarvis na página",
    "para baixo",
    "o que é isso?",
    "qual a previsão do tempo",
    "rola para baixo?",
    '"desfaz"',
    "",
    "   ",
    "rola para baixo\nabre o chrome",
    # sem rolagem recente, "mais" e "de novo" não têm o que repetir
    "mais",
    "de novo",
    # PT-1: "escreve ..." com ação seguinte, destino, modo ou conteúdo a redigir
    "Escreve bom dia e dá enter.",
    "Escreve bom dia e pressiona enter",
    "Escreve bom dia e confirma",
    "Escreve 100 na B2",
    "Escreve João no nome",
    "Escreve total na linha 5",
    "Escreve oi no grupo da família",
    "Escreve bom dia em negrito",
    "Escreve bom dia duas vezes",
    "Escreve de novo",
    "Escreve bom dia mais devagar",
    "Escreva e-mail ao cliente informando o atraso",
    "Escreve resumo da reunião",
    "Escreve 5 parágrafos explicando ICMS",
    "Digita CNPJ da empresa",
    "Digita CNPJ",
    "Escreve data de hoje",
    "Escreve bom dia pessoal tudo bem com vocês",  # mais que uma frase curta
    # PT-5: ênclise com hífen e nomes de tecla que não são "tecle isto"
    "Escreve-me um texto",
    "digita windows",
    "digita delete",
    # PT-4: paginação e "atualiza" sozinho não são histórico / recarregar
    "Próxima página",
    "Página anterior",
    "Atualiza",
    "Atualizar",
    # PT-7: a tecla de mudo alterna; sem ler o estado, o modelo decide
    "Tira o som",
    "Sem som",
    "Mudo",
    "muta",
    "silencia o som",
]


@pytest.mark.parametrize("text", NEGATIVE)
def test_o_resto_vai_para_o_modelo(text):
    assert instant_pt.match_pt(text, app=CHROME) is None


BROWSER_PHRASES = [
    "volta",
    "avança",
    "recarrega",
    "atualiza a página",
    "nova aba",
    "fecha a aba",
    "busca na página",
    # PT-2: no Excel F11 cria planilha de gráfico e Ctrl+- exclui células
    "tela cheia",
    "mais zoom",
    "diminui o zoom",
]


@pytest.mark.parametrize("text", BROWSER_PHRASES)
@pytest.mark.parametrize("app", [None, "explorer.exe", "code.exe", "winword.exe", "notepad.exe", "excel.exe"])
def test_atalho_de_navegador_so_no_navegador(text, app):
    assert instant_pt.match_pt(text, app=app) is None
    assert instant_pt.match_pt(text, app=CHROME) is not None
    assert instant_pt.BROWSER_ONLY_PT >= {"back", "forward", "reload", "new_tab", "close_tab", "find"}
    assert instant_pt.BROWSER_ONLY_PT >= {"fullscreen", "zoom_in", "zoom_out"}


def test_rolagem_no_ponteiro_e_repeticao():
    assert lines("rola para baixo", pointer=(100, 200)) == ["scroll 100 200 0 360"]
    # ponteiro fora da imagem: centro
    assert lines("rola para baixo", pointer=(5000, 200)) == ["scroll 640 360 0 360"]
    last = (10.0, 0, 360)
    assert lines("de novo", last_scroll=last, now=12.0) == ["scroll 640 360 0 360"]
    assert lines("Mais.", last_scroll=last, now=12.0) == ["scroll 640 360 0 360"]
    assert lines("mais um pouco", last_scroll=last, now=12.0) == ["scroll 640 360 0 180"]
    assert lines("de novo", last_scroll=last, now=10.0 + instant.REPEAT_WINDOW_S + 1) is None


def test_minimizar_depende_da_janela():
    assert lines("minimiza", maximized=False) == ["press win+down"]
    assert lines("Minimiza.", maximized=True) == ["press win+down", "wait 250", "press win+down"]
    intent = instant_pt.match_pt("minimiza")
    with pytest.raises(instant.InstantError):  # estado desconhecido: quem chama manda para o modelo
        instant_pt.plan_pt(intent, W, H, maximized=None)
    assert lines("restaura a janela", maximized=True) == ["press win+down"]
    with pytest.raises(instant.InstantError):  # Win+Baixo minimizaria uma janela que não está maximizada
        instant_pt.plan_pt(instant_pt.match_pt("restaura a janela"), W, H, maximized=False)


def test_tabela_de_aplicativos_extensivel(monkeypatch):
    assert instant_pt.match_pt("abre o spotify") is None
    monkeypatch.setenv("FREEFALL_INSTANT_PT_APPS", 'Spotify=Spotify; vs code = Visual Studio Code;ruim="x";semvalor')
    assert lines("abre o spotify") == OPEN("Spotify")
    assert lines("Abre o VS Code.") == OPEN("Visual Studio Code")
    assert instant_pt.match_pt("abre o ruim") is None
    assert lines("abre a calculadora") == OPEN("Calculadora")  # a tabela fixa continua valendo


def test_toda_linha_emitida_e_um_comando_valido():
    emitted = set(instant_pt.example_lines(W, H))
    for text, app, expected in POSITIVE:
        emitted |= set(expected)
    assert len(emitted) > 150
    try:
        from freefall.act.windows import VK_NAMES
    except Exception:  # fora do Windows o backend não importa
        VK_NAMES = None
    for line in sorted(emitted):
        cmd = parse_line(line, width=W, height=H)
        assert isinstance(cmd, Command), (line, cmd)
        if line.startswith("press "):
            keys = parse_combo(line.split(" ", 1)[1])
            assert keys, line
            if VK_NAMES is not None:
                assert all(k in VK_NAMES for k in keys), line
    # toda tecla e atalho das tabelas está na amostra
    for _, keys, _ in instant_pt.SHORTCUTS.values():
        assert "press " + "+".join(keys) in emitted
    for key in instant_pt.KEY_WORDS.values():
        assert f"press {key}" in emitted
    for typed in instant_pt.APPS.values():
        assert f'type "{typed}"' in emitted


def test_nomes_de_tecla_no_windows():
    # No Windows "delete" é a tecla Delete (forwarddelete) e "backspace" é o 0x08.
    from freefall.act.keys import normalize_key

    assert normalize_key("forwarddelete") == "forwarddelete"
    assert normalize_key("backspace") == "delete"
    assert parse_combo("win+down") == ["cmd", "down"]
    assert parse_combo("alt+f4") == ["option", "f4"]
    assert parse_combo("control+=") == ["control", "="]
    assert parse_combo("control+-") == ["control", "-"]


def test_portao_de_seguranca_do_jarvis():
    # jarvis.ps1 usa FREEFALL_RISK_CHECK=off: nenhuma linha chama o decisor, e só
    # fechar aba/janela (e Win+R) pede confirmação. Nada é negado pelas regras.
    gate = SafetyGate(platform="windows", mode="off")
    asks = set()
    for line in instant_pt.example_lines(W, H):
        cmd = parse_line(line, width=W, height=H)
        assert not gate.needs_risk_check(cmd), line
        action = asyncio.run(gate.check(cmd)).action
        assert action in ("allow", "confirm"), (line, action)
        if action == "confirm":
            asks.add(line)
    assert {"press control+w", "press alt+f4"} <= asks
    assert "press return" not in asks and "press win" not in asks and "press control+v" not in asks


# ------------------------------------------------------------------ execução
DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


class Tele:
    def __init__(self):
        self.events = []

    def event(self, type_, **fields):
        self.events.append((type_, fields))


def make(confirm=None, live=False, dry_run=True):
    """Um Brain de verdade com backend de simulação: o modelo nunca é chamado."""
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", W, H, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=[], chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    tele = Tele()
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, platform="windows", mode="off", confirm=confirm, live=live),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=3, dry_run=dry_run),
        printer=lambda msg: None,
        telemetry=tele,
    )
    return brain, provider, backend, tele


def keys_down(backend):
    return [e.key for e in backend.posted if e.kind == "key_down"]


def test_executa_todas_as_linhas_sem_modelo():
    brain, provider, backend, tele = make()
    plan = OPEN("Bloco de notas")
    plan = [line.replace("wait 500", "wait 1").replace("wait 800", "wait 1") for line in plan]
    result = asyncio.run(instant_pt.run_instant(brain, plan, "abre o bloco de notas", "open_known"))
    assert isinstance(result, RunResult)
    assert (result.status, result.commands, result.turns, result.error) == ("done", 5, 0, None)
    assert [t.command for t in result.timings] == plan
    assert not provider.calls  # nenhum pedido ao modelo
    assert keys_down(backend)[0] == "cmd" and keys_down(backend)[-1] == "return"
    assert brain.task == "abre o bloco de notas"
    kinds = [k for k, _ in tele.events]
    assert kinds[0] == "instant" and kinds[-1] == "run_done" and kinds.count("timing") == 5
    done = tele.events[-1][1]
    assert done["status"] == "done" and done["commands"] == 5 and done["turns"] == 0
    # o texto digitado não vai para o registro
    assert "Bloco de notas" not in repr(tele.events)


def test_tecla_repetida_roda_todas_as_vezes():
    brain, _, backend, _ = make()
    result = asyncio.run(instant_pt.run_instant(brain, ["press volumeup"] * 5, "aumenta o volume", "volume_up"))
    assert (result.status, result.commands) == ("done", 5)
    assert keys_down(backend) == ["volumeup"] * 5


def test_botao_de_parada_interrompe_e_nao_envia_mais_nada():
    brain, provider, backend, _ = make()
    brain.killswitch.trigger("teste")
    result = asyncio.run(instant_pt.run_instant(brain, ["press control+z"], "desfaz", "undo"))
    assert (result.status, result.commands) == ("stopped", 0)
    assert not backend.posted and not provider.calls


def test_parada_no_meio_da_sequencia():
    brain, _, backend, _ = make()
    original = brain._dispatch

    async def dispatch(cmd, timing, frame, *a, **k):
        await original(cmd, timing, frame, *a, **k)
        brain.killswitch.trigger("Esc x2")  # a pessoa aperta Esc duas vezes depois da 1ª linha

    brain._dispatch = dispatch
    plan = ["press win", 'type "Word"', "press return"]
    result = asyncio.run(instant_pt.run_instant(brain, plan, "abre o word", "open_known"))
    assert (result.status, result.commands) == ("stopped", 1)
    assert keys_down(backend) == ["cmd"]


def test_linha_recusada_nao_envia_nada():
    brain, provider, backend, tele = make()
    result = asyncio.run(instant_pt.run_instant(brain, ["press control+z", "press naoexiste"], "x", "undo"))
    assert result.status == "error" and result.commands == 0 and "recusada" in result.error
    assert not backend.posted and not provider.calls and not tele.events


def test_linha_negada_pelo_portao_para_a_sequencia():
    brain, provider, backend, _ = make()
    # as regras do portão negam este texto mesmo com a nota de risco desligada
    result = asyncio.run(
        instant_pt.run_instant(brain, ["press control+a", 'type "sudo rm -rf /"', "press return"], "x", "type")
    )
    assert result.status == "error" and result.commands == 1 and result.error
    assert keys_down(backend) == ["control", "a"]  # o Enter depois da linha negada não roda
    assert not provider.calls


@pytest.mark.parametrize("answer, status", [(True, "done"), (False, "stopped")])
def test_fechar_janela_pede_confirmacao(answer, status):
    asked = []

    async def confirm(cmd, verdict):
        asked.append(cmd.raw)
        return answer

    brain, _, backend, _ = make(confirm=confirm, live=True)
    result = asyncio.run(instant_pt.run_instant(brain, ["press alt+f4"], "fecha a janela", "close_window"))
    assert asked == ["press alt+f4"]
    assert result.status == status
    assert bool(backend.posted) is answer


def test_try_instant_planeja_executa_e_guarda_a_rolagem(monkeypatch):
    monkeypatch.setitem(instant_pt._LAST_SCROLL, "v", None)
    brain, provider, backend, _ = make()
    said = []
    pending = instant_pt.detect("Rola para baixo.", window=lambda: ("chrome.exe", True))
    assert pending is not None and pending.intent.kind == "scroll" and pending.maximized is True
    result = asyncio.run(instant_pt.try_instant(brain, pending, "Rola para baixo.", said.append))
    assert result.status == "done" and result.commands == 1
    assert [e.kind for e in backend.posted if e.kind == "scroll"]
    assert said and said[0].startswith("instant: scroll -> scroll ") and "(simulado)" in said[0]
    assert instant_pt._LAST_SCROLL["v"][1:] == (0, 360)
    # "de novo" agora repete a rolagem
    again = instant_pt.detect("de novo", window=lambda: ("chrome.exe", True))
    assert again is not None and again.intent.kind == "repeat"
    assert not provider.calls


def test_try_instant_devolve_none_antes_de_enviar_qualquer_coisa():
    brain, _, backend, _ = make()
    said = []
    # "minimiza" sem saber se a janela está maximizada: o modelo decide
    pending = instant_pt.detect("minimiza", window=lambda: (None, None))
    assert pending is not None
    assert asyncio.run(instant_pt.try_instant(brain, pending, "minimiza", said.append)) is None
    assert not backend.posted and "modelo" in said[0]
    # fora do navegador "volta" nem é reconhecido
    assert instant_pt.detect("volta", window=lambda: ("explorer.exe", False)) is None


# ---------------------------------------------- PT-6: "de novo" só logo após a rolagem
def test_outro_comando_no_meio_esquece_a_rolagem(monkeypatch):
    chrome = lambda: ("chrome.exe", False)  # noqa: E731
    monkeypatch.setitem(instant_pt._LAST_SCROLL, "v", None)
    brain, _, _, _ = make()
    run = lambda text: asyncio.run(  # noqa: E731
        instant_pt.try_instant(brain, instant_pt.detect(text, window=chrome), text)
    )
    assert run("desce").status == "done"
    assert instant_pt._LAST_SCROLL["v"] is not None
    assert run("cola").status == "done"  # outro comando instantâneo no meio
    assert instant_pt._LAST_SCROLL["v"] is None
    assert instant_pt.detect("de novo", window=chrome) is None
    assert instant_pt.detect("continua", window=chrome) is None


def test_pedido_para_o_modelo_no_meio_esquece_a_rolagem(monkeypatch):
    chrome = lambda: ("chrome.exe", False)  # noqa: E731
    monkeypatch.setitem(instant_pt._LAST_SCROLL, "v", (100.0, 0, 360))
    assert instant_pt.detect("de novo", window=chrome, now=105.0) is not None  # ainda vale
    assert instant_pt.detect("abre o relatório de vendas", window=chrome, now=106.0) is None  # vai para o modelo
    assert instant_pt._LAST_SCROLL["v"] is None
    assert instant_pt.detect("de novo", window=chrome, now=107.0) is None
    monkeypatch.setitem(instant_pt._LAST_SCROLL, "v", (100.0, 0, 360))
    instant_pt.forget_scroll()
    assert instant_pt._LAST_SCROLL["v"] is None


# ------------------------------- PT-3 / SAFE-5: só digita com o Iniciar na frente
def live_brain(monkeypatch):
    """Brain fora da simulação, mas com o backend de teste: nada vai para a área
    de trabalho. As esperas ficam curtas."""
    monkeypatch.setattr(instant_pt, "OPEN_WAIT_START_MS", 1)
    monkeypatch.setattr(instant_pt, "OPEN_WAIT_SEARCH_MS", 1)
    monkeypatch.setattr(instant_pt, "START_POLL_S", 0.001)
    monkeypatch.setattr(instant_pt, "START_TIMEOUT_S", 0.01)
    return make(dry_run=False)


def fake_window(*answers):
    """Devolve as respostas em ordem; a última se repete. Conta as leituras."""
    seq = list(answers)
    calls = []

    def window():
        calls.append(1)
        return (seq.pop(0) if len(seq) > 1 else seq[0]), False

    window.calls = calls
    return window


def open_calc(brain, window, said=None):
    pending = instant_pt.detect("abre a calculadora", window=lambda: ("excel.exe", False))
    assert pending is not None and pending.intent.kind == "open_known"
    out = said.append if said is not None else None
    return asyncio.run(instant_pt.try_instant(brain, pending, "abre a calculadora", out, window=window))


def test_abrir_digita_quando_o_iniciar_esta_na_frente(monkeypatch):
    brain, provider, backend, _ = live_brain(monkeypatch)
    # 1ª leitura (antes do Win): Excel; depois o Iniciar demora duas leituras
    window = fake_window("excel.exe", "excel.exe", "excel.exe", "searchhost.exe")
    result = open_calc(brain, window)
    assert (result.status, result.commands, result.error) == ("done", 5, None)
    assert keys_down(backend)[0] == "cmd" and keys_down(backend)[-1] == "return"
    assert len(backend.posted) > 4  # Win, o texto e o Enter
    assert not provider.calls


@pytest.mark.parametrize("after", ["excel.exe", "mstsc.exe", None])
def test_abrir_nao_digita_se_o_iniciar_nao_abriu(monkeypatch, after):
    brain, provider, backend, tele = live_brain(monkeypatch)
    result = open_calc(brain, fake_window("excel.exe", after))
    assert result is not None and result.status == "error"  # Win já foi: não volta ao modelo
    assert "Iniciar" in result.error
    assert result.commands == 2  # só "press win" e a espera
    assert keys_down(backend) == ["cmd"]  # nem o texto, nem Enter, nem Esc
    assert [e.kind for e in backend.posted if e.kind not in ("key_down", "key_up")] == []
    assert not provider.calls
    assert tele.events[-1][1]["status"] == "error"


@pytest.mark.parametrize("before, why", [(None, "ler a janela"), ("searchhost.exe", "já está aberto")])
def test_abrir_vai_para_o_modelo_sem_enviar_nada(monkeypatch, before, why):
    # Sem ler a janela da frente não dá para conferir depois; com o Iniciar já
    # aberto a tecla Win o fecharia. Nada é enviado: o modelo assume.
    brain, _, backend, _ = live_brain(monkeypatch)
    said = []
    assert open_calc(brain, fake_window(before), said) is None
    assert not backend.posted
    assert why in said[-1] and "modelo" in said[-1]


def test_abrir_em_simulacao_nao_le_a_janela(monkeypatch):
    brain, _, _, _ = make()  # dry_run=True
    monkeypatch.setattr(instant_pt, "OPEN_WAIT_START_MS", 1)
    monkeypatch.setattr(instant_pt, "OPEN_WAIT_SEARCH_MS", 1)
    window = fake_window(None)
    result = open_calc(brain, window)
    assert (result.status, result.commands) == ("done", 5)
    assert not window.calls


def test_so_liga_com_a_variavel_e_no_windows(monkeypatch):
    monkeypatch.delenv("FREEFALL_INSTANT_PT", raising=False)
    assert not instant_pt.enabled("win32")
    monkeypatch.setenv("FREEFALL_INSTANT_PT", "1")
    assert instant_pt.enabled("win32") and not instant_pt.enabled("darwin")
    monkeypatch.setenv("FREEFALL_INSTANT_PT", "0")
    assert not instant_pt.enabled("win32")
