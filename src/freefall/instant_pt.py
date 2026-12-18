"""Ajuste local (Jarvis): comandos instantâneos em português do Brasil.

Frases curtas e inequívocas ("abre a calculadora", "rola para baixo", "nova
aba", "escreve bom dia", "aperta enter") viram linhas de comando comuns do
Freefall SEM chamar o modelo. O arquivo tem três partes:

1. a gramática, feita de funções puras (`match_pt`, `plan_pt`): texto falado
   -> `Intent` -> linhas para o Windows. Só casa a frase INTEIRA (fullmatch);
   qualquer coisa com outra oração ("abre o excel e soma a coluna") devolve
   None e segue para o modelo, como antes;
2. `foreground_window`: leitura (somente leitura, via ctypes) de qual programa
   está na frente, para os atalhos que só valem no navegador e para o
   "minimiza" de uma janela maximizada;
3. `run_instant` / `try_instant`: executam as linhas pelo MESMO caminho do
   modelo (`brain.acting()` + `brain._dispatch`: botão de parada, portão de
   segurança com confirmação por voz, simulação, executor) e soltam o que
   ficou pressionado. Depois que uma linha foi enviada nunca se volta ao modelo.

Ligado por FREEFALL_INSTANT_PT=1 (veja `enabled`). O módulo `instant.py`, que
é o original em inglês/espanhol usado pelo aplicativo, não foi alterado.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, replace

from . import instant
from .act.keys import MODIFIERS, parse_combo
from .commands import Command, parse_line, quote
from .instant import NOTCH_PX, REPEAT_WINDOW_S, InstantError, Intent, is_browser

# Espera depois de abrir o Iniciar e depois de digitar o nome (ms). O Iniciar do
# Windows 11 demora um pouco para aceitar texto e para mostrar o resultado.
OPEN_WAIT_START_MS = 500
OPEN_WAIT_SEARCH_MS = 800
MINIMIZE_WAIT_MS = 250
# Programas que ficam na frente quando o Iniciar / a Pesquisa do Windows está
# aberto (Windows 11 e 10). O nome do aplicativo só é digitado com um deles na frente.
START_HOSTS = frozenset({"searchhost.exe", "startmenuexperiencehost.exe", "searchapp.exe", "searchui.exe"})
START_POLL_S = 0.1  # intervalo entre as leituras da janela da frente
START_TIMEOUT_S = 1.5  # quanto esperar o Iniciar aparecer, além de OPEN_WAIT_START_MS
VOLUME_STEPS = 5  # cada toque na tecla de volume vale 2 pontos
MAX_TYPE_WORDS = 4  # ditado instantâneo é só uma frase literal curta; o resto vai para o modelo
MAX_TYPE_CHARS_PT = 300
MAX_SCROLL_NOTCHES = 30
MAX_SCROLL_PAGES = 10

_QUOTES = "\"'“”‘’«»`´"


def fold(text: str) -> str:
    """Minúsculas e sem acentos: "Próxima Aba" -> "proxima aba"."""
    s = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


_FILLER_LEAD = (
    r"por favor|por gentileza|agora|entao|ai|e|ok|okay|bom|pode|voce pode|da pra|da para|consegue|jarvis"
)
_FILLER_TAIL = r"por favor|por gentileza|agora|ai|pra mim|para mim|rapidinho|ja|obrigado|obrigada|valeu|jarvis"
_LEAD = re.compile(rf"^(?:(?:{_FILLER_LEAD})[\s,]+)+")
_TAIL = re.compile(rf"(?:[\s,]+(?:{_FILLER_TAIL}))+$")


def clean(text: str) -> str | None:
    """A frase dobrada (`fold`), sem pontuação nas pontas e sem enchimento
    ("por favor", "agora", "aí", "pra mim"). None quando sobra pontuação de
    frase no meio (mais de uma oração) ou quando há aspas."""
    if any(c in text for c in _QUOTES):
        return None
    s = re.sub(r"\s+", " ", fold(text)).strip(" .!…")
    prev = None
    while prev != s:
        prev = s
        s = _LEAD.sub("", s.lstrip(" ,"))
        s = _TAIL.sub("", s).rstrip(" ,.!…")
    return None if re.search(r"[,;:?!]", s) else s


# ------------------------------------------------------------------ atalhos
_P = "(?:para|pra|pro)"
_PG = r"(?:\s+(?:a|na|da|essa|esta)\s+(?:pagina|tela))?"
_WIN_OBJ = r"(?:\s+(?:isso|(?:a|essa|esta)\s+(?:janela|tela)))?"

# nome: (expressão sobre a frase limpa, teclas, só no navegador)
SHORTCUTS: dict[str, tuple[str, tuple[str, ...], bool]] = {
    "undo": (r"desfa(?:z|ca|zer)(?:\s+(?:isso|(?:essa|a ultima)\s+acao))?|control\s+z", ("control", "z"), False),
    "redo": (r"refa(?:z|ca|zer)(?:\s+isso)?|control\s+y", ("control", "y"), False),
    "copy": (r"copi(?:a|e|ar)(?:\s+isso)?|control\s+c", ("control", "c"), False),
    "paste": (r"col(?:a|e|ar)(?:\s+(?:isso|aqui))?|control\s+v", ("control", "v"), False),
    "cut": (r"recort(?:a|e|ar)(?:\s+isso)?|control\s+x", ("control", "x"), False),
    "select_all": (r"selecion(?:a|e|ar)\s+tudo", ("control", "a"), False),
    "save": (r"salv(?:a|e|ar)(?:\s+(?:isso|o\s+arquivo|o\s+documento))?", ("control", "s"), False),
    "next_tab": (
        rf"(?:(?:vai|va|ir|muda|mude|mudar|troca|troque|trocar)\s+{_P}\s+(?:a\s+)?)?"
        r"(?:proxima\s+aba|aba\s+seguinte|aba\s+da\s+direita)",
        ("control", "tab"),
        False,
    ),
    "prev_tab": (
        rf"(?:(?:vai|va|ir|volta|volte|voltar|muda|mude|mudar)\s+{_P}\s+(?:a\s+)?)?"
        r"(?:aba\s+anterior|aba\s+da\s+esquerda)|volt(?:a|e|ar)\s+uma\s+aba",
        ("control", "shift", "tab"),
        False,
    ),
    "new_tab": (r"(?:abr(?:e|a|ir)\s+)?(?:uma\s+)?nova\s+aba", ("control", "t"), True),
    "reopen_tab": (r"reabr(?:e|a|ir)\s+a\s+(?:ultima\s+)?aba(?:\s+fechada)?", ("control", "shift", "t"), True),
    "close_tab": (r"fech(?:a|e|ar)\s+(?:a|essa|esta)\s+aba", ("control", "w"), True),
    # "próxima página" / "página anterior" ficaram de fora de propósito: num sistema
    # web com lista paginada (ou num PDF) a pessoa quer o controle da página, não o
    # histórico do navegador. "atualiza" sozinho também: pode ser o botão "Atualizar"
    # do sistema, e Ctrl+R descarta o que foi digitado. Esses pedidos vão para o modelo.
    "back": (r"volt(?:a|e|ar)(?:\s+(?:a|uma)\s+pagina)?", ("alt", "left"), True),
    "forward": (r"avanc(?:a|e|ar)(?:\s+(?:a|uma)\s+pagina)?", ("alt", "right"), True),
    "reload": (
        r"recarreg(?:a|ue|ar)(?:\s+(?:a|essa|esta)\s+pagina)?|atualiz(?:a|e|ar)\s+(?:a|essa|esta)\s+pagina"
        r"|(?:da|de)\s+(?:um\s+)?f5",
        ("control", "r"),
        True,
    ),
    "find": (r"(?:busc|procur|localiz)(?:a|e|ue|ar)\s+n(?:a|essa|esta)\s+pagina", ("control", "f"), True),
    # Só no navegador: no Excel F11 cria uma planilha de gráfico e Ctrl+- exclui
    # células; no Word Ctrl+= liga o subscrito.
    "fullscreen": (r"(?:(?:coloca|coloque|poe|bota)\s+em\s+)?tela\s+cheia", ("f11",), True),
    "zoom_in": (r"(?:aument(?:a|e|ar)|mais)\s+(?:o\s+)?zoom", ("control", "="), True),
    "zoom_out": (r"(?:diminu(?:i|a|ir)|menos)\s+(?:o\s+)?zoom", ("control", "-"), True),
    "maximize": (rf"maximiz(?:a|e|ar){_WIN_OBJ}", ("win", "up"), False),
    # plan_pt repete a tecla quando a janela está maximizada (o 1º toque só a restaura)
    "minimize": (rf"minimiz(?:a|e|ar){_WIN_OBJ}", ("win", "down"), False),
    "restore": (rf"restaur(?:a|e|ar){_WIN_OBJ}", ("win", "down"), False),
    "show_desktop": (
        r"minimiz(?:a|e|ar)\s+tud[oa]|(?:mostr(?:a|e|ar)|vai\s+pra|vai\s+para)\s+a\s+area\s+de\s+trabalho",
        ("win", "d"),
        False,
    ),
    "switch_window": (r"(?:troc(?:a|ar)|troque|altern(?:a|e|ar))\s+(?:de\s+|a\s+)?janela", ("alt", "tab"), False),
    "close_window": (
        r"fech(?:a|e|ar)\s+(?:(?:a|essa|esta)\s+janela|isso|o\s+programa|o\s+aplicativo)",
        ("alt", "f4"),
        False,
    ),
    "top": (
        rf"(?:(?:vai|va|sobe|suba|rola|role)\s+)?(?:(?:para|pra|ate)\s+o|pro|ao)\s+(?:topo|comeco|inicio){_PG}",
        ("control", "home"),
        False,
    ),
    "bottom": (
        rf"(?:(?:vai|va|desce|desca|rola|role)\s+)?(?:(?:para|pra|ate)\s+o|pro|ao)\s+(?:fim|final|rodape){_PG}",
        ("control", "end"),
        False,
    ),
    "enter": (r"(?:da|de)\s+(?:um\s+)?enter|enter", ("return",), False),
    "volume_up": (r"(?:aument(?:a|e|ar)|sobe|suba|subir)\s+o\s+(?:volume|som)", ("volumeup",), False),
    "volume_down": (
        r"(?:diminu(?:i|a|ir)|abaix(?:a|e|ar)|baix(?:a|e|ar))\s+o\s+(?:volume|som)",
        ("volumedown",),
        False,
    ),
    # Sem "mudo" / "sem som" / "tira o som" / "muta": a tecla de mudo do Windows
    # ALTERNA, e este módulo não lê se o som já está desligado; com o som já mudo o
    # pedido o religaria. Esses pedidos vão para o modelo.
}
_SHORTCUTS = [(name, re.compile(rx), keys, browser) for name, (rx, keys, browser) in SHORTCUTS.items()]
REPEATED = {"volume_up": VOLUME_STEPS, "volume_down": VOLUME_STEPS}
BROWSER_ONLY_PT = frozenset(name for name, (_, _, browser) in SHORTCUTS.items() if browser)

# ------------------------------------------------------------------- rolagem
_NUM = {
    "uma": 1,
    "duas": 2,
    "tres": 3,
    "quatro": 4,
    "cinco": 5,
    "seis": 6,
    "sete": 7,
    "oito": 8,
    "nove": 9,
    "dez": 10,
}
_N = r"\d{1,2}|" + "|".join(_NUM)
_AMOUNT = (
    r"(?:\s+(?P<word>um\s+pouco|um\s+pouquinho|pouco|bastante|muito)"
    rf"|\s+(?P<times>{_N})\s+vez(?:es)?"
    rf"|\s+(?P<pages>meia|{_N})\s+(?:pagina|tela)s?)?"
)
_SCROLL_DOWN = re.compile(
    rf"(?:(?:rol(?:a|e|ar)|desc(?:e|a|er)){_PG}\s+{_P}\s+baixo|desc(?:e|a|er){_PG}){_AMOUNT}"
)
_SCROLL_UP = re.compile(
    rf"(?:(?:rol(?:a|e|ar)|sob(?:e|a)|subir){_PG}\s+{_P}\s+cima|(?:sob(?:e|a)|subir){_PG}){_AMOUNT}"
)
_PAGE = re.compile(
    rf"(?P<down>pagina\s+(?:abaixo|{_P}\s+baixo)|page\s+down)"
    rf"|(?P<up>pagina\s+(?:acima|{_P}\s+cima)|page\s+up)"
)
_REPEAT = re.compile(
    r"(?P<again>de\s+novo|mais|mais\s+uma\s+vez|continua|continue|outra\s+vez)"
    r"|(?P<little>(?:so\s+)?mais\s+um\s+pou(?:co|quinho))"
)

# -------------------------------------------------------------------- teclas
# Nome falado (dobrado) -> nome que `parse_combo` aceita. "backspace" e
# "forwarddelete" de propósito: no Windows `press delete` é a tecla Delete, mas
# o nome interno "delete" é o Backspace (act/keys.py normalize_key).
KEY_WORDS: dict[str, str] = {
    "enter": "return",
    "return": "return",
    "espaco": "space",
    "barra de espaco": "space",
    "esc": "escape",
    "escape": "escape",
    "tab": "tab",
    "backspace": "backspace",
    "apagar": "backspace",
    "delete": "forwarddelete",
    "del": "forwarddelete",
    "seta para baixo": "down",
    "seta pra baixo": "down",
    "seta para cima": "up",
    "seta pra cima": "up",
    "seta para a esquerda": "left",
    "seta para esquerda": "left",
    "seta pra esquerda": "left",
    "seta para a direita": "right",
    "seta para direita": "right",
    "seta pra direita": "right",
    "control": "control",
    "ctrl": "control",
    "controle": "control",
    "alt": "alt",
    "shift": "shift",
    "windows": "win",
    "win": "win",
    "page down": "pagedown",
    "page up": "pageup",
    "home": "home",
    "end": "end",
}
_KEY_PHRASES = sorted((k for k in KEY_WORDS if " " in k), key=len, reverse=True)
_PLAIN_KEY = re.compile(r"[a-z0-9]|f(?:[1-9]|1[0-2])")
_PRESS = re.compile(
    r"(?:apert(?:a|e|ar)|pression(?:a|e|ar)|tecl(?:a|e|ar))\s+(?:(?:a|o)\s+)?(?:tecla\s+|teclas\s+)?(?P<keys>.+)"
)


def _chord(spoken: str) -> tuple[str, ...] | None:
    """ "control mais shift t" -> ("control", "shift", "t"); None se algum
    pedaço não for uma tecla conhecida (o "botão azul" vai para o modelo)."""
    s = f" {spoken.strip()} "
    for phrase in _KEY_PHRASES:  # nomes com mais de uma palavra primeiro
        s = s.replace(f" {phrase} ", f" {KEY_WORDS[phrase]} ")
    parts = [p for p in re.split(r"\s*\+\s*|\s+mais\s+|\s+e\s+|\s+", s.strip()) if p]
    keys: list[str] = []
    for part in parts:
        key = KEY_WORDS.get(part) or (part if _PLAIN_KEY.fullmatch(part) or part in KEY_WORDS.values() else None)
        if key is None:
            return None
        keys.append(key)
    if not 0 < len(keys) <= 4 or len(set(keys)) != len(keys):
        return None
    parsed = parse_combo("+".join(keys))
    if parsed is None:
        return None
    # só a última pode ser uma tecla comum: "control s" sim, "s t" não
    if any(k not in MODIFIERS for k in parsed[:-1]):
        return None
    return tuple(keys)


# ---------------------------------------------------------------- aplicativos
# Nome falado (dobrado) -> o que é digitado no Iniciar. São os nomes do menu
# Iniciar deste Windows em português; para acrescentar outros sem mexer aqui:
#   FREEFALL_INSTANT_PT_APPS="spotify=Spotify;vs code=Visual Studio Code"
APPS: dict[str, str] = {
    "bloco de notas": "Bloco de notas",
    "notepad": "Bloco de notas",
    "calculadora": "Calculadora",
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "navegador": "Google Chrome",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "explorador de arquivos": "Explorador de Arquivos",
    "explorador": "Explorador de Arquivos",
    "explorer": "Explorador de Arquivos",
    "gerenciador de arquivos": "Explorador de Arquivos",
    "meus arquivos": "Explorador de Arquivos",
    "word": "Word",
    "excel": "Excel",
    "outlook": "Outlook",
    "powershell": "Windows PowerShell",
    "terminal": "Terminal",
    "paint": "Paint",
    "configuracoes": "Configurações",
    "configuracoes do windows": "Configurações",
    "orca": "Orca",
}
_OPEN = re.compile(
    r"(?:abr(?:e|a|ir)|inici(?:a|e|ar)|execut(?:a|e|ar))\s+(?:(?:o|a|os|as|meu|minha)\s+)?"
    r"(?:(?:programa|aplicativo|app)\s+)?(?P<name>.+)"
)


def known_apps(extra: str | None = None) -> dict[str, str]:
    """A tabela de aplicativos mais os de FREEFALL_INSTANT_PT_APPS
    ("nome falado=Nome no Iniciar", separados por ponto e vírgula)."""
    apps = dict(APPS)
    spec = os.environ.get("FREEFALL_INSTANT_PT_APPS", "") if extra is None else extra
    for pair in spec.split(";"):
        spoken, sep, typed = pair.partition("=")
        spoken, typed = re.sub(r"\s+", " ", fold(spoken)).strip(), typed.strip()
        ok = sep and spoken and typed and len(typed) <= 60 and typed.isprintable()
        if ok and not any(c in typed for c in _QUOTES + "\\"):
            apps[spoken] = typed
    return apps


# ------------------------------------------------------------------ digitação
_TYPE = re.compile(
    r"^\W*(?:(?:por\s+favor|agora|jarvis),?\s+)*(?:escrev(?:e|a|er)|digit(?:a|e|ar))(?:[\s:]+|$)(?P<body>.*)$",
    re.I | re.S,
)
# Corpo que parece um pedido, não um ditado: vai para o modelo.
_TASKY = re.compile(
    r"^(?:um|uma|uns|umas|o|a|os|as|meu|minha|seu|sua|esse|essa|isso|aquele|aquela|no|na|que|sobre|como"
    r"|ai|aqui|la|algo|alguma|qualquer|em|ele|ela)\b"
    r"|\b(?:para|pra|pro)\b"
    r"|\be\s+(?:depois|entao|envia|envie|manda|mande|aperta|aperte|clica|clique|salva|salve|fecha|feche|abre|abra)\b"
    r"|\b(?:depois|em\s+seguida|respondendo|dizendo\s+que|falando\s+que)\b"
    r"|\bn(?:o|a|os|as|esse|essa|este|esta)\s+(?:campo|caixa|barra|chat|busca|pesquisa|google|chrome|word|excel|bloco"
    r"|whatsapp|email|e-mail|site|janela|aba|documento|planilha|celula|terminal|navegador|outlook)\b"
    r"|\bpor\s+favor$"
)
# O ditado instantâneo é uma lista do que PODE (forma da frase), não do que não
# pode: até MAX_TYPE_WORDS palavras e nenhuma delas liga o texto a outra coisa
# (ação seguinte, destinatário, lugar, modo de escrever) nem descreve um conteúdo
# a ser redigido. Na dúvida devolve None e o modelo decide.
_TYPE_LINKS = frozenset(
    "e ou mas que se de da do das dos em no na nos nas num numa ao aos a o as os um uma uns umas com sem por para"
    " pra pro pela pelo ate sobre como onde quando depois antes agora hoje amanha ontem aqui ai la"
    " isso isto aquilo esse essa este esta ele ela meu minha seu sua nosso nossa"
    " vez vezes novamente devagar rapido direito corretamente melhor mais menos"
    " negrito italico sublinhado maiuscula maiusculas minuscula minusculas".split()
)
# Primeira palavra que pede um conteúdo ("escreve resumo", "digita CNPJ"), não um ditado.
_TYPE_CONTENT = frozenset(
    "cnpj cpf rg cep senha login usuario email e-mail endereco nome sobrenome telefone celular data hora valor total"
    " numero codigo resumo texto mensagem resposta paragrafo paragrafos frase lista relatorio carta recado titulo"
    " assunto observacao comentario descricao".split()
)
_GERUND = re.compile(r"\w{2,}(?:ando|endo|indo)")  # "informando o atraso", "explicando ICMS"
# "digita enter" pede a tecla, não a palavra. Só estas; as outras de KEY_WORDS vão para o modelo.
_TYPE_KEYS = frozenset({"return", "tab", "escape", "space", "backspace"})


def _typed(text: str) -> Intent | None | bool:
    """Intent de digitação; None = é "escreve ..." mas vai para o modelo;
    False = a frase não é um pedido de digitação."""
    m = _TYPE.match(unicodedata.normalize("NFC", text.strip()))
    if not m:
        return False
    body = re.sub(r"[.…]+$", "", m.group("body").strip()).strip()  # o ponto final é do reconhecimento de fala
    if not body or len(body) > MAX_TYPE_CHARS_PT or len(body.split()) > MAX_TYPE_WORDS:
        return None
    if not body.isprintable() or re.search(r"[,;:!?]", body) or any(c in body for c in _QUOTES + "\\"):
        return None
    folded = fold(body)
    if _TASKY.search(folded):
        return None
    if (key := KEY_WORDS.get(folded)) is not None:
        return Intent("press", keys=(key,)) if key in _TYPE_KEYS else None
    words = [w.strip(".-") for w in folded.split()]
    if words[0] in _TYPE_CONTENT:
        return None
    if any(not w or w in _TYPE_LINKS or _GERUND.fullmatch(w) for w in words):
        return None
    return Intent("type", text=body)


# ------------------------------------------------------------------- gramática
def match_pt(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    app: str | None = None,
    apps: dict[str, str] | None = None,
) -> Intent | None:
    """O comando instantâneo que `text` pede, ou None (vai para o modelo).

    Sem efeitos colaterais. `app` é o programa em primeiro plano (nome do
    executável ou do aplicativo): os atalhos de navegador só casam quando é um
    navegador conhecido. `last_scroll` é (hora, dx, dy) da última rolagem que
    rodou, para "de novo" / "mais um pouco" dentro de `REPEAT_WINDOW_S`.
    Os tipos de Intent são os de `instant.py` mais "open_known" (text = o nome
    a digitar no Iniciar); em "press", `text` guarda o nome do atalho.
    """
    if not isinstance(text, str) or "\n" in text.strip() or "\r" in text or len(text) > 400:
        return None
    typed = _typed(text)
    if typed is not False:
        return typed  # Intent ou None
    s = clean(text)
    if not s:
        return None
    for name, rx, keys, browser_only in _SHORTCUTS:
        if rx.fullmatch(s):
            if browser_only and not is_browser(app):
                return None
            return Intent("press", text=name, keys=keys, count=REPEATED.get(name, 1))
    for rx, sign in ((_SCROLL_DOWN, 1), (_SCROLL_UP, -1)):
        if m := rx.fullmatch(s):
            if pages := m.group("pages"):
                n = 0.5 if pages == "meia" else _NUM.get(pages) or int(pages)
                return Intent("scroll", pages=sign * float(n)) if 0 < n <= MAX_SCROLL_PAGES else None
            notches = instant.DEFAULT_NOTCHES
            if times := m.group("times"):
                notches = _NUM.get(times) or int(times)
                if not 1 <= notches <= MAX_SCROLL_NOTCHES:
                    return None
            elif word := m.group("word"):
                notches = 1 if "pou" in word else 8
            return Intent("scroll", dy=sign * notches * NOTCH_PX)
    if m := _PAGE.fullmatch(s):
        return Intent("scroll", pages=1.0 if m.group("down") else -1.0)
    if m := _REPEAT.fullmatch(s):
        if last_scroll is None or now is None:
            return None
        t, dx, dy = last_scroll
        if not (0 <= now - t <= REPEAT_WINDOW_S and (dx or dy)):
            return None
        return Intent("repeat", dx=dx, dy=dy, scale=0.5 if m.group("little") else 1.0)
    if m := _PRESS.fullmatch(s):
        keys = _chord(m.group("keys"))
        # Uma letra ou número sozinho só com a palavra "tecla" ("aperta a tecla a"):
        # "aperta a" costuma ser o começo de outra frase.
        if keys and len(keys) == 1 and len(keys[0]) == 1 and not re.search(r"\btecla\b", s):
            return None
        return Intent("press", keys=keys) if keys else None
    if m := _OPEN.fullmatch(s):
        known = (known_apps() if apps is None else apps).get(m.group("name").strip())
        return Intent("open_known", text=known) if known else None
    return None


def plan_pt(
    intent: Intent,
    width: int,
    height: int,
    pointer: tuple[int, int] | None = None,
    *,
    maximized: bool | None = None,
) -> list[str]:
    """As linhas de comando (Windows) de `intent`. `maximized` diz se a janela
    em primeiro plano está maximizada (só o "minimiza" precisa). Levanta
    InstantError quando não dá para planejar; nada foi enviado ainda."""
    if intent.kind == "open_known":
        return [
            "press win",
            f"wait {OPEN_WAIT_START_MS}",
            "type " + quote(intent.text),
            f"wait {OPEN_WAIT_SEARCH_MS}",
            "press return",
        ]
    if intent.kind == "press":
        line = "press " + "+".join(intent.keys)
        if intent.text == "minimize":
            # Win+Baixo numa janela maximizada só a restaura; o segundo toque minimiza.
            if maximized is None:
                raise InstantError("não sei se a janela está maximizada")
            return [line, f"wait {MINIMIZE_WAIT_MS}", line] if maximized else [line]
        if intent.text == "restore" and maximized is not True:
            raise InstantError("a janela não está maximizada")  # Win+Baixo a minimizaria
        return [line] * max(1, intent.count)
    return instant.plan(intent, width, height, pointer)


def example_lines(width: int = 1280, height: int = 720) -> list[str]:
    """Uma amostra de TODA linha que a gramática sabe emitir (cada atalho, cada
    tecla, cada aplicativo, rolagens e digitação). Os testes conferem que
    todas passam por `parse_line`."""
    lines: list[str] = []
    for name, (_, keys, _) in SHORTCUTS.items():
        intent = Intent("press", text=name, keys=keys, count=REPEATED.get(name, 1))
        for maximized in (True, False):
            try:
                lines += plan_pt(intent, width, height, maximized=maximized)
            except InstantError:
                pass
    singles = sorted(set(KEY_WORDS.values())) + list("abcdefghijklmnopqrstuvwxyz0123456789")
    singles += [f"f{i}" for i in range(1, 13)]
    lines += [f"press {k}" for k in singles]
    lines += [f"press control+shift+{k}" for k in singles if k not in ("control", "shift")]
    for typed in sorted(set(known_apps("").values())):
        lines += plan_pt(Intent("open_known", text=typed), width, height)
    for intent in (
        Intent("scroll", dy=3 * NOTCH_PX),
        Intent("scroll", dy=-MAX_SCROLL_NOTCHES * NOTCH_PX),
        Intent("scroll", pages=0.5),
        Intent("scroll", pages=-float(MAX_SCROLL_PAGES)),
        Intent("repeat", dy=360, scale=0.5),
        Intent("type", text="Olá, mundo: ação e reação"),
    ):
        lines += plan_pt(intent, width, height)
        lines += plan_pt(intent, width, height, (width - 1, height - 1))
    return list(dict.fromkeys(lines))


# ------------------------------------------------------- janela em primeiro plano
def foreground_window() -> tuple[str | None, bool | None]:
    """(executável em minúsculas, maximizada?) da janela em primeiro plano, ou
    (None, None). Só leitura: não manda nada para a área de trabalho."""
    if sys.platform != "win32":
        return None, None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None, None
        maximized = bool(user32.IsZoomed(hwnd))
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        name = None
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value).lower() or None
            finally:
                kernel32.CloseHandle(handle)
        return name, maximized
    except Exception:
        return None, None


# ------------------------------------------------------------------- execução
_LAST_SCROLL: dict = {"v": None}  # (time.monotonic(), dx, dy) da última rolagem instantânea


def forget_scroll() -> None:
    """Esquece a última rolagem: depois de qualquer outro pedido, "de novo" /
    "mais" / "continua" não rolam a tela outra vez."""
    _LAST_SCROLL["v"] = None


def enabled(platform: str | None = None) -> bool:
    """FREEFALL_INSTANT_PT=1 e Windows (as linhas usam os atalhos do Windows)."""
    return os.environ.get("FREEFALL_INSTANT_PT") == "1" and (platform or sys.platform) == "win32"


@dataclass(frozen=True)
class Pending:
    """Um comando instantâneo reconhecido, ainda não executado."""

    intent: Intent
    app: str | None = None
    maximized: bool | None = None


def detect(text: str, *, window=None, now: float | None = None) -> Pending | None:
    """`match_pt` com o programa em primeiro plano e a última rolagem desta
    sessão. Lê a janela em primeiro plano; não envia nada."""
    app, maximized = (window or foreground_window)()
    intent = match_pt(
        text, last_scroll=_LAST_SCROLL["v"], now=time.monotonic() if now is None else now, app=app
    )
    if intent is None:
        # O pedido não é instantâneo (vai para o modelo ou é descartado): o
        # "de novo" seguinte já não se refere à rolagem.
        forget_scroll()
        return None
    return Pending(intent, app, maximized)


def _parse(lines, frame) -> list[Command] | str:
    """Os comandos de `lines`, ou o motivo da primeira linha recusada."""
    if not lines:
        return "nenhuma linha para executar"
    commands = []
    for line in lines:
        if not isinstance(line, str) or "\n" in line or "\r" in line:
            return "linha inválida"
        cmd = parse_line(line, width=frame.width, height=frame.height)
        if not isinstance(cmd, Command):
            return f"linha recusada: {getattr(cmd, 'reason', 'inválida')}"
        commands.append(cmd)
    return commands


def _result(status, timings, commands=0, error=None):
    from .brain import RunResult

    return RunResult(status, summary="", turns=0, commands=commands, timings=list(timings), error=error)


async def _start_took_focus(window) -> bool:
    """True quando o Iniciar / a Pesquisa do Windows está na frente. Só leitura;
    relê por até START_TIMEOUT_S porque o Iniciar demora num computador ocupado."""
    waited = 0.0
    while True:
        if (window()[0] or "") in START_HOSTS:
            return True
        if waited >= START_TIMEOUT_S:
            return False
        await asyncio.sleep(START_POLL_S)
        waited += START_POLL_S


async def run_instant(brain, lines: list[str], task_text: str, kind: str, *, window=None):
    """Executa `lines` pelo portão de segurança e pelo executor de `brain`,
    como `SessionBrain.raw` faz no aplicativo. Devolve um RunResult:

    - "done": todas as linhas foram permitidas e enviadas (ou simuladas);
    - "stopped": o botão de parada (Esc duas vezes) ou a pessoa interrompeu,
      ou ela respondeu "cancela" à confirmação por voz;
    - "error": uma linha foi recusada ou negada pelo portão, ou falhou.

    Nunca chama o modelo. Em simulação (`brain.cfg.dry_run`) nada é enviado:
    o executor do brain só registra o que faria.

    Em "open_known" (fora da simulação) o nome do aplicativo só é digitado se a
    janela em primeiro plano for o Iniciar (`START_HOSTS`, lido por `window`,
    por padrão `foreground_window`). Se o Iniciar não abriu, ou não dá para
    saber, a sequência para ali com "error": nada é digitado e o Enter não é
    enviado, para o nome não cair na janela em que a pessoa estava.
    """
    from .clock import ActionTiming

    frame = brain.ring.newest() or await brain.ring.wait_first(timeout=5.0)
    if frame is None:
        return _result("error", (), error="sem imagem da tela")
    commands = _parse(lines, frame)
    if isinstance(commands, str):
        return _result("error", (), error=commands)
    brain.task = task_text
    # Teclas que um pedido anterior deixou pressionadas viram combinação, como num turno.
    brain._planned_held = set(brain.gate.held)
    brain._log("instant", kind=kind, lines=len(commands), dry_run=bool(brain.cfg.dry_run))
    first = len(brain.timings)
    failure: str | None = None
    with brain.acting():
        try:
            for i, cmd in enumerate(commands, 1):
                if brain.killswitch.stopped or brain.interrupted.is_set():
                    break
                if kind == "open_known" and cmd.verb == "type" and not brain.cfg.dry_run:
                    if not await _start_took_focus(window or foreground_window):
                        failure = "o menu Iniciar não abriu; nada foi digitado"
                        break
                    if brain.killswitch.stopped or brain.interrupted.is_set():
                        break
                t = brain.clock.now()
                await brain._dispatch(cmd, ActionTiming(1, i, cmd.raw, frame.t, t, t, t, t), frame)
                last = brain.timings[-1].extra if len(brain.timings) > first else {}
                if last.get("verdict") == "deny" or last.get("error"):
                    break
        except Exception as exc:  # uma linha já pode ter sido enviada: nunca volta ao modelo
            failure = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            # Nunca deixa botão ou tecla pressionados, termine como terminar.
            await brain._let_go_bounded("instant command ended")
            brain.executor.release_all()
    timings = brain.timings[first:]
    bad = [t for t in timings if t.extra.get("error") or t.extra.get("verdict") == "deny"]
    ran = len(timings) - len(bad)
    if failure or bad:
        said = brain.confirmed[-1] if brain.confirmed else ""
        error = failure or bad[0].extra.get("error") or said or "linha negada"
        # "(not confirmed)" é o que o portão anota quando a pessoa não confirma.
        declined = not failure and "(not confirmed)" in said
        status = "stopped" if declined else "error"
    elif len(timings) < len(commands):
        status, error = "stopped", None
    else:
        status, error = "done", None
    for t in timings:
        # Sem os argumentos (o texto digitado é privado), como o aplicativo faz.
        brain._log("timing", **replace(t, command=kind, extra={}, headers_t=None, line_start_t=None).to_dict())
    brain._log("run_done", status=status, summary=f"instant: {kind}", turns=0, commands=ran, error=error)
    return _result(status, timings, ran, error)


async def try_instant(brain, pending: Pending, task_text: str, out=None, *, window=None):
    """Planeja e executa `pending`. Devolve o RunResult, ou None quando não deu
    para planejar (sem imagem da tela, estado da janela desconhecido) e NADA
    foi enviado: só então quem chamou pode seguir para `brain.run`."""
    intent = pending.intent
    frame = brain.ring.newest() or await brain.ring.wait_first(timeout=5.0)
    if frame is None:
        return None
    try:
        pointer = brain._cursor_px(frame)
    except Exception:
        pointer = None
    try:
        lines = plan_pt(intent, frame.width, frame.height, pointer, maximized=pending.maximized)
    except InstantError as exc:
        if out:
            out(f"instant: {intent.kind} não planejado ({exc}); segue para o modelo")
        return None
    if isinstance(_parse(lines, frame), str):
        return None
    kind = intent.text if intent.kind == "press" and intent.text else intent.kind
    if intent.kind == "open_known" and not brain.cfg.dry_run:
        # Antes de apertar Win: sem conseguir ler a janela da frente não haveria
        # como conferir o Iniciar depois; e com o Iniciar já aberto a tecla Win o
        # FECHARIA. Nos dois casos nada foi enviado e o modelo assume.
        exe = (window or foreground_window)()[0]
        if exe is None or exe in START_HOSTS:
            if out:
                why = "o Iniciar já está aberto" if exe else "não consegui ler a janela da frente"
                out(f"instant: {kind} não executado ({why}); segue para o modelo")
            return None
    if out:
        out(f"instant: {kind} -> {'; '.join(lines)}" + (" (simulado)" if brain.cfg.dry_run else ""))
    if intent.kind not in ("scroll", "repeat"):
        forget_scroll()  # outro comando no meio: "de novo" não repete mais a rolagem
    result = await run_instant(brain, lines, task_text, kind, window=window)
    if result.status == "done" and intent.kind in ("scroll", "repeat"):
        parts = lines[-1].split()
        _LAST_SCROLL["v"] = (time.monotonic(), int(parts[3]), int(parts[4]))
    return result
