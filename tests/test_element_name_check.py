"""Ajuste local (Jarvis): o piso de nome de FREEFALL_ELEMENT_NAME_CHECK=1.

- SAFE-6: as palavras de ação em português que um escritório de contabilidade
  encontra (transmitir, emitir, assinar, estornar...) pedem confirmação.
- SAFE-3: o mesmo piso vale para um clique por coordenadas que cai num
  elemento da tabela do turno e para Return/Espaço com o foco num botão.

Tudo aqui é chamada pura do portão de segurança, ou o Brain com provedor,
tabela e teclado falsos: sem rede, sem microfone, sem mouse nem teclado.
"""

import asyncio

import pytest
from brain_host import as_brain_host

from freefall.act.executor import Executor
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.elements import ElementTable, parse_table
from freefall.safety.gate import SafetyGate, element_name_check_on, extra_risky_name
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

W, H = 400, 300

# Nomes de botão que não têm volta num escritório de contabilidade.
ASKS = [
    "Transmitir", "Transmitir Declaração", "Transmite", "TRANSMITIR DCTF",
    "Emitir", "Emitir nota", "Emitir NF-e", "Emita",
    "Protocolar", "Protocolar pedido",
    "Assinar", "Assinar e transmitir", "Assine",
    "Autorizar", "Autorizar nota",
    "Cancelar nota", "Cancelar a nota", "Cancelar NF-e", "Cancelar NFS-e", "Cancelar boleto", "Cancelar lançamento",
    "Estornar", "Estornar pagamento", "Estorna",
    "Baixar título", "Baixar titulo", "Baixar os títulos", "Baixar parcela", "Dar baixa",
    "Quitar", "Quitar parcela",
    "Aprovar", "Aprovar folha",
    "Deletar", "Excluir", "Exclui", "Remover", "Apagar", "Apaga",
    "Enviar", "Pagar", "Transferir", "Transfere",
    "Finalizar", "Concluir pagamento", "Descartar",
    "btn_transmitir", "Emitir_nota",
]  # fmt: skip
# Só leem, só montam um documento, ou desistem: seguem sem perguntar.
PLAIN = [
    "Salvar", "Cancelar", "Fechar", "Voltar", "OK", "Abrir", "Novo", "Pesquisar", "Consultar", "Visualizar",
    "Imprimir", "Gerar guia", "Gerar relatório", "Baixar", "Baixar arquivo", "Baixar PDF", "Baixar XML",
    "Protocolo", "Consultar protocolo", "Assinatura", "Autorização", "Aprovação", "Quitação", "Emissão",
    "Transmissão", "Notas emitidas", "Lançamento", "Lançamentos", "Concluir", "Avançar", "Atualizar",
    "Estorno", "Baixa", "Finalizados", "Cancelamento",
]  # fmt: skip


def table_of(*names: str, role: str = "button") -> ElementTable:
    els = [dict(n=i, role=role, title=name, x=20, y=30 * i - 20, w=100, h=20) for i, name in enumerate(names, 1)]
    return parse_table({"table": "t1", "frame_seq": 1, "frame": [W, H], "elements": els})


def gate(mode: str = "off") -> SafetyGate:
    return SafetyGate(None, mode=mode, live=True, platform="windows")


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")  # os portões daqui são de Windows, em qualquer OS que rode o teste
    monkeypatch.delenv("FREEFALL_RISKY_NAMES", raising=False)


@pytest.fixture
def name_check(monkeypatch):
    monkeypatch.setenv("FREEFALL_ELEMENT_NAME_CHECK", "1")
    assert element_name_check_on()


# --- SAFE-6: a lista de palavras ----------------------------------------------


@pytest.mark.parametrize("name", ASKS)
def test_action_word_in_the_name_asks_on_press(name_check, name):
    cmd = parse_line("press #1", elements=table_of(name))
    v = gate().rule_check(cmd)
    assert v is not None and v.action == "confirm" and v.reason.startswith("target is button"), (name, v)
    assert asyncio.run(gate().assess(cmd)).action == "confirm"


@pytest.mark.parametrize("name", PLAIN)
def test_reading_or_backing_out_does_not_ask(name_check, name):
    cmd = parse_line("press #1", elements=table_of(name))
    assert gate().rule_check(cmd) is None, name
    assert asyncio.run(gate().assess(cmd)).action == "allow", name


def test_extra_words_ignore_accents_and_case_and_need_a_whole_word(name_check):
    assert extra_risky_name("BAIXAR TÍTULO") and extra_risky_name("baixar titulo")
    assert extra_risky_name("Cancelar Lançamento") and extra_risky_name("cancelar lancamento")
    assert extra_risky_name("Dar baixa no título")
    # Palavra inteira: o radical dentro de outra palavra não conta.
    for word in ("Assinatura digital", "Emitirei", "Reemitir", "Quitanda", "Aprovados", "Transmitiram"):
        assert not extra_risky_name(word), word


def test_office_words_can_be_added_by_env(name_check, monkeypatch):
    cmd = parse_line("press #1", elements=table_of("Encerrar Exercício"))
    assert gate().rule_check(cmd) is None
    monkeypatch.setenv("FREEFALL_RISKY_NAMES", "retificar, encerrar exercicio ,, ")
    assert gate().rule_check(cmd).action == "confirm"
    assert gate().rule_check(parse_line("press #1", elements=table_of("RETIFICAR"))).action == "confirm"
    assert gate().rule_check(parse_line("press #1", elements=table_of("Encerrar"))) is None
    assert gate().rule_check(parse_line("press #1", elements=table_of("Retificadora"))) is None


def test_ok_in_a_dialog_about_an_action_word_asks_and_cancel_does_not(name_check):
    els = [
        dict(n=1, role="button", title="OK", dialog="Transmitir a declaração agora?", x=1, y=1, w=9, h=9),
        dict(n=2, role="button", title="Cancelar", dialog="Transmitir a declaração agora?", x=1, y=20, w=9, h=9),
    ]
    table = parse_table({"table": "t1", "frame_seq": 1, "frame": [100, 100], "elements": els})
    assert gate().rule_check(parse_line("press #1", elements=table)).action == "confirm"
    assert gate().rule_check(parse_line("press #2", elements=table)) is None


# --- SAFE-3: clique por coordenadas e Return no mesmo controle ------------------


def el(name: str, role: str = "button") -> dict:
    return dict(n=3, role=role, title=name, x=100, y=100, w=80, h=30)


def click(line: str = "click 140 115"):
    return parse_line(line, width=W, height=H)


@pytest.mark.parametrize("name", ["Excluir", "Transmitir", "Emitir nota", "Delete"])
@pytest.mark.parametrize("line", ["click 140 115", "double 140 115"])
def test_pixel_click_inside_a_risky_element_asks(name_check, name, line):
    target = el(name)
    v = asyncio.run(gate().assess(click(line), targets=[target]))
    assert v.action == "confirm" and v.reason.startswith("target is button") and name in v.reason, v
    # Só o texto do alvo (`under`), como o servidor manda: também pergunta.
    v = asyncio.run(gate().assess(click(line), under=f'button "{name}"'))
    assert v.action == "confirm" and v.reason.startswith("target is button"), v


def test_pixel_click_elsewhere_runs_as_before(name_check):
    assert asyncio.run(gate().assess(click(), targets=[el("Salvar")])).action == "allow"
    assert asyncio.run(gate().assess(click(), targets=[el("Cancelar")])).action == "allow"
    assert asyncio.run(gate().assess(click())).action == "allow"  # fora da tabela: nada a conferir
    # Mover, rolar e arrastar não entram.
    for line in ("move 140 115", "scroll 140 115 0 3"):
        assert asyncio.run(gate().assess(click(line), targets=[el("Excluir")])).action == "allow", line


@pytest.mark.parametrize("line", ["press return", "press space", "hold return"])
def test_return_or_space_on_a_focused_risky_button_asks(name_check, line):
    cmd = parse_line(line, width=W, height=H)
    v = asyncio.run(gate().assess(cmd, targets=[el("Excluir lançamento")]))
    assert v.action == "confirm" and "Excluir" in v.reason, v
    assert asyncio.run(gate().assess(cmd, targets=[el("Transmitir")])).action == "confirm"
    assert asyncio.run(gate().assess(cmd, targets=[el("Salvar")])).action == "allow"
    assert asyncio.run(gate().assess(cmd)).action == "allow"  # foco desconhecido: como antes com a nota desligada


def test_return_in_a_text_field_does_not_start_asking(name_check):
    # O nome de um campo ("Enviar mensagem", "Valor do pagamento") não faz
    # cada Return pedir confirmação; nem digitar texto com espaço.
    ret = parse_line("press return", width=W, height=H)
    for role in ("field", "combobox", "document"):
        assert asyncio.run(gate().assess(ret, targets=[el("Enviar mensagem", role)])).action == "allow", role
    typed = parse_line('type "nota de pagamento"', width=W, height=H)
    assert asyncio.run(gate().assess(typed, targets=[el("Excluir")])).action == "allow"
    tab = parse_line("press tab", width=W, height=H)
    assert asyncio.run(gate().assess(tab, targets=[el("Excluir")])).action == "allow"


def test_pixel_name_check_is_off_without_the_env(monkeypatch):
    monkeypatch.delenv("FREEFALL_ELEMENT_NAME_CHECK", raising=False)
    assert asyncio.run(gate().assess(click(), targets=[el("Excluir")])).action == "allow"
    ret = parse_line("press return", width=W, height=H)
    assert asyncio.run(gate().assess(ret, targets=[el("Excluir")])).action == "allow"


def test_a_denied_line_stays_denied(name_check):
    v = asyncio.run(gate().assess(parse_line('type "rm -rf /"', width=W, height=H), targets=[el("Excluir")]))
    assert v.action == "deny"


# --- De ponta a ponta: o Brain entrega ao portão o elemento sob o clique --------


class Backend:
    max_type_chars = 1000

    def __init__(self):
        self.events = []

    def post(self, ev):
        self.events.append(ev)


class Store:
    """A tabela do turno, como `WinElementStore` a entrega ao Brain."""

    def __init__(self, table: ElementTable):
        self.latest = table

    def clear(self) -> None:
        pass

    def for_frame(self, width: int, height: int):
        return self.latest

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.3):
        return self.latest


def run_brain(script: list[str], confirm_answer: bool):
    from freefall.brain import Brain, BrainConfig
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider

    asked: list[tuple[str, str]] = []

    async def confirm(cmd, verdict) -> bool:
        asked.append((cmd.raw, verdict.reason))
        return confirm_answer

    table = table_of("Salvar", "Excluir lançamento")  # #2 em x 20..120, y 40..60
    clock, ks, backend = SessionClock(), KillSwitch(), Backend()
    ring = FrameRing()
    display = DisplayGeometry(0, 0.0, 0.0, float(W), float(H), 1.0, True)
    ring.push(Frame(b"\xff\xd8jpeg", W, H, clock.now(), display=display))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=FakeProvider(script=script, chunk=5),
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks, live=True),
        gate=SafetyGate(decider, mode="off", live=True, platform="windows", confirm=confirm),
        clock=clock,
        killswitch=ks,
        elements=Store(table),
        config=BrainConfig(max_turns=2, verify_done=False, dry_run=False),
        printer=lambda msg: None,
    )
    asyncio.run(brain.run("teste"))
    return asked, backend.events


def test_brain_asks_before_a_pixel_click_on_a_risky_button(name_check):
    asked, events = run_brain(["click 60 50\n", 'done "ok"\n'], confirm_answer=False)
    assert len(asked) == 1 and asked[0][0].startswith("click 60 50"), asked
    assert asked[0][1].startswith('target is button "Excluir lançamento"'), asked
    assert not [e for e in events if e.kind.startswith("mouse")]  # não confirmado: nenhum clique


def test_brain_clicks_a_plain_button_without_asking(name_check):
    asked, events = run_brain(["click 60 20\n", 'done "ok"\n'], confirm_answer=False)
    assert asked == [] and [e for e in events if e.kind == "mouse_down"]


def test_brain_without_the_env_clicks_as_before(monkeypatch):
    monkeypatch.delenv("FREEFALL_ELEMENT_NAME_CHECK", raising=False)
    asked, events = run_brain(["click 60 50\n", 'done "ok"\n'], confirm_answer=False)
    assert asked == [] and [e for e in events if e.kind == "mouse_down"]
