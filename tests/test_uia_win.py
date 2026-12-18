"""Ajuste local (Jarvis): a ponte Python do ajudante `freefall-uia`.

O ajudante de verdade (Rust, UI Automation) não roda aqui: um ajudante FALSO
em Python fala o mesmo protocolo de linhas JSON. Sem rede, sem microfone, sem
mouse nem teclado, sem ler a tela.
"""

import asyncio
import json
import sys
import textwrap
import time
from dataclasses import replace

import pytest

from freefall.act.executor import Executor
from freefall.act.mapping import Mapping
from freefall.act.uia_win import ACT_UNCONFIRMED, UiaHelper, WinElementStore
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

# Dois monitores 1920x1080 lado a lado, o da esquerda em x negativo (display=-1).
DISPLAY = DisplayGeometry(0, -1920.0, 0.0, 3840.0, 1080.0, 1.0, True)
W, H = 1568, 441

# O ajudante falso. Elementos em coordenadas de TELA; ele converte para pixels
# da imagem com a mesma conta de clients/windows/src/uia.rs `frame_rect`.
FAKE = textwrap.dedent(
    r"""
    import json, os, sys, time
    log, mode, state = sys.argv[1], sys.argv[2], sys.argv[3]
    SCREEN = [
        {"n": 1, "role": "button", "title": "Salvar", "rect": [-1820, 200, 80, 40]},
        {"n": 2, "role": "field", "label": "Nome", "rect": [960, 540, 300, 30]},
        {"n": 3, "role": "button", "title": "Enviar", "rect": [1500, 900, 100, 40]},
        {"n": 4, "role": "button", "title": "Fora", "rect": [5000, 5000, 10, 10]},
    ]
    def frame_rect(s, region, frame):
        sx, sy = frame[0] / region[2], frame[1] / region[3]
        return [round((s[0] - region[0]) * sx), round((s[1] - region[1]) * sy), round(s[2] * sx), round(s[3] * sy)]
    serial = 0
    for line in sys.stdin:
        req = json.loads(line)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(req) + "\n")
        op = req.get("op")
        if op == "ping":
            out = {"ok": True}
        elif op == "tree":
            if mode == "die-once" and not os.path.exists(state):
                open(state, "w").close()
                os._exit(3)
            if mode == "slow":
                time.sleep(1.0)
            if mode == "error":
                out = {"error": "no_foreground_window"}
            else:
                serial += 1
                els = []
                for e in SCREEN:
                    x, y, w, h = frame_rect(e["rect"], req["region"], req["frame"])
                    el = {k: v for k, v in e.items() if k != "rect"}
                    el.update(x=x, y=y, w=w, h=h)
                    els.append(el)
                out = {"table": f"t{serial}", "frame_seq": req.get("seq", 0), "frame": req["frame"],
                       "elements": els, "truncated": False, "app": "notepad.exe", "ms": 7}
        elif op == "act":
            if mode == "act-hangs":
                time.sleep(5.0)
            if req["n"] == 3 or mode == "stale":
                out = {"error": "stale_target"}
            elif req["action"] == "focus" and mode == "focus-fails":
                out = {"error": "ax_focus_failed: the element did not take keyboard focus"}
            else:
                out = {"ok": True, "how": "ax-" + req["action"]}
                if req["action"] == "focus" and mode != "old-helper":
                    out["focused"] = True  # o ajudante conferiu o foco do teclado
        else:
            out = {"error": "bad_request: op"}
        out["id"] = req.get("id")
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()
    """
)


class Fake:
    def __init__(self, tmp_path, mode="ok", **kw):
        self.script = tmp_path / "fake_uia.py"
        self.script.write_text(FAKE, encoding="utf-8")
        self.log = tmp_path / "requests.jsonl"
        self.lines: list[str] = []
        self.helper = UiaHelper(
            argv=[sys.executable, str(self.script), str(self.log), mode, str(tmp_path / "state")],
            log=self.lines.append,
            **kw,
        )

    def requests(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def ops(self) -> list[str]:
        return [r["op"] for r in self.requests()]


@pytest.fixture
def fake(tmp_path):
    made: list[Fake] = []

    def make(mode="ok", **kw) -> Fake:
        kw.setdefault("tree_timeout", 10.0)
        kw.setdefault("act_timeout", 10.0)
        made.append(Fake(tmp_path, mode, **kw))
        return made[-1]

    yield make
    for f in made:
        f.helper.close()


def ring_with(seq=5, display=DISPLAY, width=W, height=H) -> FrameRing:
    ring = FrameRing(8)
    ring.push(Frame(b"", width, height, 0.0, display=display), seq=seq)
    return ring


class Backend:
    max_type_chars = 1000

    def __init__(self):
        self.events = []

    def post(self, ev):
        self.events.append(ev)


def executor(helper, live=True) -> tuple[Executor, Backend]:
    backend = Backend()
    return Executor(backend, SessionClock(), KillSwitch(), live=live, elements=helper), backend


async def table_for(f: Fake) -> ElementTable:
    table = await WinElementStore(f.helper, ring=ring_with()).wait_for(5, W, H)
    assert table is not None
    return table


def test_table_is_parsed_and_centres_match_the_screenshot(fake):
    f = fake()

    async def go():
        store = WinElementStore(f.helper, ring=ring_with())
        table = await store.wait_for(5, W, H)
        assert isinstance(table, ElementTable) and table.fits(W, H)
        assert (table.table, table.frame_seq, store.app) == ("t1", 5, "notepad.exe")
        # A região pedida é o retângulo capturado; o tamanho é o da imagem.
        req = f.requests()[-1]
        assert (req["op"], req["region"], req["frame"]) == ("tree", [-1920.0, 0.0, 3840.0, 1080.0], [W, H])
        # O elemento fora da tela não entra (parse_table).
        assert sorted(table.elements) == [1, 2, 3]
        assert table.get(1)["title"] == "Salvar" and table.get(2)["label"] == "Nome"
        # O centro de cada elemento, levado de volta à tela pela conta dos
        # cliques (Mapping.to_global), cai dentro do retângulo de tela dele.
        mapping = Mapping.for_frame(ring_with().newest())
        for n, (sx, sy, sw, sh) in {1: (-1820, 200, 80, 40), 2: (960, 540, 300, 30), 3: (1500, 900, 100, 40)}.items():
            el = table.get(n)
            gx, gy = mapping.to_global(el["x"] + el["w"] // 2, el["y"] + el["h"] // 2)
            assert sx <= gx < sx + sw and sy <= gy < sy + sh, (n, gx, gy)
        assert table.lines()[0].startswith('#1 button "Salvar" @')
        assert store.for_frame(W, H) is table and store.for_frame(W, H + 1) is None
        # O mesmo quadro de novo: sem outra leitura.
        assert await store.wait_for(5, W, H, timeout=0.2) is table
        assert f.ops().count("tree") == 1
        # Quadro novo: lê outra vez.
        assert (await store.wait_for(6, W, H)).table == "t2"
        assert any("notepad.exe" in line and "ms" in line for line in f.lines)

    asyncio.run(go())


def test_single_display_region_comes_from_the_frame(fake):
    f = fake()
    one = DisplayGeometry(2, 1920.0, 0.0, 1920.0, 1080.0, 1.0, False)

    async def go():
        store = WinElementStore(f.helper, ring=ring_with(display=one, width=1280, height=720), display=DISPLAY)
        table = await store.wait_for(5, 1280, 720)
        assert f.requests()[-1]["region"] == [1920.0, 0.0, 1920.0, 1080.0]
        assert table is None  # nenhum elemento do falso cai dentro desse monitor: turno sem tabela

    asyncio.run(go())


def test_no_geometry_means_no_table_and_no_request(fake):
    f = fake()

    async def go():
        ring = FrameRing(8)
        ring.push(Frame(b"", W, H, 0.0, display=None), seq=5)
        assert await WinElementStore(f.helper, ring=ring).wait_for(5, W, H) is None
        assert f.ops() == []
        # Sem quadro no anel vale o display escolhido no cli.
        assert await WinElementStore(f.helper, ring=FrameRing(8), display=DISPLAY).wait_for(5, W, H) is not None

    asyncio.run(go())


def test_timeout_gives_no_table_and_does_not_pile_up(fake):
    f = fake("slow", tree_timeout=0.15)
    # O Python do ajudante falso já subiu antes da parte cronometrada: a
    # partida do processo (disco frio, antivírus) fica fora da conta.
    assert f.helper.ping(30.0)

    async def go():
        store = WinElementStore(f.helper, ring=ring_with())
        t0 = time.monotonic()
        assert await store.wait_for(5, W, H) is None
        assert time.monotonic() - t0 < 0.9
        assert store.latest is None and store.for_frame(W, H) is None
        # O ajudante ainda está ocupado: o pedido seguinte volta na hora, sem empilhar.
        t0 = time.monotonic()
        assert await store.wait_for(6, W, H) is None
        assert time.monotonic() - t0 < 0.1
        assert f.helper.spawned == 1 and f.helper.stats["failed"] == 2
        # A resposta atrasada é descartada; depois dela o ajudante volta a servir.
        # Sem espera fixa: tenta até o pedido lento terminar (um pedido com o
        # ajudante ocupado volta None na hora, então nada empilha).
        f.helper.tree_timeout = 10.0
        table, end = None, time.monotonic() + 20.0
        while table is None and time.monotonic() < end:
            await asyncio.sleep(0.05)
            table = await store.wait_for(7, W, H)
        assert table is not None
        assert f.helper.spawned == 1  # o mesmo processo, não um reaberto

    asyncio.run(go())


def test_helper_error_gives_no_table(fake):
    f = fake("error")

    async def go():
        assert await WinElementStore(f.helper, ring=ring_with()).wait_for(5, W, H) is None
        assert any("no_foreground_window" in line for line in f.lines)

    asyncio.run(go())


def test_helper_death_restarts_once(fake):
    f = fake("die-once")

    async def go():
        table = await WinElementStore(f.helper, ring=ring_with()).wait_for(5, W, H)
        assert table is not None and len(table) == 3
        assert f.helper.spawned == 2
        assert f.ops() == ["tree", "tree"]

    asyncio.run(go())


def test_helper_killed_between_requests_restarts(fake):
    f = fake()

    async def go():
        store = WinElementStore(f.helper, ring=ring_with())
        assert await store.wait_for(5, W, H) is not None
        f.helper._proc.popen.kill()
        f.helper._proc.popen.wait()
        assert await store.wait_for(6, W, H) is not None
        assert f.helper.spawned == 2

    asyncio.run(go())


def test_missing_executable_disables_quietly(tmp_path):
    lines: list[str] = []
    helper = UiaHelper(str(tmp_path / "nao-existe.exe"), log=lines.append)

    async def go():
        assert await WinElementStore(helper, ring=ring_with()).wait_for(5, W, H) is None
        assert await helper.tree([0, 0, 10, 10], [10, 10]) is None
        assert (await helper.act("t1", 1, "press"))["error"].startswith("element helper unavailable")

    asyncio.run(go())
    assert helper.disabled and helper.spawned == 0
    assert sum("desligados" in line for line in lines) == 1


def test_executor_routes_press_focus_and_type(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)

        res = await ex.execute(parse_line("press #1", elements=table), None)
        assert res.error is None and res.injected and res.posted_t is not None and res.events == []
        act = f.requests()[-1]
        assert (act["op"], act["table"], act["n"], act["action"]) == ("act", "t1", 1, "press")
        assert act["element"]["role"] == "button" and set(act["element"]) == {"role", "x", "y", "w", "h"}
        assert backend.events == []  # nada de mouse nem teclado

        res = await ex.execute(parse_line("focus #2", elements=table), None)
        assert res.error is None and f.requests()[-1]["action"] == "focus" and backend.events == []

        # type #N: foco pelo ajudante, texto pelo teclado de sempre.
        res = await ex.execute(parse_line('type #2 "Olá, mundo"', elements=table), None)
        assert res.error is None and res.injected
        last = f.requests()[-1]
        assert (last["action"], last["n"]) == ("focus", 2) and "text" not in last
        assert [(e.kind, e.text) for e in backend.events] == [("unicode", "Olá, mundo")]
        assert res.events == backend.events and res.command.verb == "el_type"
        assert f.ops().count("act") == 3

    asyncio.run(go())


def test_executor_reports_stale_target_and_types_nothing(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)
        res = await ex.execute(parse_line("press #3", elements=table), None)
        assert res.error == "stale_target" and not res.injected

    asyncio.run(go())

    async def stale_field():
        g = fake("stale")
        table = await table_for(g)
        ex, backend = executor(g.helper)
        res = await ex.execute(parse_line('type #2 "x"', elements=table), None)
        assert res.error == "stale_target" and backend.events == []

    asyncio.run(stale_field())


def test_type_on_an_element_that_takes_no_text_is_refused_before_focusing(fake):
    """EL-1: `type #N` num botão focava o botão e mandava as teclas (atalhos
    do diálogo). Agora recusa antes de focar, como o cliente original."""
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)
        for text in (" ", "s", "Olá"):
            res = await ex.execute(parse_line(f'type #1 "{text}"', elements=table), None)
            assert res.error and "not a text field" in res.error and "button" in res.error, res.error
            assert "press #1" in res.error and not res.injected
        assert "act" not in f.ops() and backend.events == []  # nada focado, nada digitado
        # Sem o elemento junto (não dá para saber o papel): também recusa.
        cmd = parse_line('type #2 "x"', elements=table)
        bare = replace(cmd, args={k: v for k, v in cmd.args.items() if k != "element"})
        res = await ex.execute(bare, None)
        assert res.error and "not a text field" in res.error
        assert "act" not in f.ops() and backend.events == []
        # Num campo de texto continua valendo.
        res = await ex.execute(parse_line('type #2 "x"', elements=table), None)
        assert res.error is None and [(e.kind, e.text) for e in backend.events] == [("unicode", "x")]

    asyncio.run(go())


@pytest.mark.parametrize("mode", ["focus-fails", "old-helper"])
def test_unconfirmed_focus_types_nothing(fake, mode):
    """EL-2: sem o ajudante confirmar que o foco do teclado está no campo
    (erro `ax_focus_failed`, ou um ajudante antigo que responde ok sem
    "focused"), nenhuma tecla é enviada: iria para o campo errado."""
    f = fake(mode)

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)
        res = await ex.execute(parse_line('type #2 "123,45"', elements=table), None)
        assert res.error and res.error.startswith("ax_focus_failed") and not res.injected, res.error
        assert f.requests()[-1]["action"] == "focus" and backend.events == []
        res = await ex.execute(parse_line("focus #2", elements=table), None)
        assert res.error and res.error.startswith("ax_focus_failed") and not res.injected
        # `press #N` num botão não depende de foco.
        res = await ex.execute(parse_line("press #1", elements=table), None)
        assert res.error is None and res.injected and backend.events == []

    asyncio.run(go())


def test_type_over_the_limit_is_refused_before_focusing(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)
        backend.max_type_chars = 3
        res = await ex.execute(parse_line('type #2 "longo demais"', elements=table), None)
        assert res.error and "refused" in res.error
        assert "act" not in f.ops() and backend.events == []

    asyncio.run(go())


def test_dry_run_sends_nothing(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper, live=False)
        for line in ("press #1", "focus #2", 'type #2 "abc"'):
            res = await ex.execute(parse_line(line, elements=table), None)
            assert res.error is None and not res.injected and res.posted_t is not None
        assert "act" not in f.ops() and backend.events == []

    asyncio.run(go())


def test_kill_switch_sends_nothing(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        ex, backend = executor(f.helper)
        ex.killswitch.trigger("teste")
        res = await ex.execute(parse_line("press #1", elements=table), None)
        assert res.error == "stopped by kill switch"
        assert "act" not in f.ops()

    asyncio.run(go())


def test_without_a_sink_the_old_refusal_stays(fake):
    f = fake()

    async def go():
        table = await table_for(f)
        for live in (True, False):
            ex = Executor(Backend(), SessionClock(), KillSwitch(), live=live)
            assert ex.elements is None
            for line in ("press #1", "focus #2", 'type #2 "abc"'):
                res = await ex.execute(parse_line(line, elements=table), None)
                assert res.error == "element commands need a client with an element table"
        assert "act" not in f.ops()

    asyncio.run(go())


def test_act_timeout_says_it_may_have_run_and_frees_the_helper(fake):
    f = fake("act-hangs", act_timeout=0.2)

    async def go():
        store = WinElementStore(f.helper, ring=ring_with())
        table = await store.wait_for(5, W, H)
        ex, _ = executor(f.helper)
        res = await ex.execute(parse_line("press #1", elements=table), None)
        assert res.error == ACT_UNCONFIRMED and not res.injected
        # O ajudante travado foi fechado: a próxima leitura abre outro.
        assert await store.wait_for(6, W, H) is not None
        assert f.helper.spawned == 2

    asyncio.run(go())


def test_ping_and_close(fake):
    f = fake()
    assert f.helper.ping() is True
    popen = f.helper._proc.popen
    f.helper.close()
    assert popen.poll() is not None  # fim de stdin encerra o ajudante
    assert f.helper.ping() is True and f.helper.spawned == 2  # e ele reabre sob demanda


def test_setup_is_off_without_the_env(monkeypatch):
    from freefall.act import uia_win

    monkeypatch.delenv("FREEFALL_ELEMENTS", raising=False)
    assert uia_win.setup() == (None, None)
    monkeypatch.setenv("FREEFALL_ELEMENTS", "1")
    monkeypatch.setattr(uia_win.sys, "platform", "win32")
    monkeypatch.setenv("FREEFALL_UIA_EXE", r"C:\nao\existe\freefall-uia.exe")
    lines: list[str] = []
    assert uia_win.setup(log=lines.append) == (None, None)
    assert lines and "não encontrado" in lines[0]
    uia_win.close_shared()


# --- FREEFALL_ELEMENT_NAME_CHECK: o nome do controle pede confirmação ---------


def _table(*names: str) -> ElementTable:
    from freefall.elements import parse_table

    els = [dict(n=i, role="button", title=name, x=10, y=10 * i, w=40, h=8) for i, name in enumerate(names, 1)]
    return parse_table({"table": "t1", "frame_seq": 1, "frame": [200, 400], "elements": els})


RISKY_NAMES = [
    "Enviar", "Envia", "Excluir", "Apagar", "Deletar", "Remover", "Pagar", "Comprar", "Finalizar compra",
    "Transferir", "Confirmar pagamento", "Send", "Delete", "Remove", "Pay", "Buy", "Purchase", "Submit",
]  # fmt: skip
PLAIN_NAMES = ["Salvar", "Cancelar", "Abrir", "Pesquisar", "Nova guia", "Arquivo", "OK"]


def test_risky_element_name_asks_even_with_risk_scoring_off(monkeypatch):
    monkeypatch.setenv("FREEFALL_ELEMENT_NAME_CHECK", "1")
    gate = SafetyGate(None, mode="off", live=True)
    table = _table(*RISKY_NAMES, *PLAIN_NAMES)
    for n, name in enumerate(RISKY_NAMES, 1):
        v = gate.rule_check(parse_line(f"press #{n}", elements=table))
        assert v is not None and v.action == "confirm" and name[:40] in v.reason, name
        v = asyncio.run(gate.assess(parse_line(f"press #{n}", elements=table)))
        assert v.action == "confirm", name
    for n, name in enumerate(PLAIN_NAMES, len(RISKY_NAMES) + 1):
        assert gate.rule_check(parse_line(f"press #{n}", elements=table)) is None, name
        assert asyncio.run(gate.assess(parse_line(f"press #{n}", elements=table))).action == "allow", name
    # Em `rule_check` só `press #N`: focar ou digitar num campo não envia nada sozinho.
    assert gate.rule_check(parse_line("focus #1", elements=table)) is None
    assert gate.rule_check(parse_line('type #1 "oi"', elements=table)) is None


def test_ok_in_a_risky_dialog_asks_and_cancel_does_not(monkeypatch):
    from freefall.elements import parse_table

    monkeypatch.setenv("FREEFALL_ELEMENT_NAME_CHECK", "1")
    gate = SafetyGate(None, mode="off", live=True)
    els = [
        dict(n=1, role="button", title="OK", dialog="Excluir o arquivo? Não dá para desfazer.", x=1, y=1, w=9, h=9),
        dict(n=2, role="button", title="Cancel", dialog="Delete the file? This cannot be undone.", x=1, y=20, w=9, h=9),
    ]
    table = parse_table({"table": "t1", "frame_seq": 1, "frame": [100, 100], "elements": els})
    assert gate.rule_check(parse_line("press #1", elements=table)).action == "confirm"
    assert gate.rule_check(parse_line("press #2", elements=table)) is None


def test_name_check_is_off_by_default(monkeypatch):
    monkeypatch.delenv("FREEFALL_ELEMENT_NAME_CHECK", raising=False)
    gate = SafetyGate(None, mode="off", live=True)
    table = _table("Enviar", "Delete")
    assert gate.rule_check(parse_line("press #1", elements=table)) is None
    assert gate.rule_check(parse_line("press #2", elements=table)) is None


# --- De ponta a ponta: Brain + tabela do ajudante + executor ------------------


def test_brain_shows_the_table_and_runs_element_lines(fake, monkeypatch):
    from freefall.brain import Brain, BrainConfig
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider

    monkeypatch.delenv("FREEFALL_ELEMENT_NAME_CHECK", raising=False)
    f = fake()
    clock, ks, backend = SessionClock(), KillSwitch(), Backend()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", W, H, clock.now(), display=DISPLAY))
    provider = FakeProvider(script=['press #1\ntype #2 "Ana"\n', 'done "ok"\n'], chunk=5)
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks, live=True, elements=f.helper),
        gate=SafetyGate(decider, mode="off", live=True),
        clock=clock,
        killswitch=ks,
        elements=WinElementStore(f.helper, ring=ring),
        config=BrainConfig(max_turns=3, verify_done=False, dry_run=False),
        printer=lambda msg: None,
    )
    result = asyncio.run(brain.run("teste"))
    assert result.status == "done", result
    told = "\n".join(str(m.content) for m in provider.calls[0]["messages"])
    assert '#1 button "Salvar" @' in told and "press #N" in told  # a tabela e as instruções foram ao modelo
    acts = [(r["action"], r["n"]) for r in f.requests() if r["op"] == "act"]
    assert acts == [("press", 1), ("focus", 2)]
    assert [(e.kind, e.text) for e in backend.events] == [("unicode", "Ana")]
