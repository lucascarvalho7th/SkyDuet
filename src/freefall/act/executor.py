"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace as _replace  # Ajuste local: `type #N` vira um `type` comum
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.gate import TEXT_INPUT_ROLES  # Ajuste local: `type #N` só em elemento que aceita texto
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}
# Ajuste local: começo do erro quando um foco pelo ajudante não foi confirmado
# (o mesmo código que o ajudante freefall-uia e o cliente original usam).
AX_FOCUS_UNCONFIRMED = "ax_focus_failed"


def type_refusal(n: int, limit: int) -> str | None:
    """Why a type line of `n` characters is refused where one line types at
    most `limit`, else None."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None
    # What an `open` opened, as the client reports it: app | folder | url | draft.
    opened_kind: str | None = None


class Executor:
    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        live: bool = False,
        elements=None,  # Ajuste local: quem executa `press #N` / `focus #N` (act/uia_win.py UiaHelper)
    ):
        self.elements = elements  # Ajuste local
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            if self.elements is not None:
                # Ajuste local: no Windows o ajudante freefall-uia age no elemento.
                return await self._execute_element(cmd, res)
            # Only a client that sent the element table can act on its ids.
            res.error = "element commands need a client with an element table"
            return res
        if cmd.verb == "open" and self.live:
            # Opening apps and folders is done by the Freefall app client.
            res.error = "open needs the Freefall app client"
            return res
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the Freefall app client"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "type" and limit is not None:
            # A backend that types one character at a time (Windows, public
            # #1260) takes at most `limit` per line, as the Windows client.
            # The brain refuses such a line first (Brain.refuses) and goes on;
            # this is the backstop for any other caller.
            res.error = type_refusal(len(cmd.args.get("text", "")), limit)
            if res.error:
                return res
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _execute_element(self, cmd: Command, res: ExecResult) -> ExecResult:
        """Ajuste local: `press #N` e `focus #N` vão para o ajudante de UI
        Automation (sem ponteiro); `type #N "texto"` foca o campo pelo ajudante
        e digita pelo teclado de sempre (ValuePattern.SetValue não gera eventos
        de tecla, e campos de páginas web o ignoram). Em dry-run nada é enviado."""
        if not self.live:
            res.posted_t = self.clock.now()
            return res
        if self.killswitch.stopped:
            res.error = "stopped by kill switch"
            return res
        table, n = cmd.args.get("table"), cmd.args.get("el")
        if not isinstance(table, str) or not isinstance(n, int):
            res.error = "no element table"
            return res
        if cmd.verb == "el_type":
            # Como no cliente original ("element takes no text"): digitar com o
            # foco num botão, numa linha ou num link aciona atalhos do diálogo
            # (a letra sublinhada) em vez de escrever. Recusa antes de focar.
            el = cmd.args.get("element")
            role = str(el.get("role") or "") if isinstance(el, dict) else ""
            if role not in TEXT_INPUT_ROLES:
                res.error = (
                    f"type #{n} refused: element #{n} is a {role or 'unknown element'}, not a text field. "
                    f"Nothing was focused or typed. Use press #{n} to press it, or pick a field, "
                    "combobox or document element (or click the text box and use a plain type line)."
                )
                return res
        text = cmd.args.get("text", "") if cmd.verb == "el_type" else ""
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "el_type" and limit is not None:
            res.error = type_refusal(len(text), limit)  # antes de focar: nada pela metade
            if res.error:
                return res
        action = "press" if cmd.verb == "el_press" else "focus"
        try:
            reply = await self.elements.act(table, n, action, cmd.args.get("element"))
        except Exception as exc:
            reply = {"error": f"element helper failed: {exc}"}
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            res.error = str((reply or {}).get("error") or "element helper gave no answer")
            res.posted_t = self.clock.now()
            return res
        if action == "focus" and reply.get("focused") is not True:
            # O ajudante só manda "focused": true depois de conferir que o foco
            # do teclado está no elemento. Sem isso (ajudante antigo, resposta
            # estranha) as teclas iriam para o que já tinha foco: não digita.
            res.error = (
                f"{AX_FOCUS_UNCONFIRMED}: the helper did not confirm that element #{n} took keyboard focus. "
                "Nothing was typed. Click it by coordinates, then use a plain type line."
            )
            res.posted_t = self.clock.now()
            return res
        if cmd.verb == "el_type" and text:
            await asyncio.sleep(0.05)  # o foco chega ao campo antes da primeira tecla
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                res.posted_t = self.clock.now()
                return res
            typed = ExecResult(_replace(cmd, verb="type", args={"text": text}))
            try:
                typed.events = plan_events(typed.command, None, deepcopy(self.held))
                await self._post_events(typed)
            except Exception as exc:
                typed.error = typed.error or str(exc)
            except BaseException:
                self.release_all()
                raise
            res.events, res.error = typed.events, typed.error
            if res.error:
                self.release_all()
        res.posted_t = self.clock.now()
        res.injected = res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs
