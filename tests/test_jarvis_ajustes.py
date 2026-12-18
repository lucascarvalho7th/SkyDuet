"""Ajustes locais do Jarvis: palavra de ativação, encerrar/dormir, confirmação
por voz, limpeza de tarefas antigas e o reparo de `<invoke name="wait">`."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from freefall import cli
from freefall.commands import parse_all
from freefall.tasks import TaskStore


@pytest.fixture
def jarvis(monkeypatch):
    monkeypatch.setenv("FREEFALL_WAKE_WORD", "jarvis")
    monkeypatch.setitem(cli._WAKE, "armed_at", cli._ASLEEP)
    monkeypatch.setitem(cli._CONFIRM, "future", None)


@pytest.mark.parametrize(
    "text",
    ["para amanhã", "Para mim", "É para hoje", "Pare isso", "para", "tchau tchau", "Chega mais", "sai daí",
     "pode parar", "encerre o processo no sistema", "Jarvis, para amanhã", "Tudo para ontem"],
)
def test_fala_comum_nao_encerra(jarvis, text):
    assert not cli._is_stop_phrase(text)


@pytest.mark.parametrize(
    "text", ["Encerrar", "pode encerrar", "tchau Jarvis", "Javis encerrar agora", "Jarvis, desliga"]
)
def test_encerrar_ou_o_nome_com_tchau_encerra(jarvis, text):
    assert cli._is_stop_phrase(text)


@pytest.mark.parametrize(
    "text", ["para", "Jarvis, para", "cancela", "Jarvis, para o que está fazendo", "pode parar", "para tudo", "chega"]
)
def test_parar_interrompe_a_tarefa_sem_fechar_o_assistente(jarvis, text):
    assert cli._is_cancel_phrase(text) and not cli._is_stop_phrase(text)


@pytest.mark.parametrize("text", ["para amanhã", "É para hoje", "para o João ligar", "chega mais", "cancela a nota 15"])
def test_fala_comum_nao_interrompe(jarvis, text):
    assert not cli._is_cancel_phrase(text)


def test_nome_ja_retirado_do_pedido_conta_como_dito(jarvis):
    # _run_async tira o nome antes de conferir: "tchau Jarvis" chega como "tchau".
    assert cli._is_stop_phrase("tchau", named=True)
    assert not cli._is_stop_phrase("tchau", named=False)


def test_sem_palavra_de_ativacao_pode_parar_continua_encerrando(monkeypatch):
    monkeypatch.delenv("FREEFALL_WAKE_WORD", raising=False)
    assert cli._is_stop_phrase("encerrar") and cli._is_stop_phrase("tchau Freefall")
    assert not cli._is_stop_phrase("para amanhã")


def test_dormir_so_com_o_verbo(jarvis):
    assert cli._is_sleep_phrase("dormir") and cli._is_sleep_phrase("Jarvis, pode dormir")
    assert not cli._is_sleep_phrase("dorme bem")


def test_nome_tolera_erro_de_transcricao_mas_nao_outra_palavra(jarvis):
    assert cli._split_wake("Javis abre o bloco de notas.") == (True, "abre o bloco de notas.")
    assert cli._split_wake("Jarves, abre o Orca")[0]
    assert not cli._split_wake("Jardins abre")[0]
    assert not cli._split_wake("Davis ligou hoje")[0]


def test_comeca_dormindo_mesmo_logo_depois_do_boot(jarvis, monkeypatch):
    monkeypatch.setattr(time, "monotonic", lambda: 30.0)  # 30 s depois de ligar o computador
    assert not cli._wake_armed()
    assert cli._wake_gate("abre o bloco de notas") == 0
    cli._WAKE["armed_at"] = 20.0
    assert cli._wake_armed() and cli._wake_gate("abre o bloco de notas") == 1


def test_acordado_fala_comum_com_para_vai_ao_decisor_e_nao_encerra(jarvis):
    cli._WAKE["armed_at"] = time.monotonic()
    assert cli._wake_gate("para amanhã") == 1
    assert cli._wake_gate("encerrar") == 2
    assert cli._wake_gate("para") == 2  # parar a tarefa: vale direto


@pytest.mark.parametrize(
    "text,answer",
    [("confirma", True), ("sim, pode", True), ("Jarvis confirma", True), ("não", False), ("cancela", False),
     ("não confirma", False), ("para", False), ("abre o bloco de notas", None), ("sim sim sim sim sim", None)],
)
def test_resposta_de_confirmacao(jarvis, text, answer):
    assert cli._confirm_answer(text) is answer


def _confirm(say: str | None, monkeypatch) -> tuple[bool, list[str]]:
    monkeypatch.setattr(cli, "_beep", lambda *a, **k: None)
    monkeypatch.setenv("FREEFALL_VOICE_CONFIRM_S", "0.3")
    monkeypatch.setattr("freefall.safety.gate.describe_command", lambda cmd: cmd.raw)
    printed: list[str] = []

    async def go() -> bool:
        cmd, verdict = SimpleNamespace(raw="press alt+f4"), SimpleNamespace(reason="closes the window")
        task = asyncio.create_task(cli._voice_confirm(cmd, verdict, printed.append))
        await asyncio.sleep(0.05)
        if say is not None:
            # Dormindo e sem o nome: a resposta passa mesmo assim, direto (2).
            assert cli._wake_gate(say) == 2
            assert cli._voice_answer(say)
        return await task

    return asyncio.run(go()), printed


def test_confirma_por_voz(jarvis, monkeypatch):
    ok, printed = _confirm("confirma", monkeypatch)
    assert ok and "press alt+f4" in printed[0] and cli._CONFIRM["future"] is None


def test_cancela_por_voz(jarvis, monkeypatch):
    assert _confirm("cancela", monkeypatch)[0] is False


def test_sem_resposta_nao_confirma(jarvis, monkeypatch):
    assert _confirm(None, monkeypatch)[0] is False


def test_fala_sem_confirmacao_pendente_segue_para_a_tarefa(jarvis):
    assert not cli._voice_answer("confirma")
    assert cli._wake_gate("confirma") == 0  # dormindo, sem pergunta em aberto: ignorada


def test_tarefas_antigas_sao_fechadas():
    tasks = TaskStore()
    tasks.add("pedido antigo", activate=True)
    tasks.add("outro pedido antigo")
    assert cli._close_stale_tasks(tasks) == 2
    assert not tasks.list("queued") and tasks.active() is None
    new = tasks.add("pedido novo", activate=True)
    assert [t.id for t in tasks.list("active")] == [new.id]


def _raws(text: str) -> list[str]:
    return [p.raw for p in parse_all(text, width=1920, height=1229)]


def test_invoke_de_wait_com_argumento_solto_vira_o_comando():
    assert _raws('<invoke name="wait">\n</invoke>\n 1500') == ["wait 1500"]
    assert _raws('<invoke name="wait">\n<parameter name="ms">2000</parameter>\n</invoke>') == ["wait 2000"]


def test_invoke_seguido_do_comando_inteiro_nao_duplica():
    assert _raws('<invoke name="wait">\n</invoke>\n\nwait 1500') == ["wait 1500"]
    assert _raws('<invoke name="wait">\n</invoke>\n</function_calls>\n\npress win\nwait 1000') == [
        "press win",
        "wait 1000",
    ]


def test_invoke_de_verbo_que_age_na_tela_nunca_e_reconstruido():
    assert _raws('<invoke name="double">\n</invoke>\n24 650') == []
    assert _raws('<invoke name="click">\n</invoke>\n10 20') == []


# ---- microfone persistente e fila de pedidos (modo contínuo)


class _Brain:
    def __init__(self):
        self.said: list[str] = []
        self.stopped: list[str] = []
        self.killswitch = SimpleNamespace(trigger=self.stopped.append)
        self.task_from_partial = False

    def add_utterance(self, text: str) -> None:
        self.said.append(text)


@pytest.fixture
def mic(jarvis, monkeypatch):
    """Um microfone "já ligado": as falas entram pelos trampolins, como no pipeline."""
    monkeypatch.setattr(cli, "_QUEUE", [])
    monkeypatch.setattr(
        cli, "_VOICE", {"worker": None, "pipe": None, "first": None, "on_intent": None, "on_final": None,
                        "partial_pending": None, "collecting": False, "queued_end": None},
    )

    async def started(args, cfg, decider, brain, out, session=False):
        assert session
        cli._VOICE["worker"] = asyncio.create_task(asyncio.sleep(3600))

    monkeypatch.setattr(cli, "_voice_start", started)


async def _next(brain) -> asyncio.Task:
    task = asyncio.create_task(cli._voice_next(None, None, None, brain, lambda line: None))
    await asyncio.sleep(0)
    return task


def test_fala_durante_a_tarefa_entra_na_fila_e_roda_depois(mic):
    async def go():
        brain = _Brain()
        task = await _next(brain)
        cli._tramp_intent("Jarvis abre o bloco")  # prévia: a tarefa já começa
        assert await task == "Jarvis abre o bloco"
        cli._tramp_final("Jarvis, abre o bloco de notas.")  # a frase completa do mesmo pedido
        cli._tramp_intent("escreve bom dia")
        cli._tramp_final("escreve bom dia")  # falado com a tarefa rodando
        assert brain.said == ["Jarvis, abre o bloco de notas."] and cli._QUEUE == ["escreve bom dia"]
        cli._voice_unbind()  # a tarefa terminou
        cli._tramp_intent("minimiza tudo")
        cli._tramp_final("minimiza tudo")  # falado entre um pedido e outro
        assert cli._QUEUE == ["escreve bom dia", "minimiza tudo"]
        worker = cli._VOICE["worker"]
        second = _Brain()
        assert await (await _next(second)) == "escreve bom dia"  # sem esperar o microfone
        assert cli._VOICE["worker"] is worker  # o mesmo microfone, não um novo
        cli._tramp_intent("abre o Orca")
        cli._tramp_final("abre o Orca")  # o pedido da fila já veio completo: isto é outro pedido
        assert second.said == [] and cli._QUEUE == ["minimiza tudo", "abre o Orca"]
        worker.cancel()

    asyncio.run(go())


def test_encerrar_durante_a_tarefa_para_a_tarefa_e_vai_para_a_frente_da_fila(mic):
    async def go():
        brain = _Brain()
        task = await _next(brain)
        cli._tramp_intent("Jarvis, abre o Orca")
        cli._tramp_final("Jarvis, abre o Orca")
        await task
        cli._tramp_final("escreve bom dia")
        cli._tramp_final("Jarvis, para o que está fazendo")  # só a tarefa; não entra na fila
        assert brain.stopped == ["tarefa interrompida por voz"] and cli._QUEUE == ["escreve bom dia"]
        cli._tramp_final("Jarvis encerrar.")
        assert brain.stopped[-1] == "encerrado por voz"
        assert cli._QUEUE == ["Jarvis encerrar.", "escreve bom dia"]
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


def test_fim_da_frase_de_um_pedido_ja_terminado_nao_vira_pedido_novo(mic):
    async def go():
        task = await _next(_Brain())
        cli._tramp_intent("Jarvis pode dormir agora")  # prévia; o pedido termina antes do fim da frase
        await task
        cli._voice_unbind()
        cli._tramp_final("Jarvis, pode dormir agora.")
        assert cli._QUEUE == []
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


def test_frase_completa_que_chega_no_pedido_seguinte_nao_roda_duas_vezes(mic):
    async def go():
        task = await _next(_Brain())
        cli._tramp_intent("Abre o bloco de notas e")  # prévia; a tarefa termina antes do fim da frase
        await task
        cli._voice_unbind()
        brain = _Brain()
        task = await _next(brain)  # já ouvindo o próximo pedido
        cli._tramp_final("Abra o bloco de notas e escreva Bom dia.")  # fim da frase do pedido anterior
        assert not task.done() and brain.said == [] and cli._QUEUE == []
        cli._tramp_intent("Obrigado.")
        cli._tramp_final("Obrigado.")
        assert await task == "Obrigado." and cli._QUEUE == []
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


@pytest.mark.parametrize("codes,expected", [([11, 0, 1, 10], 0), ([1, 1, 1], 1), ([0, 2], 2)])
def test_laco_continuo_num_unico_loop(mic, monkeypatch, codes, expected):
    loops, left = set(), list(codes)

    async def one_request(args, cfg):
        loops.add(asyncio.get_running_loop())
        if cli._VOICE["worker"] is None:
            cli._VOICE["worker"] = asyncio.create_task(asyncio.sleep(3600))
        return left.pop(0)

    async def closed():
        return None

    monkeypatch.setattr(cli, "_run_async", one_request)
    monkeypatch.setattr("freefall.providers._http.aclose_all", closed)
    workers = []

    async def go():
        try:
            return await cli._continuous(None, None)
        finally:
            workers.append(cli._VOICE["worker"])

    assert asyncio.run(go()) == expected
    assert not left and len(loops) == 1 and workers == [None]  # microfone desligado no fim


class _Pipe:
    """O que o modo contínuo lê do pipeline de voz: falando agora? fim da última fala."""

    def __init__(self):
        self.speaking, self.utt_start, self.utt_end, self.decider = False, 0.0, 0.0, None


def test_frase_dita_com_pausas_vira_um_pedido_so(mic, monkeypatch):
    monkeypatch.setenv("FREEFALL_JOIN_PAUSE_S", "0.6")

    async def go():
        pipe = cli._VOICE["pipe"] = _Pipe()
        cli._VOICE["worker"] = asyncio.create_task(asyncio.sleep(3600))
        brain = _Brain()
        task = await _next(brain)
        pipe.utt_end = time.monotonic()
        cli._tramp_intent("Jarvis, abre o PowerShell que já")  # parou no meio da frase
        cli._tramp_final("Jarvis, abre o PowerShell que já")
        await asyncio.sleep(0.1)
        assert not task.done()  # sem ponto final: espera o dobro (1,2 s de silêncio)
        assert cli._wake_gate("está na barra de tarefas.") == 2  # o resto vale sem o nome, mesmo dormindo
        pipe.speaking = True
        await asyncio.sleep(0.5)
        assert not task.done()  # falando: não começa
        pipe.speaking, pipe.utt_end = False, time.monotonic()
        cli._tramp_intent("está na barra de tarefas.")
        cli._tramp_final("está na barra de tarefas.")
        assert await task == "Jarvis, abre o PowerShell que já está na barra de tarefas."
        assert cli._QUEUE == [] and not cli._VOICE["collecting"]
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


def test_comando_escrito_entre_tags_na_mesma_linha_vale():
    assert _raws("Vou confirmar.\n\n<invoke>click 108 1168</invoke>") == ["click 108 1168"]
    assert _raws("<invoke>\nclick 400 700\n</invoke>\n\npress win+down") == ["click 400 700", "press win+down"]
    assert _raws('<invoke name="click" />\nclick 668 696') == ["click 668 696"]


# ---- voz de resposta


class _FakeVoice:
    """No lugar do PowerShell da voz: guarda o que mandaram falar."""

    def __init__(self):
        import base64

        self.lines: list[str] = []
        self.stdin = SimpleNamespace(
            write=lambda line: self.lines.append(base64.b64decode(line).decode("utf-8")), flush=lambda: None
        )

    def poll(self):
        return None


@pytest.fixture
def voice(mic, monkeypatch):
    fake = _FakeVoice()
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setenv("FREEFALL_SPEAK", "ask")
    monkeypatch.setattr(cli, "_TTS", {"proc": fake, "start": 0.0, "end": 0.0, "pending": 0})
    monkeypatch.setattr(cli, "_tts_proc", lambda: fake)
    monkeypatch.setattr(cli, "_beep", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_RECENT", [])
    return fake


def test_pergunta_do_assistente_e_falada_e_fica_de_contexto(voice):
    cli._RECENT.append((time.monotonic(), "Abrir ele na minha conta."))
    cli._announce(SimpleNamespace(status="asked", summary="Qual perfil devo usar?"), "Abrir ele na minha conta.")
    assert voice.lines == ["Qual perfil devo usar?"]
    assert cli._RECENT[-1][1] == 'Abrir ele na minha conta. (you asked the user: "Qual perfil devo usar?")'


def test_tarefa_concluida_so_apita_e_falha_avisa(voice):
    cli._announce(SimpleNamespace(status="done", summary="O Bloco de Notas está aberto."), "abre o bloco")
    assert voice.lines == []
    cli._announce(SimpleNamespace(status="timeout", summary=""), "abre o bloco")
    assert voice.lines == ["Não consegui concluir o pedido."]


def test_modo_all_fala_o_resumo(voice, monkeypatch):
    monkeypatch.setenv("FREEFALL_SPEAK", "all")
    cli._announce(SimpleNamespace(status="done", summary="O Bloco de Notas está aberto."), "abre o bloco")
    cli._announce(SimpleNamespace(status="done", summary="verified complete by step_done (p=0.85)"), "abre")
    assert voice.lines == ["O Bloco de Notas está aberto.", "Pronto."]


def test_sem_freefall_speak_fica_calado(voice, monkeypatch):
    monkeypatch.delenv("FREEFALL_SPEAK")
    cli._announce(SimpleNamespace(status="asked", summary="Qual perfil?"), "abre")
    cli._speak("oi")
    assert voice.lines == []


def test_o_que_o_microfone_capta_enquanto_ele_fala_e_ignorado(voice):
    pipe = cli._VOICE["pipe"] = _Pipe()
    cli._WAKE["armed_at"] = time.monotonic()
    pipe.utt_start = time.monotonic() - 5
    assert cli._wake_gate("Jarvis, abre o bloco de notas") == 2  # nada foi falado ainda
    cli._speak("Qual perfil devo usar?")
    assert cli._wake_gate("Jarvis, abre o bloco de notas") == 2  # a pessoa começou antes de ele falar
    pipe.utt_start = time.monotonic()
    assert cli._wake_gate("Qual perfil devo usar") == 0  # começou durante a fala dele: é o alto-falante
    cli._TTS["pending"], cli._TTS["end"] = 0, time.monotonic()  # terminou de falar
    pipe.utt_start = time.monotonic() + 1.0
    assert cli._wake_gate("o perfil da empresa") == 1  # a resposta da pessoa, depois: vale


# ---- ajustes depois do teste das 14:56-15:08


def test_chamada_com_parametros_vira_o_comando():
    call = '<invoke name="click">\n<parameter name="x">339</parameter>\n<parameter name="y">13</parameter>\n</invoke>'
    assert _raws("Vou abrir uma nova aba.\n\n" + call) == ["click 339 13"]
    assert _raws(call + '\n\n<invoke name="wait">\n<parameter name="ms">2000</parameter>\n</invoke>') == [
        "click 339 13",
        "wait 2000",
    ]
    assert _raws('<invoke name="type">\n<parameter name="text">bom dia</parameter>\n</invoke>') == ['type "bom dia"']
    assert _raws('<invoke name="press">\n<parameter name="keys">ctrl+t</parameter>\n</invoke>') == ["press ctrl+t"]


def test_chamada_com_parametros_repetida_em_linha_simples_roda_uma_vez():
    call = '<invoke name="click">\n<parameter name="x">5</parameter>\n<parameter name="y">7</parameter>\n</invoke>'
    assert _raws(call + "\nclick 5 7\nclick 9 9") == ["click 5 7", "click 9 9"]


def test_chamada_cortada_no_meio_nao_roda():
    assert _raws('<invoke name="click">\n<parameter name="x">567</parameter>') == []


def test_ja_no_lugar_do_nome_ainda_encerra_e_para(jarvis):
    assert cli._is_stop_phrase("Já encerrar.")
    assert cli._is_cancel_phrase("Já para o que está fazendo")


@pytest.mark.parametrize("text,frag", [("Coloca", True), ("que já", True), ("Salva.", False), ("Jarvis", False),
                                        ("encerrar", False), ("abre o bloco", False), ("para", False)])
def test_pedaco_solto_de_frase(jarvis, text, frag):
    assert cli._is_fragment(text) is frag


def test_texto_de_varias_linhas_pergunta_uma_vez_por_tarefa(voice, monkeypatch):
    monkeypatch.setenv("FREEFALL_VOICE_CONFIRM_S", "0.5")
    monkeypatch.setattr("freefall.safety.gate.describe_command", lambda cmd: cmd.raw)
    monkeypatch.setitem(cli._CONFIRM, "multiline_ok", False)
    cmd = SimpleNamespace(raw='type "a\\nb"')
    multi, close = SimpleNamespace(reason="multiline text presses Return"), SimpleNamespace(reason="quits or closes: alt+f4")

    async def ask(verdict, say):
        task = asyncio.create_task(cli._voice_confirm(cmd, verdict, lambda line: None))
        await asyncio.sleep(0.05)
        if say and not task.done():
            cli._voice_answer(say)
        return await task

    async def go():
        assert await ask(multi, "confirma") is True
        assert await ask(multi, None) is True  # o resto do texto: sem perguntar de novo
        assert await ask(close, None) is False  # fechar janela pergunta sempre; sem resposta, não fecha

    asyncio.run(go())
    assert voice.lines == ["Vou digitar um texto com várias linhas. Confirma?", "Vou fechar a janela. Confirma?"]


# ---- voz neural (edge-tts)


def test_frases_sao_pedidas_juntas_e_tocadas_em_ordem(voice, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    played: list[bytes] = []
    monkeypatch.setattr(cli, "_edge_synth", lambda text, v: f"{v}|{text}".encode())
    monkeypatch.setattr(cli, "_play_pcm", played.append)
    monkeypatch.setitem(cli._EDGE, "stop", False)
    with ThreadPoolExecutor(max_workers=3) as pool:
        cli._edge_say("Abri a página de cadastro do Google. Ela não ficou visível. Confira o Chrome.", "antonio", pool)
    assert played == [
        b"antonio|Abri a p\xc3\xa1gina de cadastro do Google.",
        b"antonio|Ela n\xc3\xa3o ficou vis\xc3\xadvel. Confira o Chrome.",  # pedaço curto junta com o seguinte
    ]


def test_sem_internet_a_voz_do_windows_fala_a_frase(voice, monkeypatch):
    import queue

    def offline(text, v):
        raise OSError("sem rede")

    monkeypatch.setenv("FREEFALL_VOICE", "edge:pt-BR-AntonioNeural")
    monkeypatch.setattr(cli, "_edge_synth", offline)
    monkeypatch.setattr(cli, "_edge_start", lambda: None)
    q = queue.Queue()
    monkeypatch.setattr(cli, "_EDGE", {"queue": q, "thread": None, "stop": False})
    cli._speak("Qual perfil devo usar?")
    q.put(None)
    cli._edge_worker()
    assert voice.lines == ["Qual perfil devo usar?"]  # caiu na voz do Windows, uma vez só
    assert cli._TTS["pending"] == 1  # quem zera é o "ok" da voz do Windows


def test_voz_do_windows_quando_nao_ha_voz_neural_configurada(voice, monkeypatch):
    monkeypatch.delenv("FREEFALL_VOICE", raising=False)
    cli._speak("Parei.")
    assert voice.lines == ["Parei."] and cli._edge_voice() == ""


# ---- correções da revisão adversária


def _call(verb: str, **params) -> str:
    body = "\n".join(f'<parameter name="{k}">{v}</parameter>' for k, v in params.items())
    return f'<invoke name="{verb}">\n{body}\n</invoke>'


def test_parametros_valem_pelo_nome_nao_pela_ordem_escrita():
    assert _raws(_call("click", y=13, x=339)) == ["click 339 13"]
    assert _raws(_call("drag", x2=30, y2=40, x1=10, y1=20)) == ["drag 10 20 30 40"]
    assert _raws(_call("scroll", x=10, y=20, dx=0, dy=-3)) == ["scroll 10 20 0 -3"]


@pytest.mark.parametrize("call", [_call("click", x=5), _call("click", coordinate=5, y=7), _call("click", x=5, y="aqui")])
def test_coordenada_incompleta_ou_com_nome_estranho_nao_vira_clique(call):
    assert _raws(call) == []


@pytest.mark.parametrize(
    "line",
    ["<thinking>click 5 5</thinking>", "<p>press enter</p>", '<invoke>type "<b>x</b>"</invoke>',
     '<invoke name="say"><parameter name="text">press enter para confirmar</parameter></invoke>',
     '<invoke name="type"><parameter name="text">click 5 5</parameter></invoke>'],
)
def test_texto_entre_tags_nao_e_executado_como_comando(line):
    assert _raws(line) == []


def test_duas_chamadas_iguais_sao_duas_acoes():
    tab = _call("press", keys="tab")
    assert _raws(f"{tab}\n{tab}\n{tab}") == ["press tab"] * 3
    click = _call("click", x=9, y=9)
    assert _raws(f"{click}\nclick 9 9") == ["click 9 9"]  # a mesma ação repetida em linha simples: uma vez
    assert _raws(f"{click}\nAgora de novo.\nclick 9 9") == ["click 9 9", "click 9 9"]


def test_texto_com_mais_de_um_parametro_nao_e_digitado():
    assert _raws(_call("type", text="ola", enter="true")) == []
    assert _raws('<invoke name="type">\n<parameter name="text">  a  </parameter>\n</invoke>') == ['type "  a  "']


@pytest.mark.parametrize(
    "text,answer",
    [("pode abrir o excel", None), ("pode mandar o boleto", None), ("acho que sim", None),
     ("Isso apaga. Confirma?", None), ("Isso envia. Confirma?", None), ("Confirma essa ação?", None),
     ("sim, pode confirmar", True), ("confirma por favor", True), ("pode ser", True), ("não pode", False)],
)
def test_confirmar_exige_a_frase_inteira_ser_um_sim(jarvis, text, answer):
    assert cli._confirm_answer(text) is answer


def _open_question(monkeypatch):
    monkeypatch.setattr(cli, "_beep", lambda *a, **k: None)
    monkeypatch.setattr("freefall.safety.gate.describe_command", lambda cmd: cmd.raw)
    monkeypatch.setenv("FREEFALL_VOICE_CONFIRM_S", "0.4")
    cmd, verdict = SimpleNamespace(raw="press shift+delete"), SimpleNamespace(reason="deletes: shift+delete")
    return asyncio.create_task(cli._voice_confirm(cmd, verdict, lambda line: None))


def test_a_pergunta_falada_por_ele_nao_confirma_a_si_mesma(voice, monkeypatch):
    async def go():
        pipe = cli._VOICE["pipe"] = _Pipe()
        task = _open_question(monkeypatch)
        await asyncio.sleep(0.05)
        assert cli._TTS["end"] == float("inf") and voice.lines == ["Isso apaga. Confirma?"]
        pipe.utt_start = time.monotonic()  # o microfone capta a pergunta saindo da caixa de som
        assert cli._wake_gate("Confirma?") == 0
        assert not cli._voice_answer("Confirma?")
        return await task

    assert asyncio.run(go()) is False  # ninguém respondeu: não apaga


def test_fala_que_comecou_antes_da_pergunta_nao_e_resposta(jarvis, monkeypatch):
    async def go():
        pipe = cli._VOICE["pipe"] = _Pipe()
        pipe.utt_start = time.monotonic()  # a pessoa já estava falando
        await asyncio.sleep(0.02)
        task = _open_question(monkeypatch)
        await asyncio.sleep(0.05)
        assert not cli._voice_answer("sim, pode")  # começou antes da pergunta
        pipe.utt_start = time.monotonic()
        assert cli._voice_answer("confirma")  # dita depois: vale
        return await task

    monkeypatch.setattr(cli, "_VOICE", {**cli._VOICE, "pipe": None})
    monkeypatch.setattr(cli, "_TTS", {"proc": None, "start": 0.0, "end": 0.0, "pending": 0})
    assert asyncio.run(go()) is True


def test_varias_linhas_confirmadas_valem_so_na_mesma_janela(jarvis, monkeypatch):
    front = {"app": "notepad.exe"}
    monkeypatch.setattr("freefall.instant_pt.foreground_window", lambda: (front["app"], False))
    monkeypatch.setattr(cli, "_beep", lambda *a, **k: None)
    monkeypatch.setattr("freefall.safety.gate.describe_command", lambda cmd: cmd.raw)
    monkeypatch.setenv("FREEFALL_VOICE_CONFIRM_S", "0.3")
    monkeypatch.setitem(cli._CONFIRM, "multiline_ok", False)
    cmd, multi = SimpleNamespace(raw='type "a\\nb"'), SimpleNamespace(reason="multiline text presses Return")
    said: list[str] = []

    async def ask(answer):
        task = asyncio.create_task(cli._voice_confirm(cmd, multi, said.append))
        await asyncio.sleep(0.05)
        if answer and not task.done():
            cli._voice_answer(answer)
        return await task

    async def go():
        assert await ask("confirma") is True
        assert await ask(None) is True  # mesma janela: não pergunta de novo, mas avisa no terminal
        front["app"] = "whatsapp.exe"
        assert await ask(None) is False  # outra janela (cada linha seria uma mensagem enviada): pergunta

    asyncio.run(go())
    assert any("já confirmado nesta janela" in line for line in said)


def test_fala_que_atravessa_o_fim_da_tarefa_abre_o_proximo_pedido(mic):
    async def go():
        task = await _next(_Brain())  # ouvindo, fila vazia; a prévia desta fala foi para a tarefa anterior
        cli._tramp_final("Jarvis, abre o Chrome por favor.")
        assert await asyncio.wait_for(task, 1) == "Jarvis, abre o Chrome por favor."
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


def test_pedido_da_fila_espera_o_resto_da_frase(mic, monkeypatch):
    monkeypatch.setenv("FREEFALL_JOIN_PAUSE_S", "0.3")

    async def go():
        pipe = cli._VOICE["pipe"] = _Pipe()
        cli._VOICE["worker"] = asyncio.create_task(asyncio.sleep(3600))
        cli._QUEUE.append("abre a planilha de")
        pipe.speaking = True  # a pessoa ainda está no meio da frase
        task = await _next(_Brain())
        await asyncio.sleep(0.2)
        assert not task.done()
        pipe.speaking, pipe.utt_end = False, time.monotonic()
        cli._tramp_final("clientes do mês passado.")
        assert await task == "abre a planilha de clientes do mês passado." and cli._QUEUE == []
        cli._VOICE["worker"].cancel()

    asyncio.run(go())


def test_helper_da_voz_que_morre_nao_cala_o_microfone_para_sempre(voice):
    cli._tts_begin()
    cli._tts_begin()
    assert cli._TTS["end"] == float("inf")
    cli._tts_done(2)  # o processo morreu devendo duas frases
    assert cli._TTS["pending"] == 0 and cli._TTS["end"] != float("inf")
    cli._tts_begin()
    cli._TTS["busy_since"] = time.monotonic() - 60  # um "terminei" que nunca chegou
    cli._VOICE["pipe"] = _Pipe()
    cli._heard_own_voice()
    assert cli._TTS["end"] != float("inf")
