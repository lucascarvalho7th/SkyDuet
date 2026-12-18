"""Ajuste local (Jarvis): elementos de acessibilidade no `freefall run` do Windows.

O ajudante em Rust `freefall-uia` (clients/windows/src/bin/uia.rs) lê a árvore
de UI Automation da janela que está na frente e age nos elementos sem mexer no
ponteiro. Este módulo é a ponte em Python:

- `UiaHelper`: abre o ajudante (janela oculta), conversa por linhas JSON e
  limita o tempo de cada pedido. Se o ajudante morrer, é aberto de novo.
- `WinElementStore`: o que o `Brain(elements=...)` espera (`wait_for` e
  `for_frame`), devolvendo `freefall.elements.ElementTable`.

Sem resposta a tempo, o turno fica sem tabela (`None`) e o modelo usa
coordenadas, como antes. Nada aqui manda mouse ou teclado.

Variáveis de ambiente:
  FREEFALL_ELEMENTS=1        liga (lido em `setup`)
  FREEFALL_UIA_EXE           caminho do ajudante (padrão C:\\ft\\release\\freefall-uia.exe)
  FREEFALL_UIA_TREE_MS       tempo máximo de uma leitura (padrão 1000)
  FREEFALL_UIA_ACT_MS        tempo máximo de um press/focus (padrão 2500)

Compilar o ajudante (PowerShell, na pasta clients/):
  $env:CARGO_TARGET_DIR='C:\\ft'; cargo build --release -p freefall-windows --bin freefall-uia
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Sequence

from ..elements import ElementTable, parse_table

DEFAULT_EXE = r"C:\ft\release\freefall-uia.exe"
# Um pedido sem resposta há mais tempo que isso: o ajudante travou e é fechado.
HANG_S = 5.0
# Aberturas seguidas sem nenhuma resposta: desiste até o fim da sessão.
MAX_SPAWNS = 3
# O que o executor devolve quando um press/focus não foi confirmado a tempo.
# O Invoke da UI Automation só volta quando o app termina de tratar o clique
# (um diálogo modal segura a resposta), então o comando pode ter rodado.
ACT_UNCONFIRMED = "element action not confirmed in time: it may have run; look at the screen before repeating it"
ACT_UNAVAILABLE = "element helper unavailable: use coordinates"


def _env_ms(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return v / 1000.0 if v > 0 else default


def helper_path() -> str:
    return os.environ.get("FREEFALL_UIA_EXE") or DEFAULT_EXE


class _Proc:
    """Um processo do ajudante e quem espera cada resposta dele."""

    def __init__(self, popen: subprocess.Popen):
        self.popen = popen
        self.waiting: dict[int, Future] = {}
        self.lock = threading.Lock()
        self.answered = 0
        self.closed = False  # a leitura acabou: ninguém mais responde
        threading.Thread(target=self._read, name="freefall-uia-reader", daemon=True).start()

    def _read(self) -> None:
        try:
            for raw in self.popen.stdout:  # type: ignore[union-attr]
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                with self.lock:
                    fut = self.waiting.pop(data.get("id"), None)
                    self.answered += 1
                if fut is not None and not fut.done():
                    fut.set_result(data)
        except (OSError, ValueError):
            pass
        finally:
            # Fim da saída: o ajudante morreu. Quem esperava recebe None.
            with self.lock:
                self.closed = True
                left, self.waiting = list(self.waiting.values()), {}
            for fut in left:
                if not fut.done():
                    fut.set_result(None)

    def alive(self) -> bool:
        return self.popen.poll() is None

    def send(self, rid: int, payload: dict) -> Future:
        fut: Future = Future()
        with self.lock:
            if self.closed:
                fut.set_result(None)
                return fut
            self.waiting[rid] = fut
        line = (json.dumps({**payload, "id": rid}, ensure_ascii=True) + "\n").encode("ascii")
        try:
            self.popen.stdin.write(line)  # type: ignore[union-attr]
            self.popen.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            with self.lock:
                self.waiting.pop(rid, None)
            if not fut.done():
                fut.set_result(None)
        return fut

    def kill(self) -> None:
        try:
            self.popen.kill()
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.popen.stdin.close()  # type: ignore[union-attr]  # fim de stdin: o ajudante sai sozinho
        except (OSError, ValueError):
            pass
        try:
            self.popen.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            self.kill()


class UiaHelper:
    """O ajudante `freefall-uia`: `tree` (ler) e `act` (press/focus).

    `argv` troca o comando (os testes usam um ajudante falso em Python).
    `log` recebe uma linha por leitura, com o tempo gasto.
    """

    def __init__(
        self,
        exe: str | None = None,
        *,
        argv: Sequence[str] | None = None,
        tree_timeout: float | None = None,
        act_timeout: float | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self.argv = list(argv) if argv is not None else [exe or helper_path()]
        self.tree_timeout = tree_timeout if tree_timeout is not None else _env_ms("FREEFALL_UIA_TREE_MS", 1.0)
        self.act_timeout = act_timeout if act_timeout is not None else _env_ms("FREEFALL_UIA_ACT_MS", 2.5)
        self.log = log
        self._lock = threading.Lock()
        self._proc: _Proc | None = None
        self._inflight: tuple[Future, float] | None = None
        self._next = 0
        self._spawns_unanswered = 0
        self.disabled: str | None = None  # por que desistiu, se desistiu
        self.spawned = 0  # quantas vezes o ajudante foi aberto
        self.stats = {"reads": 0, "failed": 0, "ms": 0.0, "max_ms": 0.0}

    def _say(self, text: str) -> None:
        if self.log is not None:
            try:
                self.log(text)
            except Exception:
                pass

    def _spawn(self) -> _Proc | None:
        if self.disabled:
            return None
        if self._spawns_unanswered >= MAX_SPAWNS:
            self.disabled = "o ajudante não respondeu depois de reabrir"
            self._say(f"elementos: desligados ({self.disabled})")
            return None
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            popen = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                bufsize=0,
            )
        except OSError as exc:
            self.disabled = f"não abriu {self.argv[0]}: {exc}"
            self._say(f"elementos: desligados ({self.disabled})")
            return None
        self.spawned += 1
        self._spawns_unanswered += 1
        return _Proc(popen)

    def _ensure(self) -> _Proc | None:
        """Com `_lock`. O processo vivo, abrindo (de novo) se preciso."""
        if self._proc is not None and not self._proc.alive():
            self._proc = None
            self._inflight = None
        if self._proc is None:
            self._proc = self._spawn()
        return self._proc

    def _drop(self) -> None:
        """Com `_lock`. Fecha o processo atual à força."""
        if self._proc is not None:
            self._proc.kill()
        self._proc = None
        self._inflight = None

    def _send(self, payload: dict) -> tuple[_Proc, Future] | None:
        with self._lock:
            if self._inflight is not None:
                fut, t0 = self._inflight
                if not fut.done():
                    if time.monotonic() - t0 < HANG_S:
                        return None  # ainda ocupado com o pedido anterior: não empilha
                    self._drop()  # travou
                else:
                    self._inflight = None
            proc = self._ensure()
            if proc is None:
                return None
            self._next += 1
            fut = proc.send(self._next, payload)
            self._inflight = (fut, time.monotonic())
            return proc, fut

    def request(self, payload: dict, timeout: float, *, kill_on_timeout: bool = False) -> dict | None:
        """Um pedido e a resposta dele, ou None (sem resposta a tempo, ocupado,
        desligado). Bloqueia até `timeout`: chame por `asyncio.to_thread`.
        Se o ajudante morreu antes de responder, abre outro e tenta uma vez."""
        for attempt in (0, 1):
            sent = self._send(payload)
            if sent is None:
                return None
            proc, fut = sent
            try:
                data = fut.result(timeout)
            except FutureTimeout:
                if kill_on_timeout:
                    with self._lock:
                        if self._proc is proc:
                            self._drop()
                return None
            if data is not None:
                with self._lock:
                    self._spawns_unanswered = 0
                    if self._inflight is not None and self._inflight[0] is fut:
                        self._inflight = None
                return data
            # None: o processo morreu sem responder.
            with self._lock:
                if self._proc is proc:
                    self._drop()
            if attempt == 0:
                self._say("elementos: o ajudante fechou; abrindo de novo")
        return None

    def ping(self, timeout: float = 2.0) -> bool:
        data = self.request({"op": "ping"}, timeout)
        return bool(data and data.get("ok") is True)

    def tree_sync(self, region: Sequence[float], frame: Sequence[int], seq: int = 0) -> dict | None:
        t0 = time.monotonic()
        data = self.request(
            {"op": "tree", "seq": int(seq), "region": [float(v) for v in region], "frame": [int(v) for v in frame]},
            self.tree_timeout,
        )
        total = (time.monotonic() - t0) * 1000.0
        self.stats["reads"] += 1
        if data is None or "error" in data:
            self.stats["failed"] += 1
            why = data.get("error") if data else f"sem resposta em {total:.0f} ms"
            self._say(f"elementos: sem tabela neste passo ({why})")
            return None
        self.stats["ms"] += total
        self.stats["max_ms"] = max(self.stats["max_ms"], total)
        n = len(data.get("elements") or [])
        self._say(
            f"elementos: {n} de {data.get('app') or '?'} em {total:.0f} ms (leitura {data.get('ms', '?')} ms)"
        )
        return data

    async def tree(self, region: Sequence[float], frame: Sequence[int], seq: int = 0) -> dict | None:
        """A tabela da janela da frente como payload `ax.elements`, ou None."""
        return await asyncio.to_thread(self.tree_sync, region, frame, seq)

    def act_sync(self, table: str, n: int, action: str, element: dict | None = None) -> dict:
        payload: dict[str, Any] = {"op": "act", "table": table, "n": int(n), "action": action}
        if element:
            payload["element"] = {k: element[k] for k in ("role", "x", "y", "w", "h") if k in element}
        with self._lock:
            busy = self._inflight is not None and not self._inflight[0].done()
        if busy:
            # Uma leitura lenta ainda está em andamento: espera um pouco por ela.
            end = time.monotonic() + min(self.tree_timeout, 1.0)
            while time.monotonic() < end:
                with self._lock:
                    if self._inflight is None or self._inflight[0].done():
                        break
                time.sleep(0.01)
        t0 = time.monotonic()
        sent_before = self._next
        data = self.request(payload, self.act_timeout, kill_on_timeout=True)
        if data is None:
            if self._next == sent_before:
                return {"error": ACT_UNAVAILABLE}  # nada foi enviado
            return {"error": ACT_UNCONFIRMED}
        ms = (time.monotonic() - t0) * 1000.0
        self._say(f"elementos: {action} #{n} -> {data.get('how') or data.get('error')} em {ms:.0f} ms")
        return data

    async def act(self, table: str, n: int, action: str, element: dict | None = None) -> dict:
        """`press` ou `focus` no elemento `n` da tabela. Devolve {"ok": True,
        "how": ...} ou {"error": ...} (`stale_target` quando a tela mudou).
        Um foco só vale com "focused": True na resposta: o ajudante conferiu
        que o foco do teclado está no elemento (senão `ax_focus_failed`); o
        executor não digita nada sem isso."""
        return await asyncio.to_thread(self.act_sync, table, n, action, element)

    def close(self) -> None:
        with self._lock:
            proc, self._proc, self._inflight = self._proc, None, None
        if proc is not None:
            proc.close()


class WinElementStore:
    """A tabela de elementos de cada quadro, lida na hora pelo ajudante.

    Mesma interface que o `Brain` usa de `freefall.elements.ElementStore`:
    `await wait_for(seq, width, height, timeout)` e `for_frame(width, height)`.

    A região pedida ao ajudante é o retângulo capturado do quadro
    (`frame.display`: x, y, largura e altura em pixels físicos da tela; com
    display=-1 é a tela virtual inteira), e o tamanho é o da imagem que o
    modelo vê. O ajudante faz `(tela - origem) * imagem / região`
    (clients/windows/src/uia.rs `frame_rect`), a conta inversa de
    `act/mapping.py` `Mapping.to_global`: o centro `@x,y` de cada elemento cai
    no mesmo pixel da captura.
    """

    def __init__(self, helper: UiaHelper, ring=None, display=None):
        self.helper = helper
        self.ring = ring
        self.display = display
        self.latest: ElementTable | None = None
        self.app: str | None = None  # o executável da janela lida por último
        self._reading = asyncio.Lock()

    def clear(self) -> None:
        self.latest = None

    def for_frame(self, width: int, height: int) -> ElementTable | None:
        t = self.latest
        return t if t is not None and t.fits(width, height) else None

    def _region(self, seq: int, width: int, height: int) -> list[float] | None:
        d = None
        if self.ring is not None:
            frames = [f for f in self.ring.latest(8) if (f.width, f.height) == (width, height)]
            exact = [f for f in frames if f.seq == seq]
            f = (exact or frames or [None])[-1]
            d = f.display if f is not None else None
        d = d or self.display
        if d is None or d.width_pt <= 0 or d.height_pt <= 0:
            return None
        return [float(d.x), float(d.y), float(d.width_pt), float(d.height_pt)]

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.3) -> ElementTable | None:
        """A tabela lida no quadro `seq` ou depois; lê agora se a guardada é
        mais antiga. O limite de tempo é o do ajudante (FREEFALL_UIA_TREE_MS),
        não `timeout`: aqui não há um cliente mandando tabelas sozinho, a
        leitura começa neste pedido. None quando não deu (o turno segue sem
        tabela)."""
        async with self._reading:
            t = self.latest
            if t is not None and t.frame_seq >= seq and t.fits(width, height):
                return t
            region = self._region(seq, width, height)
            if region is None:
                self.latest = None
                return None
            data = await self.helper.tree(region, [width, height], seq)
            table = None
            if data is not None:
                try:
                    table = parse_table({**data, "frame_seq": seq})
                except ValueError:
                    table = None
            if table is not None and not table.fits(width, height):
                table = None
            self.latest = table if table is not None and len(table) else None
            self.app = data.get("app") if data else None
            return self.latest


_SHARED: UiaHelper | None = None


def enabled() -> bool:
    return sys.platform == "win32" and os.environ.get("FREEFALL_ELEMENTS") == "1"


def shared_helper(log: Callable[[str], None] | None = None) -> UiaHelper | None:
    """Um ajudante para a sessão inteira (o modo contínuo chama `_run_async`
    a cada pedido; reabrir o processo a cada um custaria tempo e o app da
    frente teria de montar a árvore de acessibilidade outra vez). None quando
    desligado ou quando o executável não existe."""
    global _SHARED
    if not enabled():
        return None
    if _SHARED is None:
        path = helper_path()
        if not os.path.isfile(path):
            if log is not None:
                log(f"elementos: {path} não encontrado; seguindo só com coordenadas")
            return None
        _SHARED = UiaHelper(path)
    _SHARED.log = log
    return None if _SHARED.disabled else _SHARED


def close_shared() -> None:
    """Fecha o ajudante da sessão (no fim do modo contínuo ou de um run avulso)."""
    global _SHARED
    helper, _SHARED = _SHARED, None
    if helper is not None:
        helper.close()


def setup(ring=None, display=None, log: Callable[[str], None] | None = None):
    """`(helper, store)` para o cli, ou `(None, None)` quando FREEFALL_ELEMENTS
    não é 1, não é Windows ou o ajudante não existe."""
    helper = shared_helper(log)
    if helper is None:
        return None, None
    return helper, WinElementStore(helper, ring=ring, display=display)
