"""freefall run | doctor | replay | bench | serve | mcp | update"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import shutil
import socket
import sys
import textwrap
import time
from contextlib import aclosing
from pathlib import Path
from typing import TextIO

from . import __version__, app_status
from .config import Config, ConfigError, load_config, split_spec

DEFAULT_PING_MODELS = {
    "openai": "openai:gpt-6-luna",
    "anthropic": "anthropic:claude-haiku-5-5",
    "gemini": "gemini:gemini-3.1-flash-lite",
    "openrouter": "openrouter:google/gemini-3.1-flash-lite",
    "deepseek": "deepseek:deepseek-flash",
}


# --------------------------------------------------------------------- helpers
# The narrowest terminal the report still reads on. Below this the wrap is
# tighter than a sentence, and a hanging indent costs more than it gives.
_REPORT_MIN_WIDTH = 24


def report_width() -> int:
    """How wide to print: COLUMNS when the shell sets it, the terminal's own
    width when it has one, 80 when there is nothing to ask (a pipe, a log)."""
    try:
        columns = shutil.get_terminal_size((80, 24)).columns
    except (OSError, ValueError):
        columns = 80
    return max(_REPORT_MIN_WIDTH, columns)


def report_lines(text: str, first: str = "", rest: str | None = None) -> list[str]:
    """`text` broken into lines that fit the terminal, with the continuation
    indented under `first`. A numbered fix keeps its number on the first line
    and its words under each other, instead of running back to the margin and
    losing the list on a narrow window."""
    width = report_width()
    if first.strip() and len(first) > width - 8:
        # The columns in front of the text are already wider than the window:
        # put the text under them instead of letting it hang off the edge.
        indent = "    "
        return [first.rstrip()] + textwrap.wrap(
            text,
            width=width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )
    out = textwrap.wrap(
        text,
        width=width,
        initial_indent=first,
        subsequent_indent=rest if rest is not None else " " * len(first),
        break_long_words=False,
        break_on_hyphens=False,
    )
    return out or [first]


def print_report(text: str, first: str = "", rest: str | None = None) -> None:
    for line in report_lines(text, first, rest):
        print(line)


def _apply_key_envs(cfg: Config, pairs: list[str] | None) -> None:
    for pair in pairs or []:
        vendor, sep, env = pair.partition("=")
        if not sep or not env:
            raise SystemExit(f"--key-env expects VENDOR=ENV_NAME, got {pair!r}")
        cfg.set_key_env(vendor.strip().lower(), env.strip())


def _config_from_args(args) -> Config:
    overrides = {
        "provider": getattr(args, "provider", None),
        "decider": getattr(args, "decider", None),
        "max_turns": getattr(args, "max_turns", None),
        "fps": getattr(args, "fps", None),
        "display": getattr(args, "display", None),
        "stt": getattr(args, "stt", None),
        "stt_language": getattr(args, "stt_language", None),
        "runs_dir": getattr(args, "runs_dir", None),
        "pointer": getattr(args, "pointer", None),
    }
    extra = {"app_provider": args.app_provider} if getattr(args, "app_provider", None) else {}
    cfg = load_config(getattr(args, "config", None), overrides, **extra)
    from .audio.stt import normalize_language

    try:
        cfg.stt_language = normalize_language(cfg.stt_language)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if getattr(args, "exclude_app", None):
        cfg.exclude_bundle_ids = list(cfg.exclude_bundle_ids) + list(args.exclude_app)
    _apply_key_envs(cfg, getattr(args, "key_env", None))
    return cfg


def _key_vendor(spec: str) -> str | None:
    """The vendor whose key a spec needs (None = no key needed)."""
    vendor, rest = split_spec(spec)
    if vendor in {
        "local",
        "heuristic",
        "none",
        "fake",
        "off",  # push to talk turned off (audio/stt.py OffSTT)
        "nemotron",
        "ollama",
        "lmstudio",
        "vllm",
        "openai-compatible",
        "whisper-local",
        "chatgpt",
        "codex",
        "parakeet",
        "canary",
        "whisper",
    }:
        return None
    if vendor == "structured":
        return _key_vendor(rest)
    if vendor in {"jev", "typesafe"} and rest.startswith("openrouter:"):
        return "openrouter"
    return {
        "openai-decisions": "openai",
        "decisions": "openai",
        "jev": "typesafe",
        "gemini-decision": "gemini",
        "claude": "anthropic",
        "google": "gemini",
        "gemini-live": "gemini",
        "gemini-duplex": "gemini",
        "gemini-computer-use": "gemini",
        "openai-responses": "openai",
        "openai-realtime": "openai",
        "realtime": "openai",
        "qwen": "dashscope",
        "qwen-omni": "dashscope",
    }.get(vendor, vendor)


def _vendor_has_key(cfg: Config, spec: str) -> bool:
    key_vendor = _key_vendor(spec)
    return key_vendor is None or cfg.api_key(key_vendor) is not None


# ---------------------------------------------------------------------- doctor
def _perm_checks_windows() -> list[tuple[str, str, str]]:
    """Windows has no TCC-style permission prompts; report what applies."""
    rows = []
    try:
        import ctypes

        elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        elevated = False
    rows.append(("Screen capture", "ok", "capture (no permission prompt on Windows)"))
    rows.append(
        (
            "Input injection",
            "ok" if elevated else "limited",
            "--live" + ("" if elevated else " (elevated targets need running as administrator)"),
        )
    )
    try:
        import sounddevice
    except ImportError:
        rows.append(("Microphone", "not checked", "--voice needs pip install 'freefall[voice]'"))
    except Exception:  # PortAudio missing or broken; doctor must still finish.
        rows.append(("Microphone", "unavailable", "--voice could not load PortAudio"))
    else:
        try:
            # Query the same format as mic_chunks without starting a recording.
            _call_with_timeout(
                lambda: sounddevice.check_input_settings(samplerate=16000, channels=1, dtype="int16"),
                _MIC_QUERY_TIMEOUT_S,
            )
        except TimeoutError:
            rows.append(
                (
                    "Microphone",
                    "unverified",
                    f"--voice: the default input did not answer the 16 kHz mono PCM16 query"
                    f" within {_MIC_QUERY_TIMEOUT_S:g} s (audio driver stuck?)",
                )
            )
        except Exception:
            rows.append(("Microphone", "unavailable", "--voice needs a default input supporting 16 kHz mono PCM16"))
        else:
            rows.append(("Microphone", "ok", "--voice (default input supports 16 kHz mono PCM16)"))
    return rows


# A stuck audio driver can block PortAudio's format query forever; doctor gives up after this.
_MIC_QUERY_TIMEOUT_S = 5.0


def _call_with_timeout(fn, timeout_s: float) -> None:
    """Run fn on a daemon thread; raise TimeoutError if it has not returned in time.

    A hung C call cannot be cancelled, so the thread is left behind; being a daemon,
    it does not keep the process alive. An exception raised by fn is re-raised here.
    """
    import threading

    done = threading.Event()
    failure: list[BaseException] = []

    def run() -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            failure.append(exc)
        finally:
            done.set()

    threading.Thread(target=run, name="doctor-mic-query", daemon=True).start()
    if not done.wait(timeout_s):
        raise TimeoutError(f"no answer within {timeout_s:g} s")
    if failure:
        raise failure[0]


def _perm_checks_macos() -> list[tuple[str, str, str]]:
    rows = []
    try:
        import Quartz as Q

        rows.append(("Screen Recording", "ok" if Q.CGPreflightScreenCaptureAccess() else "MISSING", "capture"))
        rows.append(
            (
                "Input Monitoring",
                "ok" if Q.CGPreflightListenEventAccess() else "MISSING",
                "user-input interrupt, Esc x2",
            )
        )
        rows.append(("Post events", "ok" if Q.CGPreflightPostEventAccess() else "MISSING", "--live injection"))
    except Exception as exc:
        rows.append(("Quartz", f"ERROR {exc}", ""))
    from .act.ax import is_trusted

    rows.append(("Accessibility", "ok" if is_trusted() else "MISSING", "AX inspect, --live injection"))
    try:
        import AVFoundation as AV

        status = AV.AVCaptureDevice.authorizationStatusForMediaType_(AV.AVMediaTypeAudio)
        names = {0: "not asked yet", 1: "restricted", 2: "DENIED", 3: "ok"}
        rows.append(("Microphone", names.get(int(status), str(status)), "--voice"))
    except Exception as exc:
        rows.append(("Microphone", f"unknown ({type(exc).__name__})", "--voice"))
    return rows


def _perm_checks() -> list[tuple[str, str, str]]:
    if sys.platform == "win32":
        return _perm_checks_windows()
    return _perm_checks_macos()


def _ping_specs(cfg: Config) -> list[str]:
    from .providers import VENDORS

    # Match adapters, not keys: Gemini Live shares a key with the text adapter.
    selected, _ = split_spec(cfg.provider)
    return [
        cfg.provider if VENDORS.get(selected) == VENDORS[vendor] else default
        for vendor, default in DEFAULT_PING_MODELS.items()
        if cfg.api_key(vendor)
    ]


async def _ping(spec: str, cfg: Config) -> tuple[bool, str]:
    from .providers import get_provider
    from .providers.base import Message

    try:
        p = get_provider(spec, cfg)
        t0 = time.perf_counter()
        first = None
        text = ""
        async for chunk in p.stream([Message("user", "Reply with the single word: ok")], max_tokens=20):
            if first is None:
                first = (time.perf_counter() - t0) * 1000
            text += chunk
        total = (time.perf_counter() - t0) * 1000
        if not text.strip():
            return False, "FAIL no text returned within the 20-token ping limit"
        return True, f"ok  first token {first or 0:.0f} ms, total {total:.0f} ms, reply {text.strip()[:20]!r}"
    except Exception as exc:
        return False, f"FAIL {type(exc).__name__}: {str(exc)[:160]}"


def _is_loopback(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "::1"} or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_server_status(r, url: str) -> str:
    if r.status_code != 200:
        return f"HTTP {r.status_code} ({url})"
    try:
        payload = r.json()
    except Exception:
        return f"unexpected response ({url})"
    if not isinstance(payload, dict) or "data" not in payload:
        return f"unexpected response ({url})"
    data = payload["data"]
    if data is None:
        return f"reachable at {url} (0 models)"
    if not isinstance(data, list):
        return f"unexpected response ({url})"
    return f"reachable at {url} ({len(data)} models)"


async def _local_servers(cfg: Config, transport=None) -> list[tuple[str, str]]:
    import httpx

    out = []
    # Loopback servers skip HTTP(S)_PROXY: a proxy cannot reach this Mac's localhost.
    async with (
        httpx.AsyncClient(timeout=0.5, trust_env=False, transport=transport) as local_c,
        httpx.AsyncClient(timeout=0.5, transport=transport) as remote_c,
    ):
        for vendor in ("ollama", "lmstudio", "vllm"):
            try:
                url = cfg.base_url(vendor)
            except ValueError as exc:
                out.append((vendor, f"misconfigured: {exc}"))
                continue
            c = local_c if _is_loopback(url) else remote_c
            # A gateway that asks for a key (public #1283): the vendor's own key,
            # to that vendor's configured address only.
            key = cfg.api_key(vendor)
            headers = {"authorization": f"Bearer {key}"} if key else None
            try:
                r = await c.get(f"{url}/models", headers=headers)
                out.append((vendor, _local_server_status(r, url)))
            except Exception:
                out.append((vendor, f"not running ({url})"))
    return out


LOCAL_SERVERS = {
    "ollama": ("Ollama", "ollama serve"),
    "lmstudio": ("LM Studio", "start the server in LM Studio"),
    "vllm": ("vLLM", "vllm serve <model>"),
}


def _local_up(local: list[tuple[str, str]]) -> set[str]:
    """Local servers that answered with at least one model: a server with none cannot run a turn."""
    return {v for v, s in local if s.startswith("reachable") and not s.endswith("(0 models)")}


KEY_ENV_FOR = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "vercel": "AI_GATEWAY_API_KEY",
}

# Freefall.app: provider names in Settings -> brain vendor. Keys live in the
# login Keychain (service ai.freefall.app, account = env var name) and reach
# only the brain the app starts, as that process's environment.
APP_ID = "ai.freefall.app"
APP_PROVIDERS = {
    "openrouter": "openrouter",
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "deepseek": "deepseek",
    "vercel": "vercel",
    "vercel ai gateway": "vercel",
    "local": "ollama",
    "demo": "fake",
}
# Set by Freefall.app on the brain it starts: the key env var names it supplied
# from the Keychain (names only, never values). Present = the app started us.
APP_KEYS_ENV = "FREEFALL_APP_KEYS"


def app_keychain_service() -> str:
    return os.environ.get("FREEFALL_KEYCHAIN_SERVICE") or APP_ID


def _run_quiet(argv: list[str]):
    import subprocess

    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None


def app_selection(run=_run_quiet) -> tuple[str | None, bool | None]:
    """(provider picked in Freefall.app, is its key saved in the Keychain).

    Reads the app's settings and asks the Keychain whether an item exists
    (`security find-generic-password` without -g/-w: attributes only, the key
    is never read or printed, and there is no prompt)."""
    r = run(["/usr/bin/defaults", "read", APP_ID, "provider"])
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None, None
    name = r.stdout.strip()
    account = KEY_ENV_FOR.get(APP_PROVIDERS.get(name.lower(), ""))
    if account is None:
        return name, None
    k = run(["/usr/bin/security", "find-generic-password", "-s", app_keychain_service(), "-a", account])
    return name, (None if k is None else k.returncode == 0)


def selected_key_report(cfg: Config, app_provider: str | None, app_key_saved: bool | None) -> list[str]:
    """Plain words: the selected model, and whether its key is available. Never a key value."""
    lines = []
    key_vendor = _key_vendor(cfg.provider)
    if key_vendor is None:
        lines.append(f"Selected model: {cfg.provider} (needs no key)")
    else:
        env = " or ".join(cfg.key_envs.get(key_vendor, [])) or f"a {key_vendor} key"
        src = cfg.api_key_source(key_vendor)
        lines.append(
            f"Selected model: {cfg.provider}. Its key {env} is available here (from ${src})."
            if src
            else f"Selected model: {cfg.provider}. FAIL: its key {env} is NOT set in this terminal, so every "
            "request to a brain started here fails."
        )
    if app_provider:
        account = KEY_ENV_FOR.get(APP_PROVIDERS.get(app_provider.lower(), ""))
        if account is None:
            lines.append(f"Freefall.app uses {app_provider}, which needs no key.")
        elif app_key_saved:
            lines.append(
                f"Freefall.app uses {app_provider}. Its key {account} is saved in the Keychain and goes "
                "only to the brain the app starts. A brain you start here reads this terminal instead."
            )
        elif app_key_saved is False:
            lines.append(
                f"FAIL: Freefall.app uses {app_provider}, but no {account} is saved in the app yet, so every "
                "request in the app fails. Paste it in Freefall > Settings > Models."
            )
        else:
            lines.append(f"Freefall.app uses {app_provider}; could not check the Keychain for {account}.")
    return lines


PERM_PANES = {
    "Screen Recording": (
        "Privacy_ScreenCapture",
        "Screen & System Audio Recording",
        "Freefall cannot see the screen, so the model gets no frames.",
    ),
    "Accessibility": ("Privacy_Accessibility", "Accessibility", "Freefall cannot press buttons or type in live mode."),
    "Input Monitoring": (
        "Privacy_ListenEvent",
        "Input Monitoring",
        "Esc twice (the stop key) and stop-on-touch do not work.",
    ),
    "Post events": ("Privacy_Accessibility", "Accessibility", "live mode cannot post clicks or keys."),
}


def _host_app() -> str:
    """Plain name of the app that owns this terminal's permissions."""
    term = os.environ.get("TERM_PROGRAM", "")
    return {
        "Apple_Terminal": "Terminal",
        "iTerm.app": "iTerm",
        "vscode": "Visual Studio Code (or Cursor)",
        "WezTerm": "WezTerm",
        "ghostty": "Ghostty",
        "WarpTerminal": "Warp",
    }.get(term, term or "your terminal app")


def doctor_fixes(
    perms: list[tuple[str, str, str]],
    key_vendors: set[str],
    local_up: set[str],
    cfg: Config,
    host_app: str = "your terminal app",
    app: tuple[str | None, bool | None] = (None, None),
    app_installed: bool = False,
) -> list[str]:
    """Plain-word fixes for what `doctor` found. Empty list = nothing to fix.

    `app` is app_selection(): the provider picked in Freefall.app and whether
    its key is saved. A keyed provider with no key fails every request, so it
    is always a fix, never "All good".

    `app_installed`: Freefall.app is on this Mac. The terminal's permissions
    are then not fixes (they only matter for `freefall run` in this terminal, and
    turning them on does nothing for the app); see terminal_permission_fixes."""
    fixes: list[str] = [] if app_installed else terminal_permission_fixes(perms, host_app)
    _model_fixes(fixes, key_vendors, local_up, cfg, app)
    return fixes


CLI_TRY = 'freefall run --text "open the Downloads folder"'


def all_good_line(has_app: bool, terminal_ready: bool) -> str:
    """What to try when nothing needs fixing. With Freefall.app installed the
    terminal's grants are notes, not fixes, so `freefall run` is suggested only
    when this terminal has them: otherwise it fails here and sends people
    back to granting the terminal."""
    if not has_app:
        return f"All good. Try a safe dry run: {CLI_TRY}"
    line = "All good. Try a request in Freefall.app: hold the talk shortcut, or click its menu bar icon and type."
    if terminal_ready:
        line += f" From this terminal: {CLI_TRY}"
    return line


def terminal_permission_fixes(perms: list[tuple[str, str, str]], host_app: str) -> list[str]:
    """Fixes for the permissions of the app that runs this terminal."""
    fixes: list[str] = []
    for name, status, _why in perms:
        if name == "Microphone":
            if status == "DENIED":
                fixes.append(
                    f"Microphone is blocked for {host_app}. Only needed for --voice. Turn it on in "
                    "System Settings > Privacy & Security > Microphone, then restart the app."
                )
            continue
        if status == "ok" or name not in PERM_PANES:
            continue
        pane, label, effect = PERM_PANES[name]
        fixes.append(
            f"{name} is off, so {effect} Open System Settings > Privacy & Security > {label}, turn on "
            f"{host_app}, then quit and reopen it. Shortcut: "
            f"open 'x-apple.systempreferences:com.apple.preference.security?{pane}'"
        )
    return fixes


def _model_fixes(
    fixes: list[str],
    key_vendors: set[str],
    local_up: set[str],
    cfg: Config,
    app: tuple[str | None, bool | None],
) -> None:
    vendor, _ = split_spec(cfg.provider)
    usable = bool(key_vendors) or bool(local_up)
    if not usable and sys.platform == "win32":
        fixes.append(
            "No model is reachable. Set $env:OPENROUTER_API_KEY in PowerShell or start Ollama. "
            "For an offline demo run freefall run --provider fake:demo --text hi"
        )
    elif not usable:
        fixes.append(
            "No model is reachable: no API key in the environment and no local server running. Pick one: "
            "export OPENROUTER_API_KEY=... (one key, many models), start Ollama (ollama serve), or "
            "use your ChatGPT plan: install the Codex CLI, run codex login, then --provider chatgpt:. "
            "Using the app instead? Paste the key in Freefall.app > Settings > Models; the app hands it "
            "only to the brain it starts, not to this terminal. To try it with no model at all: "
            "freefall run --provider fake:demo --text hi"
        )
    elif not _vendor_has_key(cfg, cfg.provider):
        # The key's vendor, not the spec's: claude:... and openai-responses:...
        # need the Anthropic and OpenAI keys the app's providers use.
        key_vendor = _key_vendor(cfg.provider) or vendor
        env = KEY_ENV_FOR.get(key_vendor, f"the {key_vendor} key")
        alt = next((DEFAULT_PING_MODELS[v] for v in DEFAULT_PING_MODELS if v in key_vendors), None)
        hint = f", or use a model you have a key for: --provider {alt}" if alt else ""
        fix = f"The configured model {cfg.provider} needs {env}, which is not set. Set {env} in your environment{hint}."
        app_name = app[0]
        if app_name and APP_PROVIDERS.get(app_name.lower()) != key_vendor:
            fix += f" This is only for a brain you start in this terminal: Freefall.app uses {app_name}."
        fixes.append(fix)
    elif vendor in LOCAL_SERVERS and vendor not in local_up:
        name, start = LOCAL_SERVERS[vendor]
        try:
            where = f" at {cfg.base_url(vendor)}"
        except ValueError:
            where = ""
        alt = next((f"--provider {v}:<model>" for v in LOCAL_SERVERS if v in local_up), None)
        alt = alt or next(
            (f"--provider {DEFAULT_PING_MODELS[v]}" for v in DEFAULT_PING_MODELS if v in key_vendors), None
        )
        hint = f", or use a model that is ready: {alt}" if alt else ""
        fixes.append(
            f"The configured model {cfg.provider} runs on {name}, which is not serving any model{where}. "
            f"Start it ({start}) and load a model{hint}."
        )
    app_name, app_key_saved = app
    app_account = KEY_ENV_FOR.get(APP_PROVIDERS.get((app_name or "").lower(), ""))
    if app_name and app_account and app_key_saved is False:
        fixes.append(
            f"Freefall.app uses {app_name}, which needs {app_account}, but none is saved in the app, so "
            f"every request in the app fails. Paste the key in Freefall > Settings > Models, or pick "
            "Local there to use Ollama on this Mac with no key."
        )


def doctor_notes(cfg: Config) -> list[str]:
    """Things that work but could be better. Not problems."""
    notes = []
    if not _vendor_has_key(cfg, cfg.decider):
        # The variable this checker reads (GEMINI_API_KEY for gemini-decision).
        vendor = _key_vendor(cfg.decider) or "openai"
        env = (cfg.key_envs.get(vendor) or [KEY_ENV_FOR.get(vendor, "OPENAI_API_KEY")])[0]
        notes.append(
            f"The safety checker {cfg.decider} has no key, so Freefall uses the offline 'local' checker. "
            f"That works; set {env} for a smarter one."
        )
    return notes


def pointer_check(cfg: Config, probe=None) -> tuple[str, str | None]:
    """(status line, fix or None) for the pointer lane. Sends no frames."""
    if not cfg.pointer or cfg.pointer.strip().lower() in ("off", "none"):
        return "off (optional: FREEFALL_POINTER=dexter and FREEFALL_DEXTER_URL=ws://host:port/ws)", None
    from .point import PointerError, pointer_url
    from .point.dexter import cleartext_remote
    from .point.dexter import probe as dexter_probe

    try:
        url = pointer_url(cfg.pointer, cfg)
    except PointerError as exc:
        return f"MISCONFIGURED: {exc}", f"The pointer lane is on but {exc}."
    try:
        status = asyncio.run((probe or dexter_probe)(url, cfg.api_key("dexter")))
    except PointerError as exc:
        return f"NOT REACHABLE: {exc}", (
            f"The pointer lane is on but no dexter-server answers at {url}. Start one (on a Mac: "
            "dexter-server serve --host 127.0.0.1 --port 8770 --device mlx), fix FREEFALL_DEXTER_URL, "
            "or unset FREEFALL_POINTER."
        )
    line = f"{url} ok, {status}"
    if cleartext_remote(url):
        line += " (WARNING: ws:// to another host sends app frames unencrypted; use wss:// or an SSH tunnel)"
    return line + ". Frames flow only from a client with a target app.", None


LOCAL_STT_START = (
    "whisper-server --host 127.0.0.1 --port 8178 --inference-path /v1/audio/transcriptions -l auto -m <model.bin>"
)


def voice_check(cfg: Config, probe=None) -> tuple[str, str | None]:
    """(status line, fix or None) for speech-to-text. Sends no audio."""
    from .audio import local_speech
    from .audio.stt import LOCAL_VENDOR, language_name, probe_local

    vendor, _ = split_spec(cfg.stt)
    lang = f", language {language_name(cfg.stt_language)}" if cfg.stt_language else ", language auto"
    if vendor == "fake":
        return f"{cfg.stt} (scripted, no audio is sent anywhere){lang}", None
    if vendor == "off":
        # Not a problem to fix: typing works, and no audio goes anywhere.
        return (
            "off (your model runs on this computer; pick a speech model here with --stt parakeet:v3 "
            "or Settings > Voice, or set stt to choose a hosted one)",
            None,
        )
    if local_speech.is_local(cfg.stt):
        # Built-in on-device model: check the runtime and the weights, nothing is sent.
        issue = local_speech.problem(cfg.stt)
        status = "ready" if issue is None else "not ready"
        return f"{cfg.stt}, audio stays on this device: {status}{lang}", issue
    if vendor != LOCAL_VENDOR:
        where = "sent to " + (cfg.base_url(vendor) or vendor)
        key = _key_vendor(cfg.stt)
        missing = key is not None and cfg.api_key(key) is None
        line = f"{cfg.stt}, audio is {where}{lang}" + (" (key missing)" if missing else "")
        fix = None
        if missing:
            fix = (
                f"Voice uses {cfg.stt}, which needs {KEY_ENV_FOR.get(key, 'a ' + key + ' key')}. Set it, or keep "
                "the voice on this Mac with a local Whisper server: --stt whisper-local (README: Voice that stays on your Mac)."
            )
        return line, fix
    base = cfg.base_url_unchecked(LOCAL_VENDOR)
    status = asyncio.run((probe or probe_local)(base))
    line = f"{cfg.stt}, audio stays on this Mac: {status}{lang}"
    if status.startswith("answers"):
        return line, None
    if status.startswith("REFUSED"):
        return line, (
            f"The local speech-to-text URL is not on this Mac ({base}). Set "
            "FREEFALL_WHISPER_LOCAL_BASE_URL=http://127.0.0.1:8178/v1."
        )
    return line, (
        f"Voice is set to stay on this Mac, but no local Whisper server answers at {base}. "
        f"Start one (README: Voice that stays on your Mac): {LOCAL_STT_START}"
    )


def chatgpt_plan_check(cfg: Config, find=None, status=None) -> tuple[str, str | None]:
    """(status line, fix or None) for "Use my ChatGPT plan". Runs only
    `codex login status` and reports its category: never a token, never the
    CLI's own output, and Codex's credential files are never opened."""
    from .providers import chatgpt

    codex = (find or chatgpt.find_codex)(cfg)
    selected = split_spec(cfg.provider)[0] in ("chatgpt", "codex")
    if not codex:
        if chatgpt.ownership_issue():
            line = "Codex CLI lookup skipped (file ownership checks unavailable on this platform)"
            fix = "Freefall cannot verify Codex CLI file ownership. Choose another provider."
            return line, fix if selected else None
        return (
            "Codex CLI not found (optional: lets Freefall use your ChatGPT plan, provider chatgpt:)",
            chatgpt.INSTALL_HINT if selected else None,
        )
    state = (status or chatgpt.login_status)(codex)
    words = {
        "chatgpt": "signed in with ChatGPT",
        "api-key": "signed in with an API key (not a ChatGPT plan)",
        "signed-out": "not signed in",
        "unknown": "sign-in state unknown",
    }[state]
    line = f"Codex CLI at {codex}, {words}" + ("; selected" if selected else "; use it with --provider chatgpt:")
    fix = None
    if selected and state in ("signed-out", "unknown"):
        fix = f"The ChatGPT plan is selected but the Codex CLI is {words}. {chatgpt.SIGN_IN_HINT}"
    return line, fix


def agent_accounts_check(detect=None) -> list[str]:
    """`codex login status`, `claude auth status` and `agy login --status`, at
    once, each with a deadline; categories only, no credential file opened."""
    from . import accounts

    return accounts.summary((detect or accounts.detect)())


def _port_open(host: str, port: int) -> bool:
    import socket

    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def cmd_doctor(args) -> int:
    cfg = _config_from_args(args)
    print(f"freefall {__version__} doctor\n")
    print_report(f"Permissions of {_host_app()}, the app that runs this terminal (only for freefall run here):")
    perms = _perm_checks()
    for name, status, why in perms:
        print_report(why, first=f"  {name:<17} {status:<14} ", rest=" " * 32)
    app_lines, app_fixes, has_app = ([], [], False) if sys.platform != "darwin" else app_status.check()
    if app_lines:
        print()
        for line in app_lines:
            lead = line[: len(line) - len(line.lstrip())]
            print_report(line.lstrip(), first=lead, rest=lead + "    ")
    try:
        from .capture.displays import cursor_position, list_displays

        print("\nDisplays:")
        unit = "px" if sys.platform == "win32" else "pt"
        for d in list_displays():
            main = " main" if d.is_main else ""
            print(
                f"  id {d.display_id}{main}: origin ({d.x:.0f},{d.y:.0f}) {d.width_pt:.0f}x{d.height_pt:.0f} {unit} @{d.scale:g}x"
            )
        cx, cy = cursor_position()
        print(f"  cursor at ({cx:.0f},{cy:.0f})")
    except Exception as exc:
        print(f"\nDisplays: error {exc}")
    print()
    print_report("Provider keys (env var names only, values never printed):")
    for vendor in (
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "deepseek",
        "vercel",
        "openai-compatible",
        "typesafe",
        "deepgram",
    ):
        src = cfg.api_key_source(vendor)
        status = f"found in ${src}" if src else "missing (" + " | ".join(cfg.key_envs.get(vendor, [])) + ")"
        print_report(status, first=f"  {vendor:<18} ", rest=" " * 20)
    print("\nLocal OpenAI-compatible servers:")
    local = asyncio.run(_local_servers(cfg))
    for vendor, status in local:
        print_report(status, first=f"  {vendor:<18} ", rest=" " * 20)
    from .datadir import report as data_folder_report

    for line in data_folder_report(cfg.data_dir):
        if line.startswith("\n"):
            print()
        if line.startswith("  "):
            # A store row: its columns stay, its last words wrap under them.
            print_report(line.strip(), first="  ", rest="    ")
        else:
            print_report(line.strip(), rest="  ")
    print()
    print_report(f"Configured: provider={cfg.provider} decider={cfg.decider} stt={cfg.stt}", rest="  ")
    selection = (None, None) if sys.platform == "win32" else app_selection()
    for line in selected_key_report(cfg, *selection):
        print_report(line, rest="  ")
    brain_up = _port_open("127.0.0.1", 8765)
    if sys.platform == "win32":
        how = "start with freefall serve"
    else:
        how = "Freefall.app starts one by itself; by hand: freefall serve"
    print_report("Brain on 127.0.0.1:8765: " + ("running" if brain_up else f"not running ({how})"), rest="  ")
    failed_pings = []
    if args.ping:
        print("\nPing (tiny text requests, provider charges may apply):")
        specs = args.ping_spec or _ping_specs(cfg)
        for spec in specs:
            ok, message = asyncio.run(_ping(spec, cfg))
            print(f"  {spec:<40} {message}")
            if not ok:
                failed_pings.append(spec)
    point_line, point_fix = pointer_check(cfg)
    print_report(f"Pointer lane: {point_line}", rest="  ")
    voice_line, voice_fix = voice_check(cfg)
    print_report(f"Voice (speech-to-text): {voice_line}", rest="  ")
    plan_line, plan_fix = chatgpt_plan_check(cfg)
    print_report(f"ChatGPT plan: {plan_line}", rest="  ")
    print_report("Agent CLIs signed in on this Mac (their own status command only):")
    for line in agent_accounts_check():
        print_report(line, first="  ", rest="    ")
    keys = {v for v in KEY_ENV_FOR if cfg.api_key(v)}
    up = _local_up(local)
    if "signed in with ChatGPT" in plan_line:
        up.add("chatgpt")  # the user's ChatGPT plan is a usable model with no key
    fixes = app_fixes + doctor_fixes(perms, keys, up, cfg, _host_app(), selection, app_installed=has_app)
    if has_app:
        # Not fixes: turning these on helps only `freefall run` in this terminal, never Freefall.app.
        for fix in terminal_permission_fixes(perms, _host_app()):
            print(f"\nNote (only for freefall run in this terminal, Freefall.app does not need it): {fix}")
    if failed_pings:
        fixes.append(f"Check the ping results above for {', '.join(failed_pings)}. Verify the model name and access.")
    if point_fix:
        fixes.append(point_fix)
    if voice_fix:
        fixes.append(voice_fix)
    if plan_fix:
        fixes.append(plan_fix)
    for note in doctor_notes(cfg):
        print()
        print_report(f"Note: {note}", rest="  ")
    if not fixes:
        print("\n" + all_good_line(has_app, terminal_ready=not terminal_permission_fixes(perms, _host_app())))
    else:
        print(f"\nTo fix ({len(fixes)}):")
        for i, fix in enumerate(fixes, 1):
            print_report(fix, first=f"  {i}. ")
    return 0


# ------------------------------------------------------------------------- run
def watch_user_input(brain, executor, loop):
    """Connect the CLI input monitor to the brain. Returns the monitor's
    on_user_input hook: each event goes to brain.interrupt on the loop. A
    type line stops only on a takeover the brain did not ignore (not on the
    keys that answer a terminal confirmation, which the raw monitor count
    would include)."""
    executor.user_event_count = lambda: brain.takeovers

    def on_user_input(kind, keycode=None, at=None):
        # `at`: when the monitor saw the key (UserInputMonitor.handle), else
        # now, on the monitor's thread. The loop may be busy and handle it
        # much later (Brain._answers_prompt).
        loop.call_soon_threadsafe(brain.interrupt, f"user {kind}", keycode, time.monotonic() if at is None else at)

    return on_user_input


async def _run_async(args, cfg: Config) -> int:
    from .act.backend import make_input_backend
    from .act.executor import Executor
    from .brain import Brain, BrainConfig, Printer, timing_table
    from .capture.backends import make_backend
    from .capture.capturer import Capturer
    from .capture.displays import cursor_position, pick_display
    from .capture.gate import ChangeGate
    from .capture.ring import FrameRing
    from .clock import SessionClock
    from .decide import get_decider
    from .providers import get_provider
    from .providers._http import aclose_all
    from .safety import KillSwitch, SafetyGate, terminal_confirm
    from .tasks import TaskStore
    from .telemetry import Telemetry

    live = bool(args.live)
    clock = SessionClock()
    out = Printer(clock)
    tele = Telemetry(cfg.runs_dir, clock)
    mode = "LIVE" if live else "dry-run (nothing is injected)"
    out(f"freefall {__version__} | mode={mode} | session {tele.session_id}")

    provider = get_provider(cfg.provider, cfg)
    for note in cfg.kept_local:
        out(f"note: {note}")
    decider_spec = cfg.decider
    if not _vendor_has_key(cfg, decider_spec):
        out(f"decider {decider_spec}: key missing, using offline 'local' decider")
        decider_spec = "local"
    decider = get_decider(decider_spec, cfg)
    out(f"provider={provider.name} decider={getattr(decider, 'name', decider_spec)}")
    tele.event(
        "session",
        version=__version__,
        live=live,
        provider=provider.name,
        decider=decider_spec,
        config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}},
    )

    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        out(f"capture unavailable: {exc}")
        tele.close()
        return 2
    killswitch = KillSwitch()
    exec_backend = make_input_backend(live)
    executor = Executor(exec_backend, clock, killswitch, live=live)
    call_soon = asyncio.get_running_loop().call_soon_threadsafe

    def capture_lost() -> None:
        # Block new input immediately. Release held input on the planner
        # thread even if the model never sends another token.
        killswitch.trigger("screen capture failed")
        call_soon(executor.release_all)

    ring = FrameRing(cfg.ring_size)
    # Ajuste local: FREEFALL_ELEMENTS=1 (só Windows) liga a tabela de elementos da
    # janela da frente, lida pelo ajudante em Rust freefall-uia (act/uia_win.py).
    # O modelo passa a poder escrever `press #N`, `type #N "texto"` e `focus #N`.
    # Sem o ajudante, ou se ele não responder a tempo, tudo segue por coordenadas.
    from .act.uia_win import setup as _uia_setup

    uia_helper, uia_store = _uia_setup(ring=ring, display=display, log=None if args.quiet else out)
    executor.elements = uia_helper
    capturer = Capturer(
        backend,
        display,
        clock,
        ring,
        fps=cfg.fps,
        max_edge=cfg.max_edge,
        jpeg_quality=cfg.jpeg_quality,
        gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
        on_capture_lost=capture_lost,
    )
    unit = "px" if sys.platform == "win32" else "pt"
    out(
        f"capture: {backend.name} display {display.display_id} {display.width_pt:.0f}x{display.height_pt:.0f} {unit} "
        f"@{display.scale:g}x, <= {cfg.max_edge} px, {cfg.fps:g} fps max, change-gated"
    )
    capturer.start()

    gate = SafetyGate(
        decider,
        threshold=cfg.risk_threshold,
        timeout_s=cfg.risk_timeout_s,
        mode=cfg.risk_check,
        # Ajuste local: FREEFALL_VOICE_CONFIRM=1 com --voice pergunta pelo microfone.
        confirm=(
            (lambda cmd, verdict: _voice_confirm(cmd, verdict, out))
            if os.environ.get("FREEFALL_VOICE_CONFIRM") == "1" and (args.voice or args.voice_file)
            else terminal_confirm
        ),
        live=live,
        confirmations=cfg.confirmations and not getattr(args, "no_confirm", False),
        fast_path=cfg.risk_fast_path,
    )
    tasks = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
    from .act.ax import element_chain
    from .act.focus import make_front_app

    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=executor,
        gate=gate,
        clock=clock,
        telemetry=tele,
        tasks=tasks,
        killswitch=killswitch,
        printer=out,
        cursor=cursor_position,
        ax_chain=None if sys.platform == "win32" else element_chain,
        elements=uia_store,  # Ajuste local: tabela de elementos do freefall-uia (None = só coordenadas)
        # Keyboard lines after a terminal confirmation go back to the target
        # app first (issue #236). Live only: dry-run never asks.
        front_app=make_front_app() if live else None,
        config=BrainConfig(
            max_turns=cfg.turns_for("drive" if live else "dry-run"),
            max_seconds=cfg.max_seconds,
            max_tokens=cfg.max_tokens,
            frames_per_turn=cfg.frames_per_turn,
            app_response_timeout_s=cfg.app_response_timeout_s,
            coordinate_space=cfg.coordinate_space,
            language=cfg.stt_language,
            dry_run=not live,
            show_events=not args.quiet,
            # Ajuste local: FREEFALL_TRUST_DONE=1 aceita o "terminei" do planejador
            # sem a segunda opinião do decisor. O decisor, olhando uma imagem
            # reduzida dos dois monitores, discordava e fazia o modelo repetir a
            # ação (ex.: abrir o Orca duas vezes) e gastar 4 a 8 s a mais.
            verify_done=os.environ.get("FREEFALL_TRUST_DONE") != "1",
            # Ajuste local: FREEFALL_REPLAN_CHECK=off desliga a conferência "a tela
            # mudou sozinha?" durante o planejamento. Com os dois monitores na
            # imagem, qualquer coisa que se mexe (página carregando, o próprio
            # terminal) cancelava o turno em andamento e custava 3 a 4 s.
            replan_check=False if os.environ.get("FREEFALL_REPLAN_CHECK", "").lower() == "off" else None,
        ),
    )

    monitor = None
    acting_now = {"on": not (args.voice or args.voice_file)}  # Ajuste local: só conta entrada do usuário com tarefa rodando
    if not args.no_tap:
        from .act.interrupt import UserInputMonitor

        loop = asyncio.get_running_loop()
        raw_user_input = watch_user_input(brain, executor, loop)

        def on_user_input(*a, **k):
            # Ajuste local: enquanto o microfone só espera o pedido, mexer no
            # mouse não é "tomar o controle" de nada. Antes, cada movimento
            # virava um evento no registro e o primeiro turno começava com
            # "The user interrupted" (e esperava 1,5 s de mouse parado).
            if acting_now["on"]:
                raw_user_input(*a, **k)

        monitor = UserInputMonitor(
            killswitch,
            on_user_input=on_user_input if live else None,
            on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
        ).start()
        brain.user_idle = monitor.idle_for
        if monitor.error:
            out(f"warning: {monitor.error}; Esc x2 and user-input interruption are OFF")
            if live:
                out("refusing --live without the input monitor")
                monitor.stop()
                tasks.close()
                tele.close()
                await aclose_all()
                capturer.stop()
                return 2
        else:
            out(
                "input tap on: Esc twice within 1 s stops everything"
                + ("; your input pauses the agent" if live else "")
            )

    task_text = args.text
    voice_task = None
    result = None
    drop_log = False  # Ajuste local: fala ignorada não deixa um registro vazio em runs/
    instant_cmd = None  # Ajuste local: comando instantâneo em português (instant_pt.py), sem modelo
    try:
        if args.voice or args.voice_file:
            from .audio.voice import TranscriptionFailed, VoiceDecisionFailed

            try:
                listen = _voice_next if _persistent_voice(args) else _voice_start  # Ajuste local
                task_text = await listen(args, cfg, decider, brain, out)
            except TranscriptionFailed as exc:
                out(
                    f"speech-to-text failed: {exc}; check the speech-to-text service, its key and the network. Nothing to do"
                )
                return 3
            except VoiceDecisionFailed:
                out(
                    "voice decision failed. Speech was transcribed, but the model could not tell "
                    "whether you were addressing Freefall. Check --decider and try again."
                )
                return 3
            except Exception as exc:
                out(f"voice input unavailable: {exc}")
                return 2
            if task_text is None:
                out("no utterance addressed to the agent; nothing to do")
                return 1
            voice_task = brain._voice_task  # type: ignore[attr-defined]
            # Ajuste local: uma frase curta de encerramento termina o modo contínuo
            # (freefall-continuo.ps1 para quando o código de saída é 10).
            found = False
            if _wake_word():
                found, rest = _split_wake(task_text)
                if not found and not _wake_armed():
                    out(f"voice: {task_text!r} -> ignorado (não começa com '{_wake_word().title()}')")
                    drop_log = True
                    return 11
                was_awake = _wake_armed()
                _WAKE["armed_at"] = time.monotonic()  # o nome, ou um pedido acordado, renova o prazo
                if found and not rest:
                    _beep(988, 120)
                    out(f"voice: {_wake_word().title()} -> estou ouvindo, pode falar os pedidos")
                    drop_log = True
                    return 11
                if found and not was_awake:
                    out(f"voice: {_wake_word().title()} acordado; os próximos pedidos não precisam do nome")
                task_text = rest if found else task_text
                _beep(660, 100)
                if _is_sleep_phrase(task_text):
                    _WAKE["armed_at"] = _ASLEEP
                    out(f"voice: {task_text!r} -> dormindo; diga '{_wake_word().title()}' para acordar")
                    drop_log = True
                    return 11
            # Ajuste local: comandos instantâneos em português (FREEFALL_INSTANT_PT=1).
            # Reconhecido ANTES do filtro de frase incompleta: "volta", "cola" e
            # "nova aba" têm uma ou duas palavras e seriam descartados por ele.
            # Só reconhece (função pura + leitura da janela da frente); nada é enviado aqui.
            if os.environ.get("FREEFALL_INSTANT_PT") == "1":
                from . import instant_pt

                if instant_pt.enabled():
                    instant_cmd = instant_pt.detect(task_text)
            # Quem disse o nome nesta fala fez um pedido: o filtro vale só para falas sem o nome.
            if _persistent_voice(args) and instant_cmd is None and not found and _is_fragment(task_text):
                out(f"voice: {task_text!r} -> frase incompleta, ignorada")
                drop_log = True
                return 11
            if _is_cancel_phrase(task_text):
                out(f"voice: {task_text!r} -> nenhuma tarefa em andamento para parar")
                drop_log = True
                return 11
            # Com palavra de ativação, "tchau"/"sair"/"desligar" só encerram junto do
            # nome ("tchau Jarvis"); sem o nome, só "encerrar".
            if _is_stop_phrase(task_text, named=found if _wake_word() else None):
                out(f"voice: {task_text!r} -> encerrando o {os.environ.get('FREEFALL_ASSISTANT_NAME', 'Freefall')}")
                return 10
        if not task_text:
            out("nothing to do: pass --text or --voice/--voice-file")
            return 2
        # The database outlives this process. A new request owns its notes,
        # even if a previous command left an unfinished task active.
        if os.environ.get("FREEFALL_CONTINUOUS") == "1":
            # Ajuste local: no modo contínuo cada pedido falado é uma tarefa nova.
            # As que sobraram de pedidos antigos (interrompidos, sem "done")
            # ficavam "queued" para sempre e entravam em todo prompt.
            closed = _close_stale_tasks(tasks)
            if closed:
                out(f"tasks: {closed} tarefa(s) antiga(s) fechada(s)")
        request = tasks.add(task_text, activate=True)
        brain.note_task_id = request.id
        if os.environ.get("FREEFALL_CONTINUOUS") == "1":
            # Ajuste local: os pedidos dos últimos 3 min vão junto como contexto
            # ("User said"), para "ela", "essa aba" e "mas deixa..." fazerem sentido.
            now = time.monotonic()
            _RECENT[:] = [(t, x) for t, x in _RECENT if now - t < 180][-3:]
            brain.transcript[:] = [x for _, x in _RECENT] + [task_text]
            _RECENT.append((now, task_text))
        out(f"task: {task_text}")
        acting_now["on"] = True
        _CONFIRM["multiline_ok"] = False
        brain.interrupted.clear()
        if instant_cmd is not None:
            # Ajuste local: executa pelo mesmo portão de segurança e executor do
            # brain, sem chamar o modelo. None = não deu para planejar e nada foi
            # enviado; só nesse caso o pedido segue para o modelo.
            from . import instant_pt

            result = await instant_pt.try_instant(brain, instant_cmd, task_text, out)
        if result is None:
            # Ajuste local: um pedido ao modelo no meio faz "de novo" / "mais" não repetirem a rolagem.
            if os.environ.get("FREEFALL_INSTANT_PT") == "1":
                from . import instant_pt

                instant_pt.forget_scroll()
            result = await brain.run(task_text)
        _announce(result, task_text)  # Ajuste local: fala a pergunta ou o aviso
    except KeyboardInterrupt:
        killswitch.trigger("Ctrl+C")
        raise
    else:
        # The planner can activate another task or finish this one explicitly.
        if result.status == "done" and (record := tasks.get(request.id)) and record.status != "done":
            tasks.done(request.id)
    finally:
        executor.release_all()
        capturer.stop()
        if monitor:
            monitor.stop()
        if voice_task:
            voice_task.cancel()
        _CONFIRM["future"] = None
        if _persistent_voice(args):
            # Ajuste local: o microfone e as conexões com a API continuam abertos
            # para o próximo pedido (_continuous fecha tudo no fim). O que for
            # falado a partir daqui vai para a fila.
            _voice_unbind()
        else:
            await aclose_all()
            # Ajuste local: run avulso: fecha o ajudante de elementos. No modo contínuo
            # ele fica aberto para o próximo pedido (_continuous fecha no fim).
            from .act.uia_win import close_shared as _uia_close

            _uia_close()
        if result is None:
            # Ajuste local: as saídas antecipadas ("Jarvis" sozinho, "dormir",
            # "encerrar", falha de voz) pulavam o fechamento lá embaixo.
            tasks.close()
            tele.close()
            if drop_log and tele.path is not None:
                try:
                    Path(tele.path).unlink()
                except OSError:
                    pass

    if result.status == "unverified":
        out(
            f"result: unverified after {result.turns} turn(s), {result.commands} command(s); "
            f"model claimed: {result.summary}"
        )
        out(f"  why: {result.error}")
    else:
        out(
            f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
            + (f": {result.summary}" if result.summary else "")
            + (f" [{result.error}]" if result.error else "")
        )
    print(
        "\nPer-action clocks (ms): obs=observation net=transport inf=inference line=writing the line "
        "disp=dispatch app=app response fb=feedback"
    )
    print(timing_table(result.timings))
    cs = capturer.stats
    print(
        f"\ncapture: {cs['grabs']} grabs, {cs['kept']} kept by change gate, last grab {cs['grab_ms']} ms, "
        f"encode {cs['encode_ms']} ms" + (f", errors {cs['errors']} ({capturer.last_error})" if cs["errors"] else "")
    )
    print(f"log: {tele.path}")
    tele.close()
    tasks.close()
    ok = {"done", "asked", "max_turns"} | ({"unverified"} if not live else set())  # dry-run cannot verify
    if _persistent_voice(args):
        ok.add("stopped")  # Ajuste local: parado pela pessoa ("para", Esc duas vezes) não é falha
    return 0 if result.status in ok else 1


# Ajuste local (modo conversa): depois de dizer "Jarvis", ele fica "acordado" e
# aceita pedidos sem o nome até FREEFALL_WAKE_AWAKE_S segundos (padrão 180) sem
# nenhum pedido; cada pedido renova o prazo. Acordado, o decisor ainda confere se
# a fala era para ele (conversa com outra pessoa não vira comando).
_ASLEEP = float("-inf")  # time.monotonic() conta desde o boot: 0.0 valeria como "acordado" nos 3 primeiros minutos
_WAKE = {"armed_at": _ASLEEP}


def _wake_armed() -> bool:
    try:
        window = float(os.environ.get("FREEFALL_WAKE_AWAKE_S", "180"))
    except ValueError:
        window = 180.0
    return time.monotonic() - _WAKE["armed_at"] < window


def _wake_word() -> str:
    """Ajuste local: FREEFALL_WAKE_WORD (ex.: "jarvis"); vazio desliga a ativação por nome."""
    return os.environ.get("FREEFALL_WAKE_WORD", "").strip().lower()


def _plain_words(text: str) -> list[str]:
    import unicodedata

    plain = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return "".join(c if c.isalnum() else " " for c in plain).split()


def _is_wake(word: str) -> bool:
    """A palavra (já sem acentos, minúscula) é o nome? Tolera "javis", "jarves"."""
    import difflib

    wake = _wake_word()
    return bool(wake) and difflib.SequenceMatcher(None, word, wake).ratio() >= 0.8


def _split_wake(text: str) -> tuple[bool, str]:
    """(achou a palavra de ativação nas 3 primeiras palavras, o pedido depois dela).
    Tolera pequenas diferenças de transcrição ("Jarves", "Javis")."""
    import re

    wake = _wake_word()
    if not wake:
        return True, text
    words = _plain_words(text)
    for i, w in enumerate(words[:3]):
        if _is_wake(w):
            # Corta o texto original logo depois da palavra de ativação.
            spans = list(re.finditer(r"\w+", text))
            rest = text[spans[i].end():] if i < len(spans) else ""
            return True, rest.lstrip(" ,.!?;:-").strip()
    return False, text


_SLEEP_WORDS = {"dormir", "dorme", "descansa", "descansar"}


def _wake_gate(text: str) -> int:
    """0: ignora (dormindo, sem o nome); 1: acordado, o decisor confere se a fala
    era para ele; 2: disse o nome, ou "dormir"/"encerrar" acordado (vale direto)."""
    if _heard_own_voice():
        return 0  # o microfone captou a fala do próprio assistente (inclusive a pergunta "Confirma?")
    if _CONFIRM["future"] is not None and _confirm_answer(text) is not None and _answer_in_time():
        return 2  # resposta a um "confirma?" em aberto: vale sem o nome e sem o decisor
    if _VOICE.get("collecting"):
        return 2  # resto de uma frase que já começou com o nome (dita com pausa)
    if _split_wake(text)[0]:
        return 2
    if not _wake_armed():
        return 0
    if _is_stop_phrase(text) or _is_sleep_phrase(text) or _is_cancel_phrase(text):
        return 2
    return 1


def _is_sleep_phrase(text: str) -> bool:
    """"dormir", "pode dormir", "descansa agora": só o verbo, sem complemento
    ("dorme bem" dito a outra pessoa não põe o assistente para dormir)."""
    words = [w for w in _plain_words(text) if w not in _STOP_FILLERS and not _is_wake(w)]
    return len(words) == 1 and words[0] in _SLEEP_WORDS


# Ajuste local (confirmação por voz): quando a trava de segurança pede
# confirmação (apagar, enviar, fechar janela), o assistente apita e espera
# "confirma" ou "cancela" pelo microfone, em vez de uma tecla no terminal.
_CONFIRM: dict = {"future": None, "multiline_ok": False, "asked_at": 0.0}
# O que ele pergunta em voz alta, pelo motivo da trava (começo do texto em inglês).
_CONFIRM_QUESTIONS = (
    ("multiline text", "Vou digitar um texto com várias linhas. Confirma?"),
    ("deletes", "Isso apaga. Confirma?"),
    ("sends", "Isso envia. Confirma?"),
    ("quits or closes", "Vou fechar a janela. Confirma?"),
    ("closes", "Vou fechar a janela. Confirma?"),
    ("opens Run or locks", "Atalho do sistema. Confirma?"),
    # Piso de nome (FREEFALL_ELEMENT_NAME_CHECK=1): o motivo vem como 'target is button "Excluir"'
    # para press #N, clique por coordenadas e Enter/Espaço no botão com foco.
    ("target is", "Esse botão faz uma ação que pode não ter volta. Confirma?"),
)
_YES_WORDS = {"confirma", "confirmo", "confirmar", "confirmado", "sim", "pode", "autorizo", "autorizado"}
_NO_WORDS = {"cancela", "cancelar", "cancele", "cancelado", "nao", "negativo", "para", "pare", "parar"}
_YES_FILLERS = {"por", "favor", "ja", "entao", "ok", "isso", "e", "claro", "ser"}


def _confirm_answer(text: str) -> bool | None:
    """True: confirmou; False: cancelou; None: a fala não é uma resposta.
    Só frases curtas contam. Um "não" em qualquer lugar cancela. Para confirmar,
    a frase inteira tem de ser um sim ("confirma", "sim, pode", "pode confirmar
    por favor"): "pode abrir o Excel" ou a própria pergunta ("Isso apaga.
    Confirma?") não confirmam nada."""
    plain = [w for w in _plain_words(text) if not _is_wake(w)]
    if not plain or len(plain) > 4:
        return None
    if any(w in _NO_WORDS for w in plain):
        return False
    if any(w in _YES_WORDS for w in plain) and all(w in _YES_WORDS or w in _YES_FILLERS for w in plain):
        return True
    return None


def _answer_in_time() -> bool:
    """A fala captada começou DEPOIS de a pergunta ser feita e de ele terminar de
    falá-la? Uma frase que a pessoa já vinha dizendo ("pode abrir o Excel") ou
    dita por cima da pergunta não é resposta: precisa repetir."""
    pipe = _VOICE["pipe"]
    if pipe is None:
        return True
    if _TTS["end"] == float("inf"):
        return False  # ele ainda está falando a pergunta
    return pipe.utt_start >= max(_CONFIRM.get("asked_at", 0.0), _TTS["end"])


def _voice_answer(text: str) -> bool:
    """Chamado com cada fala final. True quando ela respondeu a uma confirmação
    em aberto (e então não vira parte da tarefa)."""
    fut = _CONFIRM["future"]
    if fut is None or fut.done():
        return False
    if _heard_own_voice() or not _answer_in_time():
        return False
    answer = _confirm_answer(text)
    if answer is None:
        return False
    fut.set_result(answer)
    return True


async def _voice_confirm(cmd, verdict, out=print) -> bool:
    """Substitui o terminal_confirm no modo de voz: pergunta, apita e espera a
    resposta falada. Sem resposta em FREEFALL_VOICE_CONFIRM_S (padrão 20 s): não."""
    from .safety.gate import describe_command

    try:
        wait_s = float(os.environ.get("FREEFALL_VOICE_CONFIRM_S", "20"))
    except ValueError:
        wait_s = 20.0
    reason = str(verdict.reason)
    multiline = reason.startswith("multiline text")
    app = None
    if multiline:
        # Vale de novo só na MESMA janela em que foi confirmado: num chat, cada
        # quebra de linha é um Enter que envia a mensagem.
        try:
            from .instant_pt import foreground_window

            app = foreground_window()[0]
        except Exception:
            app = None
        if app and _CONFIRM.get("multiline_ok") == app:
            out(f"várias linhas: já confirmado nesta janela ({app})")
            return True
    question = next((q for key, q in _CONFIRM_QUESTIONS if reason.startswith(key)), "Confirma essa ação?")
    fut = asyncio.get_running_loop().create_future()
    _CONFIRM["future"], _CONFIRM["asked_at"] = fut, time.monotonic()
    out(f"CONFIRMA? {describe_command(cmd)[:160]} ({reason}). Diga 'confirma' ou 'cancela'.")
    _beep(1320, 250)
    _speak(question)
    try:
        async with asyncio.timeout(wait_s):
            ok = bool(await fut)
    except Exception:
        ok = False
    finally:
        _CONFIRM["future"] = None
    if ok and multiline:
        _CONFIRM["multiline_ok"] = app or False
    out("confirmado por voz" if ok else "não confirmado: a ação não foi feita")
    _beep(660 if ok else 330, 120)
    return ok


# Ajuste local (voz de resposta): as perguntas do assistente ("Qual perfil devo
# usar?") só apareciam escritas no terminal. Com FREEFALL_SPEAK=ask ele as fala
# com a voz do Windows; com "all" fala também o resumo de cada tarefa concluída.
# A voz roda num PowerShell auxiliar que fica aberto (System.Speech), então não
# há espera para carregar a cada fala.
_TTS: dict = {"proc": None, "start": 0.0, "end": 0.0, "pending": 0}
_TTS_SCRIPT = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'pt-BR' } | Select-Object -First 1
if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }
$s.Rate = 2
while ($null -ne ($l = [Console]::In.ReadLine())) {
  try { $s.Speak([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($l))) } catch {}
  [Console]::Out.WriteLine('ok')
}
"""


def _speak_mode() -> str:
    mode = os.environ.get("FREEFALL_SPEAK", "").strip().lower()
    return mode if mode in ("ask", "all") and sys.platform == "win32" else ""


_TTS_LOCK = __import__("threading").Lock()


def _tts_begin() -> None:
    """Mais uma frase a falar: abre a janela "ele está falando"."""
    with _TTS_LOCK:
        if _TTS["pending"] == 0:
            _TTS["start"] = time.monotonic()
        _TTS["pending"] += 1
        _TTS["end"] = float("inf")
        _TTS["busy_since"] = time.monotonic()


def _tts_done(count: int = 1, everything: bool = False) -> None:
    """Uma frase terminou (ou falhou): fecha a janela quando não sobra nenhuma."""
    with _TTS_LOCK:
        _TTS["pending"] = 0 if everything else max(0, _TTS["pending"] - count)
        if _TTS["pending"] == 0:
            _TTS["end"] = time.monotonic()


def _tts_proc():
    """O PowerShell auxiliar da voz, iniciado na primeira vez."""
    import subprocess
    import threading

    proc = _TTS["proc"]
    if proc is not None and proc.poll() is None:
        return proc
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _TTS_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _TTS["proc"] = proc
    owed = proc._jarvis_owed = [0]  # frases enviadas a ESTE processo e ainda não faladas

    def finished() -> None:
        # Uma linha "ok" por fala terminada.
        for _ in proc.stdout:
            owed[0] = max(0, owed[0] - 1)
            _tts_done()
        # O processo acabou: o que ele ainda devia não será falado.
        left, owed[0] = owed[0], 0
        if left:
            _tts_done(left)

    threading.Thread(target=finished, daemon=True).start()
    return proc


# Ajuste local (voz neural): FREEFALL_VOICE=edge:pt-BR-AntonioNeural usa as vozes
# neurais da Microsoft pelo pacote edge-tts (grátis, sem chave; o TEXTO falado vai
# para os servidores da Microsoft). Vazio, ou se a internet falhar, vale a voz do
# próprio Windows (_speak_sapi). As frases curtas e repetidas ("Jarvis pronto.",
# "Confirma?") ficam guardadas em ~/.freefall/tts-cache e tocam sem esperar a rede.
_EDGE: dict = {"queue": None, "thread": None, "stop": False}
_EDGE_RATE = "+8%"


def _edge_voice() -> str:
    spec = os.environ.get("FREEFALL_VOICE", "").strip()
    return spec.split(":", 1)[1].strip() if spec.lower().startswith("edge:") else ""


def _edge_cache_path(text: str, voice: str) -> Path:
    import hashlib

    key = hashlib.sha1(f"{voice}|{_EDGE_RATE}|{text}".encode("utf-8")).hexdigest()[:20]
    return Path.home() / ".freefall" / "tts-cache" / f"{key}.mp3"


def _edge_synth(text: str, voice: str) -> bytes:
    """O áudio da frase (PCM 16 bits, 24 kHz, mono): do cache, ou pedido agora ao
    serviço. Frases curtas ficam guardadas em MP3 para a próxima vez."""
    import edge_tts
    import miniaudio

    cached = _edge_cache_path(text, voice)
    if cached.is_file() and cached.stat().st_size > 0:
        mp3 = cached.read_bytes()
    else:

        async def fetch() -> bytes:
            buf = bytearray()
            async with asyncio.timeout(15):
                async for chunk in edge_tts.Communicate(text, voice, rate=_EDGE_RATE).stream():
                    if chunk["type"] == "audio":
                        buf += chunk["data"]
            return bytes(buf)

        mp3 = asyncio.run(fetch())
        if not mp3:
            raise RuntimeError("empty audio")
        if len(text) <= 80:
            try:  # o cache é um extra: se não der para gravar, a frase toca do mesmo jeito
                import threading

                cached.parent.mkdir(parents=True, exist_ok=True)
                part = cached.with_suffix(f".{os.getpid()}.{threading.get_ident()}.part")
                part.write_bytes(mp3)
                part.replace(cached)
            except OSError:
                pass
    decoded = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=_EDGE_HZ)
    return decoded.samples.tobytes()


_EDGE_HZ = 24000


def _play_pcm(pcm: bytes) -> None:
    """Toca até o fim, ou até _EDGE["stop"] (a pessoa falou por cima, ou o assistente fechou)."""
    import numpy as np
    import sounddevice as sd

    sd.play(np.frombuffer(pcm, dtype=np.int16), _EDGE_HZ)
    try:
        # A duração é conhecida: esperar por ela (mais a latência da placa de som) é
        # mais preciso do que perguntar ao dispositivo se ainda está tocando.
        deadline = time.monotonic() + len(pcm) / 2 / _EDGE_HZ + 0.12
        while time.monotonic() < deadline and not _EDGE["stop"]:
            time.sleep(0.03)
    finally:
        sd.stop()


def _sentences(text: str) -> list[str]:
    """Frase por frase: a primeira começa a tocar enquanto as outras ainda são pedidas."""
    import re

    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    merged: list[str] = []
    for part in parts:
        if merged and len(merged[-1]) < 25:
            merged[-1] = f"{merged[-1]} {part}"  # pedaços muito curtos soam picados
        else:
            merged.append(part)
    return merged or [text]


def _edge_say(text: str, voice: str, pool) -> None:
    jobs = [pool.submit(_edge_synth, part, voice) for part in _sentences(text)]
    for job in jobs:
        pcm = job.result()  # uma falha aqui cai na voz do Windows (em _edge_worker)
        if _EDGE["stop"]:
            return
        _play_pcm(pcm)


def _edge_worker() -> None:
    from concurrent.futures import ThreadPoolExecutor

    voice = _edge_voice()
    q = _EDGE["queue"]
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="jarvis-tts") as pool:
        while True:
            text = q.get()
            if text is None:
                return
            try:
                _edge_say(text, voice, pool)
            except Exception:
                _speak_sapi(text, counted=True)  # sem internet: a voz do Windows fala esta frase
                continue
            _tts_done()


def _edge_start() -> None:
    import queue
    import threading

    if _EDGE["thread"] is None or not _EDGE["thread"].is_alive():
        _EDGE["queue"], _EDGE["stop"] = queue.Queue(), False
        _EDGE["thread"] = threading.Thread(target=_edge_worker, name="jarvis-voice", daemon=True)
        _EDGE["thread"].start()


def _speak_prepare() -> None:
    """Na abertura: liga a voz e já deixa guardadas as frases fixas (sem tocar)."""
    if not _speak_mode():
        return
    voice = _edge_voice()
    if not voice:
        _tts_proc()
        return
    _edge_start()
    name = os.environ.get("FREEFALL_ASSISTANT_NAME", "Freefall")
    fixed = [f"{name} pronto.", "Parei.", "Não consegui concluir o pedido.", "Pronto.", "Confirma essa ação?"]
    for phrase in fixed + [q for _, q in _CONFIRM_QUESTIONS]:
        try:
            _edge_synth(phrase, voice)
        except Exception:
            return  # sem internet agora: a voz do Windows cobre


def _speak(text: str) -> None:
    """Fala o texto sem esperar terminar. Nunca derruba a tarefa: sem voz, só não fala."""
    text = " ".join(str(text or "").split())[:300]
    if not text or not _speak_mode():
        return
    if not _edge_voice():
        _speak_sapi(text)
        return
    try:
        _edge_start()
        _tts_begin()  # falando até a fila esvaziar
        _EDGE["stop"] = False
        _EDGE["queue"].put(text)
    except Exception:
        _tts_done(everything=True)


def _speak_sapi(text: str, counted: bool = False) -> None:
    """A voz do próprio Windows (System.Speech). `counted`: a frase já foi contada em _TTS."""
    import base64

    try:
        proc = _tts_proc()
        if not counted:
            _tts_begin()  # falando até o "ok" chegar
        owed = getattr(proc, "_jarvis_owed", None)
        if owed is not None:
            owed[0] += 1
        proc.stdin.write(base64.b64encode(text.encode("utf-8")).decode("ascii") + "\n")
        proc.stdin.flush()
    except Exception:
        _tts_done(everything=True)


def _tts_stop() -> None:
    if _EDGE["thread"] is not None and _EDGE["queue"] is not None:
        _EDGE["queue"].put(None)  # termina de falar o que já está na fila e sai
        _EDGE["thread"] = None
    proc, _TTS["proc"] = _TTS["proc"], None
    if proc is not None and proc.poll() is None:
        try:
            proc.stdin.close()  # termina de falar o que já recebeu e sai
        except Exception:
            pass


def _heard_own_voice() -> bool:
    """A fala que o microfone acabou de captar começou enquanto o assistente
    falava? Então é o alto-falante, não a pessoa. Uma fala que a pessoa começou
    antes de o assistente abrir a boca continua valendo."""
    pipe = _VOICE["pipe"]
    if pipe is None or not _TTS["end"]:
        return False
    if _TTS["end"] == float("inf") and time.monotonic() - _TTS.get("busy_since", 0.0) > 45:
        # Rede de segurança: nenhuma fala dura isso (o texto é cortado em 300
        # letras). Um "terminei" que nunca chegou não pode calar o microfone para sempre.
        _tts_done(everything=True)
    return _TTS["start"] - 0.2 <= pipe.utt_start <= _TTS["end"] + 0.15


def _announce(result, task_text: str) -> None:
    """Depois de cada tarefa: fala a pergunta que o modelo fez, ou avisa que não deu."""
    if result.status == "asked" and _RECENT:
        # A resposta da pessoa chega como um pedido novo: ele precisa saber o que perguntou.
        _RECENT[-1] = (time.monotonic(), f'{task_text} (you asked the user: "{result.summary}")')
    mode = _speak_mode()
    if not mode:
        return
    if result.status == "asked":
        _speak(result.summary)
    elif result.status == "done":
        summary = result.summary or ""
        if mode == "all":
            _speak("Pronto." if not summary or summary.startswith("verified complete") else summary)
        else:
            _beep(880, 80)
    elif result.status == "stopped":
        _speak("Parei.")
    else:
        _speak("Não consegui concluir o pedido.")


def _close_stale_tasks(tasks) -> int:
    """Marca como feitas as tarefas que ficaram abertas de pedidos anteriores."""
    stale = [t for status in ("active", "queued") for t in tasks.list(status)]
    for t in stale:
        tasks.done(t.id)
    return len(stale)


def _beep(freq: int = 880, ms: int = 150) -> None:
    if sys.platform == "win32":
        import threading
        import winsound

        threading.Thread(target=winsound.Beep, args=(freq, ms), daemon=True).start()


# "ja": o reconhecedor de voz às vezes escreve "Já" no lugar de "Jarvis" ("Já encerrar.").
_STOP_FILLERS = {"freefall", "free", "fall", "jarvis", "pode", "por", "favor", "agora", "ok", "tudo", "ja"}
# Sem o nome na mesma frase, só "encerrar" fecha o assistente.
_STOP_ALWAYS = {"encerrar", "encerra", "encerre", "encerrando"}
# Com o nome ("Jarvis, para", "tchau Jarvis"), ou sem palavra de ativação configurada.
_STOP_NAMED = _STOP_ALWAYS | {"sair", "sai", "tchau", "desligar", "desliga", "desligue", "fim"}
# "para", "cancela", "Jarvis, para o que está fazendo": interrompem só a tarefa
# em andamento; o assistente continua aberto, ouvindo.
_CANCEL_WORDS = {"para", "pare", "parar", "cancela", "cancele", "cancelar", "interrompe", "interrompa", "chega"}
_CANCEL_TAIL = {"o", "que", "esta", "estava", "fazendo", "isso", "tudo", "ai", "a", "tarefa", "de", "fazer", "com"}


def _is_cancel_phrase(text: str) -> bool:
    words = [w for w in _plain_words(text) if w not in _STOP_FILLERS and not _is_wake(w)]
    return bool(words) and len(words) <= 6 and words[0] in _CANCEL_WORDS and all(
        w in _CANCEL_TAIL or w in _CANCEL_WORDS for w in words[1:]
    )


def _is_stop_phrase(text: str, named: bool | None = None) -> bool:
    """Ajuste local: "encerrar", "pode encerrar", "Jarvis, para", "tchau Jarvis".
    Vale só quando, tirando o nome e palavras de cortesia, sobra UMA palavra
    (ou a mesma repetida): "para amanhã", "é para hoje", "chega mais" e
    "encerre o processo no sistema" não fecham o assistente. `named`: o nome foi
    dito nesta fala (None: procura no texto)."""
    words = _plain_words(text)
    if _wake_word():
        kept = [w for w in words if not _is_wake(w)]
        if named is None:
            named = len(kept) != len(words)
        words = kept
    else:
        named = True  # sem palavra de ativação o decisor já conferiu que a fala era para o assistente
    words = [w for w in words if w not in _STOP_FILLERS]
    if not words or len(set(words)) != 1 or len(words) > 2:
        return False
    return words[0] in (_STOP_NAMED if named else _STOP_ALWAYS)


# Ajuste local (microfone sempre aberto + fila): no modo contínuo o microfone, o
# detector de fala e o modelo de voz ficam ligados do começo ao fim, em vez de
# serem desmontados e remontados a cada pedido. O que for falado enquanto uma
# tarefa roda entra em _QUEUE e é executado em seguida, na ordem.
_VOICE: dict = {"worker": None, "pipe": None, "first": None, "on_intent": None, "on_final": None, "partial_pending": None}
_QUEUE: list[str] = []
_RECENT: list[tuple[float, str]] = []  # (quando, pedido): contexto para os pedidos seguintes


def _pause_for(text: str) -> float:
    """Silêncio que encerra um pedido: 1 s depois de uma frase com ponto final,
    2 s quando ela parou no meio ("abre o PowerShell que já"). O detector de fala
    fecha cada trecho com 0,5 s de pausa; sem isto, cada trecho virava um pedido."""
    try:
        base = float(os.environ.get("FREEFALL_JOIN_PAUSE_S", "1.0"))
    except ValueError:
        base = 1.0
    return base if text.rstrip().endswith((".", "?", "!")) else 2 * base


def _silence_s() -> float | None:
    """Há quanto tempo a pessoa está calada (None: falando agora)."""
    pipe = _VOICE["pipe"]
    if pipe is None:
        return 60.0
    if pipe.speaking or getattr(pipe, "finalizing", False):
        return None  # falando, ou a fala acabou de terminar e ainda está sendo transcrita
    return time.monotonic() - pipe.utt_end + 0.5  # o detector só fecha depois de 0,5 s de silêncio


def _queue_add(text: str) -> None:
    """Põe a fala na fila; se ela veio logo depois da anterior (mesma frase,
    dita com pausa), junta as duas num pedido só."""
    pipe = _VOICE["pipe"]
    last = _VOICE.get("queued_end")
    if _QUEUE and pipe is not None and last is not None and pipe.utt_start - last + 0.5 < _pause_for(_QUEUE[-1]):
        _QUEUE[-1] = f"{_QUEUE[-1]} {text}"
    else:
        _QUEUE.append(text)
    _VOICE["queued_end"] = pipe.utt_end if pipe is not None else None


def _take_pending(final: str) -> str | None:
    """Um pedido pode começar pela prévia da fala (antes de a pessoa terminar a
    frase); a frase completa chega depois e NÃO é um pedido novo, mesmo que o
    pedido já tenha terminado. Devolve a prévia quando `final` é a continuação
    dela (mesmo começo, até 15 s depois) e a esquece; senão None."""
    import difflib

    pend, _VOICE["partial_pending"] = _VOICE["partial_pending"], None
    if pend is None:
        return None
    text, at = pend
    a, b = _plain_words(text), _plain_words(final)
    n = min(len(a), len(b), 4)
    same = n > 0 and difflib.SequenceMatcher(None, " ".join(a[:n]), " ".join(b[:n])).ratio() >= 0.6
    # 75 s: mais que a espera máxima de _voice_next (60 s), para a frase completa
    # de um pedido longo ainda ser reconhecida como dele e não rodar de novo.
    if same and time.monotonic() - at < 75.0:
        return text
    if time.monotonic() - at < 75.0:
        _VOICE["partial_pending"] = pend  # outra fala; a continuação ainda pode chegar
    return None


async def _ready_notice(cfg: Config, out) -> None:
    """Ajuste local: avisa (voz ou bipe) quando o modelo de voz terminou de
    carregar. O microfone já grava antes disso, mas o que for dito só é
    transcrito depois da carga (uns 10 s), o que parecia "não está me ouvindo"."""
    from .audio import local_speech

    name = os.environ.get("FREEFALL_ASSISTANT_NAME", "Freefall")
    try:
        if local_speech.is_local(cfg.stt):
            t0 = time.perf_counter()
            # Meio segundo de silêncio: carrega o modelo e já faz a primeira
            # transcrição, que é mais lenta que as seguintes.
            await asyncio.to_thread(local_speech._run, cfg.stt, bytes(16000), 16000, cfg.stt_language)
            out(f"voice: modelo de voz carregado em {time.perf_counter() - t0:.1f} s")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        out(f"voice: o modelo de voz não carregou ({type(exc).__name__}: {str(exc)[:120]})")
        return
    out(f"{name} pronto: pode falar")
    if _speak_mode():
        _speak(f"{name} pronto.")
    else:
        _beep(880, 150)


def _persistent_voice(args) -> bool:
    return os.environ.get("FREEFALL_CONTINUOUS") == "1" and bool(args.voice) and not args.voice_file


class _FirstProxy:
    """O "primeiro pedido" do pedido em andamento, para o microfone persistente.
    Entre um pedido e outro não há nenhum: conta como já entregue."""

    def _f(self):
        return _VOICE["first"]

    def done(self) -> bool:
        return self._f() is None or self._f().done()

    def cancelled(self) -> bool:
        return self._f() is not None and self._f().cancelled()

    def cancel(self) -> None:
        if not self.done():
            self._f().cancel()

    def set_exception(self, exc) -> None:
        if not self.done():
            self._f().set_exception(exc)

    def set_result(self, value) -> None:
        if not self.done():
            self._f().set_result(value)


def _tramp_intent(text: str) -> None:
    cb = _VOICE["on_intent"]
    if cb:
        cb(text)


def _tramp_final(text: str) -> None:
    cb = _VOICE["on_final"]
    if cb:
        cb(text)
    elif _take_pending(text) is not None:
        pass  # fim da frase de um pedido que já rodou a partir da prévia
    elif not _voice_answer(text):
        _queue_add(text)  # falado entre um pedido e outro


def _voice_unbind() -> None:
    _VOICE["first"] = _VOICE["on_intent"] = _VOICE["on_final"] = None
    _VOICE["collecting"] = False


async def _voice_next(args, cfg: Config, decider, brain, out):
    """O próximo pedido no modo contínuo: o primeiro da fila, ou a próxima fala."""
    first: asyncio.Future = asyncio.get_running_loop().create_future()
    queued = _QUEUE.pop(0) if _QUEUE else None
    mine: list[str] = []  # a fala (prévia, completa ou da fila) que iniciou ESTE pedido
    parts: list[str] = []  # o pedido, trecho a trecho, enquanto a pessoa ainda está falando
    collecting = True

    def open_request(text: str) -> None:
        mine.append(text)
        parts.append(text)
        _VOICE["collecting"] = True
        first.set_result(text)

    def on_intent(text: str) -> None:
        if _CONFIRM["future"] is not None and _confirm_answer(text) is not None:
            return
        if first.done():
            return  # o on_final decide: mais um trecho do pedido, fila, parar ou encerrar
        out(f"voice intent: {text!r}")
        brain.task_from_partial = True
        _VOICE["partial_pending"] = (text, time.monotonic())
        open_request(text)

    def on_final(text: str) -> None:
        out(f"voice final: {text!r}")
        if _voice_answer(text):
            return
        started_by = _take_pending(text)
        if started_by is not None:
            if mine and started_by == mine[0]:
                if collecting and parts and parts[0] == started_by:
                    parts[0] = text  # a prévia que abriu o pedido, agora completa
                elif not collecting:
                    brain.add_utterance(text)
            return  # senão: fim da frase de um pedido anterior, já executado
        if collecting:
            if not first.done():
                # A fala começou durante a tarefa anterior e só terminou agora: a
                # prévia foi para o pedido antigo, então é a frase completa que abre este.
                open_request(text)
            else:
                parts.append(text)  # a pessoa continuou depois de uma pausa: mesmo pedido
        elif _is_cancel_phrase(text):
            out("voice: parar pedido; interrompendo só esta tarefa")
            brain.killswitch.trigger("tarefa interrompida por voz")
        elif _is_stop_phrase(text):
            # "Jarvis, encerrar" no meio de uma tarefa: para a tarefa e fecha.
            _QUEUE.insert(0, text)
            out("voice: encerrar pedido durante a tarefa; parando")
            brain.killswitch.trigger("encerrado por voz")
        else:
            _queue_add(text)
            out(f"voice: na fila ({len(_QUEUE)}), roda depois desta tarefa: {_QUEUE[-1]!r}")

    brain._voice_task = None  # type: ignore[attr-defined]  # o microfone não é deste pedido: não cancelar no fim
    _VOICE["first"], _VOICE["on_intent"], _VOICE["on_final"] = first, on_intent, on_final
    worker = _VOICE["worker"]
    if worker is None or worker.done():
        await _voice_start(args, cfg, decider, brain, out, session=True)
    elif _VOICE["pipe"] is not None:
        _VOICE["pipe"].decider = decider
    if queued is not None:
        # O primeiro da fila abre o pedido como qualquer fala: se a pessoa ainda
        # estiver no meio da frase, o resto é juntado antes de começar.
        out(f"voice (fila): {queued!r}")
        open_request(queued)
    await first
    # O pedido só começa quando a pessoa parou de falar: o que vier depois de
    # uma pausa curta é o resto da mesma frase, não outro pedido. Enquanto ela
    # fala (ou a fala é transcrita) não há prazo de 15 s; o teto é de 60 s.
    waited = time.monotonic()
    while time.monotonic() - waited < 60.0:
        quiet = _silence_s()
        if quiet is not None and (quiet >= _pause_for(" ".join(parts)) or time.monotonic() - waited > 15.0):
            break
        await asyncio.sleep(0.05)
    collecting = _VOICE["collecting"] = False
    if len(parts) > 1:
        out(f"voice: pedido em {len(parts)} trechos, juntados")
    return " ".join(parts)


def _is_fragment(text: str) -> bool:
    """Um pedaço solto de frase ("Coloca", "que já"): uma ou duas palavras, sem
    ponto final, e que não é um comando de voz do próprio assistente."""
    words = _plain_words(text)
    if len(words) > 2 or text.rstrip().endswith((".", "?", "!")):
        return False
    if _split_wake(text)[0] and _wake_word():
        return False
    return not (_is_stop_phrase(text) or _is_cancel_phrase(text) or _is_sleep_phrase(text))


async def _voice_start(args, cfg: Config, decider, brain, out, session: bool = False):
    """Start the voice pipeline; return the first utterance addressed to us
    (possibly a partial, before the user finished speaking).

    `session` (ajuste local): o microfone persistente do modo contínuo. As falas
    saem pelos trampolins de _VOICE e a função volta assim que ele está ligado."""
    from .audio import VoicePipeline, make_stt, mic_chunks, wav_chunks
    from .audio.stt import missing_key
    from .audio.voice import TranscriptionFailed, VoiceDecisionFailed
    from .audio.early import early_enabled

    if split_spec(cfg.stt)[0] == "off":
        # public #1220: refuse before recording anything.
        raise SystemExit(
            f"speech-to-text: your model {cfg.provider} runs on this computer, so voice is not sent to a hosted "
            "service. Pass --stt with a speech model on this computer (parakeet:v3) or the hosted one you want."
        )
    # Ajuste local: carrega o modelo de voz local já agora, em segundo plano,
    # enquanto o microfone espera a fala (o `serve` já fazia isso; o `run` só
    # carregava depois que a pessoa terminava de falar, uns 5 a 8 s de espera).
    from .audio import local_speech

    if local_speech.is_local(cfg.stt):
        local_speech.preload(cfg.stt)
    try:
        stt = make_stt(cfg.stt, cfg)
    except ValueError as exc:  # unknown spec, or a local STT URL that is not loopback
        raise SystemExit(f"speech-to-text: {exc}") from None
    if missing_key(stt):
        # Listening without a key turns every utterance into a failure that a
        # live microphone never reports: refuse before recording anything.
        vendor = split_spec(stt.name)[0]
        raise SystemExit(
            f"No key for speech to text {stt.name}, so nothing was recorded. Set "
            f"{KEY_ENV_FOR.get(vendor, 'an API key for ' + vendor)}, pick another --stt, or run freefall doctor."
        )
    first = _FirstProxy() if session else asyncio.get_running_loop().create_future()  # Ajuste local

    def on_intent(text: str) -> None:
        if _CONFIRM["future"] is not None and _confirm_answer(text) is not None:
            return  # Ajuste local: resposta a um "confirma?"; o on_final entrega
        out(f"voice intent: {text!r}")
        brain.task_from_partial = True
        if not first.done():
            first.set_result(text)

    def on_final(text: str) -> None:
        out(f"voice final: {text!r}")
        if _voice_answer(text):  # Ajuste local: "confirma"/"cancela" respondem à trava de segurança
            return
        brain.add_utterance(text)

    pipe = VoicePipeline(
        stt,
        decider,
        partial_every_s=cfg.partial_every_s,
        on_intent=_tramp_intent if session else on_intent,  # Ajuste local
        on_final=_tramp_final if session else on_final,  # Ajuste local
        early=early_enabled(cfg),
        wake_gate=_wake_gate if _wake_word() else None,  # Ajuste local
    )
    source = wav_chunks(args.voice_file, realtime=True) if args.voice_file else mic_chunks()
    out(f"voice: {'file ' + args.voice_file if args.voice_file else 'microphone'} -> VAD -> {stt.name}")

    async def mic_with_feedback():
        # A microphone has no end of file. Report each kind of final failure
        # once while waiting for the first request, then let the user retry.
        warned_stt = warned_decision = False
        async for chunk in source:
            yield chunk
            if first.done():
                continue
            if not warned_stt and pipe.stt_failures:
                out(f"speech-to-text failed ({pipe.stt_failures[-1]}). Check --stt. Still listening.")
                warned_stt = True
            if not warned_decision and pipe.had_final_decision_failure:
                out(
                    "voice decision failed. Freefall could not tell if you were addressing it. "
                    "Check --decider. Still listening."
                )
                warned_decision = True

    async def run_pipe() -> None:
        try:
            async with aclosing(source):
                await pipe.run(source if args.voice_file else mic_with_feedback())
        except asyncio.CancelledError:
            first.cancel()
            raise
        except Exception as exc:
            if not first.done():
                first.set_exception(exc)
            elif not first.cancelled():
                out(f"voice input stopped: {exc}")
        else:
            if not first.done():
                if pipe.stt_failures:
                    # Speech was heard and could not be transcribed: not the
                    # same as silence (public issue #166).
                    n, reasons = len(pipe.stt_failures), ", ".join(dict.fromkeys(pipe.stt_failures))
                    first.set_exception(
                        TranscriptionFailed(
                            f"{stt.name} could not transcribe {n} utterance{'s' if n > 1 else ''} ({reasons})"
                        )
                    )
                elif pipe.had_final_decision_failure:
                    first.set_exception(VoiceDecisionFailed())
                else:
                    first.set_result(None)

    worker = asyncio.create_task(run_pipe())
    if session:  # Ajuste local: microfone persistente do modo contínuo
        _VOICE["worker"], _VOICE["pipe"] = worker, pipe
        _VOICE["ready"] = asyncio.create_task(_ready_notice(cfg, out))
        return None
    brain._voice_task = worker  # type: ignore[attr-defined]
    try:
        return await first
    except asyncio.CancelledError:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        raise


_SINGLE: dict = {"handle": None}


def _single_instance(args) -> bool:
    """Ajuste local: dois assistentes abertos (o da inicialização do Windows e
    outro pelo atalho) ouviriam o mesmo microfone e fariam cada ação duas vezes.
    Um mutex do Windows com nome fixo; o sistema o solta quando o processo acaba."""
    if sys.platform != "win32" or not getattr(args, "live", False):
        return True
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, 0, "Local\\FreefallJarvisLive")
    if handle and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return False
    _SINGLE["handle"] = handle  # fica vivo até o processo terminar
    return True


async def _continuous(args, cfg: Config) -> int:
    """Ajuste local (modo contínuo): um pedido depois do outro. Devolve 0 quando
    encerrado por voz, 2 em erro de configuração, 1 depois de três falhas seguidas."""
    from .providers._http import aclose_all

    failures = 0
    name = os.environ.get("FREEFALL_ASSISTANT_NAME", "Freefall")
    if not _single_instance(args):
        print(f"\nO {name} já está aberto em outra janela (veja a barra de tarefas). Esta cópia vai fechar.")
        return 2
    if _speak_mode():
        import threading

        threading.Thread(target=_speak_prepare, daemon=True).start()  # a voz já fica pronta para a primeira fala
    try:
        while True:
            code = await _run_async(args, cfg)
            if code == 10:
                print("\nEncerrado por voz.")
                return 0
            if code == 2:
                return 2
            if code == 11:  # fala ignorada (sem a palavra de ativação) ou só "Jarvis": volta a ouvir
                continue
            if _WAKE["armed_at"] != _ASLEEP:
                _WAKE["armed_at"] = time.monotonic()  # o prazo de "acordado" conta a partir do fim da tarefa
            failures = 0 if code == 0 else failures + 1
            if failures >= 3 and not _QUEUE:
                print("\nTrês falhas seguidas; encerrando.")
                return 1
            if _QUEUE:
                print(f"\n--- {name}: próximo da fila ({len(_QUEUE)}) ---\n", flush=True)
            else:
                print(f"\n--- {name}: pronto para o próximo pedido ---\n", flush=True)
    finally:
        worker, _VOICE["worker"], _VOICE["pipe"] = _VOICE["worker"], None, None
        ready, _VOICE["ready"] = _VOICE.get("ready"), None
        if ready is not None:
            ready.cancel()
        _voice_unbind()
        _QUEUE.clear()
        _RECENT.clear()
        _tts_stop()
        # Ajuste local: fecha o ajudante de elementos (um só para a sessão inteira).
        from .act.uia_win import close_shared as _uia_close

        _uia_close()
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await aclose_all()


def cmd_run(args) -> int:
    cfg = _config_from_args(args)
    # A blank path is falsy below and would quietly fall back to the mic or --text.
    if args.voice_file is not None and not args.voice_file.strip():
        print("error: --voice-file requires a nonblank WAV path", file=sys.stderr)
        return 2
    if args.voice or args.voice_file:
        from .audio import local_speech

        if local_speech.is_local(cfg.stt) and (why := local_speech.problem(cfg.stt)):
            print(f"error: {why}", file=sys.stderr)
            return 2
    if args.live:
        if split_spec(cfg.provider)[0] == "fake":
            print(
                f"refusing --live: {cfg.provider} is a scripted model that does not look at the screen, "
                "so it runs in dry-run only. Pick a real model for --live."
            )
            return 2
        if sys.platform == "win32" and args.no_tap:
            print("Windows live input requires the Esc and user-input hooks. Remove --no-tap.")
            return 2
    # Before the live confirmation and before capture starts.
    if not (args.voice or args.voice_file or (args.text or "").strip()):
        print("nothing to do: pass --text or --voice/--voice-file")
        return 2
    if args.live:
        cfg.dry_run = False
        if not args.yes_live:
            print("LIVE mode moves your mouse and types on this computer. Esc twice stops it.")
            from .safety.terminal import ask_line

            try:
                answer = ask_line("Type 'live' to continue: ")
            except EOFError:
                print("aborted: no terminal to type the confirmation in; use --yes-live to skip it")
                return 2
            except Exception as exc:  # the flush failed: never read keys typed earlier
                print(f"aborted: could not clear the keys typed before the prompt ({exc})")
                return 2
            if answer.strip() != "live":
                print("aborted")
                return 2
    from .safety.acting import AgentActing

    try:
        if os.environ.get("FREEFALL_CONTINUOUS") == "1" and (args.voice or args.voice_file):
            # Ajuste local (modo contínuo): um pedido depois do outro no mesmo
            # processo, então o modelo de voz só carrega uma vez. Cada pedido
            # ganha captura, cérebro e registro novos, como num `run` separado.
            # Para: frase de encerramento (código 10), erro de configuração (2),
            # três falhas seguidas ou Ctrl+C.
            # O laço roda dentro de um único asyncio.run (_continuous), para o
            # microfone e as conexões continuarem abertos entre os pedidos.
            return asyncio.run(_continuous(args, cfg))
        return asyncio.run(_run_async(args, cfg))
    except KeyboardInterrupt:
        print("\nstopped (Ctrl+C); held keys released")
        return 130
    except AgentActing as exc:
        print(f"refusing --live: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------------- replay
def cmd_replay(args) -> int:
    from .brain import timing_table
    from .clock import ActionTiming
    from .telemetry import RunRecordError, iter_run

    def emit(text: str, *, file: TextIO = sys.stdout) -> None:
        # Redirected Windows streams may use a code page that can't represent the log.
        try:
            print(text, file=file)
        except UnicodeEncodeError:
            safe = text.encode(file.encoding, errors="backslashreplace").decode(file.encoding)
            print(safe, file=file)

    path = Path(args.run)
    if path.exists() and not path.is_dir() and not path.is_file():
        emit(f"cannot replay {path}: not a regular file", file=sys.stderr)
        return 1
    if path.is_dir():
        latest = max(
            (entry for entry in path.glob("*.jsonl") if entry.is_file()),
            key=lambda entry: (entry.stat().st_mtime_ns, entry.name),
            default=None,
        )
        if latest is None:
            emit(f"no runs in {path}")
            return 1
        path = latest
    events = []
    incomplete = False
    try:
        for event in iter_run(path):
            events.append(event)
    except RunRecordError as exc:
        if not exc.unterminated or not events:
            emit(f"cannot replay {path}: {exc}", file=sys.stderr)
            return 1
        incomplete = True
        emit(
            f"warning: {path}: {exc} at the end of the log; showing complete records only",
            file=sys.stderr,
        )
    except OSError as exc:
        emit(f"cannot replay {path}: {exc.strerror}", file=sys.stderr)
        return 1
    timings = []
    emit(f"replay {path}")
    for ev in events:
        kind = ev["type"]
        if kind == "session":
            emit(f"session: provider={ev.get('provider')} decider={ev.get('decider')} live={ev.get('live')}")
        elif kind == "turn":
            emit(f"[{ev['t']:7.3f}] turn {ev['turn']} frame #{ev['frame_seq']}")
        elif kind == "turn_done":
            for line in (ev.get("text") or "").splitlines():
                if line.strip():
                    emit(f"           | {line}")
        elif kind == "timing":
            fields = {k: ev.get(k) for k in ActionTiming.__dataclass_fields__}
            timings.append(ActionTiming(**fields))
        elif kind == "run_done":
            emit(f"[{ev['t']:7.3f}] {ev['status']}: {ev.get('summary', '')}")
    if timings:
        emit("\n" + timing_table(timings))
    return 1 if incomplete else 0


# ----------------------------------------------------------------------- bench
def cmd_bench(args) -> int:
    if args.target == "live" and sys.platform == "win32":
        print("bench live requires the macOS app", file=sys.stderr)
        return 2
    if args.target == "live":
        from .bench_live import bench_live

        cfg = _config_from_args(args)
        try:
            return asyncio.run(bench_live(args, cfg))
        except KeyboardInterrupt:
            return 130
    from .capture.backends import make_backend
    from .capture.displays import pick_display
    from .capture.gate import encode_jpeg

    cfg = _config_from_args(args)
    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        print(f"capture unavailable: {exc}", file=sys.stderr)
        return 2
    grabs, encs, sizes = [], [], []
    for _ in range(args.n):
        t0 = time.perf_counter()
        img = backend.grab(display, cfg.max_edge)
        t1 = time.perf_counter()
        jpeg = encode_jpeg(img, cfg.jpeg_quality)
        t2 = time.perf_counter()
        grabs.append((t1 - t0) * 1000)
        encs.append((t2 - t1) * 1000)
        sizes.append(len(jpeg))
    med = lambda xs: sorted(xs)[len(xs) // 2]  # noqa: E731
    print(
        f"capture {backend.name}: {img.width}x{img.height}, grab median {med(grabs):.1f} ms, "
        f"jpeg q{cfg.jpeg_quality} median {med(encs):.1f} ms, {med(sizes) // 1024} KB"
    )
    if args.provider:
        for _ in range(args.provider_n):
            _, message = asyncio.run(_ping(args.provider, cfg))
            print(f"{args.provider}: {message}")
    return 0


# ---------------------------------------------------------------------- models
def cmd_models(args) -> int:
    """Public model list of OpenRouter or Vercel AI Gateway, no key sent."""
    from . import catalog

    cfg = _config_from_args(args)
    try:
        cat = catalog.load(args.catalog_vendor, cfg, refresh=args.refresh)
    except (catalog.CatalogError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    models = cat.filtered(vision=args.vision, tools=args.tools)
    if args.json:
        print(json.dumps(catalog.to_json(cat, models), indent=1))
        return 0
    wants = " and ".join(w for w, on in (("take images", args.vision), ("call tools", args.tools)) if on)
    print(
        f"{cat.vendor} models{' that ' + wants if wants else ''}: {len(models)} of {len(cat.models)} "
        f"(catalog from {cat.date}, {cat.source})"
    )
    for m in models:
        mark = "  tested with Freefall" if m.tested else ""
        caps = ",".join(c for c, on in (("images", m.vision), ("tools", m.tools)) if on) or "-"
        print(f"  {cat.vendor}:{m.id:<48} {caps:<13}{mark}")
    if not args.vision or not args.tools:
        print(f"Freefall needs both: freefall models --provider {cat.vendor} --vision --tools")
    return 0


# ------------------------------------------------------------------------ main
STT_LANGUAGE_HELP = (
    "spoken language as an ISO 639-1 code (es, fr, de, pt-BR, ar, hi, zh, ja, ko, ru ...) "
    "or auto (default): sent to speech-to-text and named in the planner prompt"
)


class _ExactArgs(argparse.ArgumentParser):
    """No flag abbreviations: `--yes` is not `--yes-live` and `--no-c` is not
    `--no-confirm` (public #63: a shortened flag could turn a run's checks off
    past a rule that looks for the full name). Subcommands inherit it, since
    argparse builds them from the parent's class."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    p = _ExactArgs(
        prog="freefall",
        description="Voice-and-screen computer-use agent for macOS and Windows",
    )
    p.add_argument("--version", action="version", version=f"freefall {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--config", help="TOML config path")
        sp.add_argument(
            "--key-env",
            action="append",
            metavar="VENDOR=ENV",
            help="read VENDOR's key from env var ENV (e.g. anthropic=MY_CLAUDE_KEY)",
        )
        sp.add_argument("--display", type=int, help="0 = display under cursor (default), N = Nth display")
        sp.add_argument(
            "--exclude-app", action="append", metavar="BUNDLE_ID", help="hide an app from capture (macOS only)"
        )
        sp.add_argument("--capture-backend", default="auto", choices=["auto", "sck", "mss"])

    r = sub.add_parser("run", help="run the agent loop")
    common(r)
    r.add_argument("--provider", help="vendor:model, e.g. openrouter:anthropic/claude-haiku-5.5")
    r.add_argument(
        "--decider",
        help="local | openai:gpt-6-luna | gemini-decision[:gemini-decision-2] | structured:<provider> | jev | nemotron",
    )
    r.add_argument("--text", help="task text")
    r.add_argument("--voice", action="store_true", help="listen on the microphone")
    r.add_argument("--voice-file", help="use a 16-bit WAV file as the microphone")
    r.add_argument(
        "--stt",
        help="speech-to-text spec, e.g. openai:gpt-4o-mini-transcribe, deepseek:asr, or parakeet:v3 or "
        "whisper-local to keep the audio on this Mac (setup: the README section Voice that stays on your Mac)",
    )
    r.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="print commands, inject nothing (default)")
    mode.add_argument("--live", action="store_true", help="inject real input")
    r.add_argument("--yes-live", action="store_true", help="skip the interactive live-mode confirmation")
    r.add_argument("--max-turns", type=int, help="turn limit (default: 10 with --live, 6 in dry-run)")
    r.add_argument("--fps", type=float)
    r.add_argument("--runs-dir")
    r.add_argument("--no-tap", action="store_true", help="disable the input monitor (dry-run only on Windows)")
    r.add_argument(
        "--no-confirm", action="store_true", help="never ask before sending, deleting, paying or entering credentials"
    )
    r.add_argument("--quiet", action="store_true", help="hide mapped OS events")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("doctor", help="check permissions, keys and providers")
    common(d)
    d.add_argument("--ping", action="store_true", help="send a tiny request to each provider with a key")
    d.add_argument("--ping-spec", action="append", help="provider spec to ping (repeatable)")
    d.add_argument("--stt", help="check this speech-to-text spec instead of the configured one (e.g. whisper-local)")
    d.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    d.set_defaults(func=cmd_doctor)

    m = sub.add_parser("models", help="list a provider's public models (OpenRouter, Vercel AI Gateway); no key is sent")
    m.add_argument("--config", help="TOML config path")
    m.add_argument("--provider", dest="catalog_vendor", required=True, choices=["openrouter", "vercel"])
    m.add_argument("--vision", action="store_true", help="only models that take images")
    m.add_argument("--tools", action="store_true", help="only models that call tools")
    m.add_argument("--json", action="store_true", help="machine-readable output (for the app's model picker)")
    m.add_argument("--refresh", action="store_true", help="fetch now instead of using the cache (24 h)")
    m.set_defaults(func=cmd_models)

    rp = sub.add_parser("replay", help="print a recorded run (JSONL) with its timing table")
    rp.add_argument("run", nargs="?", default="runs", help="run file or runs/ directory (latest)")
    rp.set_defaults(func=cmd_replay)

    b = sub.add_parser("bench", help="measure capture and provider latency, or Live mode vs the planner (bench live)")
    common(b)
    b.add_argument("target", nargs="?", default="capture", choices=["capture", "live"])
    b.add_argument("-n", type=int, default=10)
    b.add_argument("--provider", help="also ping this provider")
    b.add_argument("--provider-n", type=int, default=3)
    lb = b.add_argument_group("bench live (FixtureApp, background mode, scripted WAV request)")
    lb.add_argument("--runs", type=int, default=10)
    lb.add_argument("--modes", default="live,planner", help="comma list: live, planner")
    lb.add_argument(
        "--clients",
        default="headless",
        help="comma list: headless, overlay (the client with the companion overlay the app shows)",
    )
    lb.add_argument("--live-provider", default="gemini-live:gemini-live-1")
    lb.add_argument(
        "--planner", default="gemini-computer-use:gemini-3.5-flash-lite", help="provider for the planner loop"
    )
    lb.add_argument("--decider", help="decider for the safety gate and check (default from config)")
    lb.add_argument("--stt", help="speech-to-text for the planner path")
    lb.add_argument("--freefall", help="path to the native client (default app/build/freefall-client)")
    lb.add_argument("--fixture", help="path to FixtureApp.app (default app/build/FixtureApp.app)")
    lb.add_argument("--wav", help="request WAV (16-bit mono); default: generated with `say`")
    lb.add_argument("--timeout", type=float, default=40.0, help="seconds per run")
    lb.add_argument("--pause", type=float, default=2.0, help="seconds between runs")
    lb.add_argument("--out-dir", help="logs and results.json (default: a temp dir)")
    lb.add_argument("--json", help="also copy results.json here")
    b.set_defaults(func=cmd_bench)
    serve = sub.add_parser("serve", help="listen for v1 app sessions")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    for key in ("provider", "decider", "stt", "config"):
        serve.add_argument("--" + key)
    serve.add_argument(
        "--app-provider",
        metavar="SPEC",
        help="the app's model choice: used unless the config file or the environment sets provider",
    )
    serve.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    serve.add_argument("--runs-dir", help="write a JSONL timing log per app session here (local only)")
    serve.add_argument("--pointer", help="pointer lane for `point` lines: dexter or dexter:ws://host:port/ws")
    serve.add_argument(
        "--only-named-hosted",
        action="store_true",
        help="use a hosted safety checker or speech-to-text only when you named it (config file, "
        "FREEFALL_DECIDER / FREEFALL_STT or --decider / --stt), never just because its key is set",
    )
    serve.set_defaults(func=cmd_serve)
    speech = sub.add_parser("speech-model", help="on-device speech-to-text: download, check or remove the model")
    speech.add_argument("action", choices=["install", "status", "remove"])
    speech.add_argument(
        "model",
        nargs="?",
        default="parakeet:v3",
        choices=["parakeet:v3", "canary:180m-flash", "whisper:small", "whisper:turbo"],
    )
    speech.set_defaults(func=cmd_speech_model)
    mcp = sub.add_parser("mcp", help="expose local brain tools over stdio or HTTP")
    mcp.add_argument("--http", metavar="127.0.0.1:8766")
    mcp.set_defaults(func=cmd_mcp)
    from .update import add_parser as add_update_parser

    add_update_parser(sub)  # freefall update check|download (design: src/freefall/update.py)

    notes = sub.add_parser("notes", help="per-app notes: instructions the model follows in one app only")
    notes.add_argument("--config", help="TOML config path")
    notes.add_argument("--json", action="store_true", help="one JSON object (Freefall.app reads it)")
    nsub = notes.add_subparsers(dest="notes_cmd")
    nsub.add_parser("list", help="show every app's notes (the default)")
    na = nsub.add_parser("add", help='add a note for an app: freefall notes add Mail "Sign emails with Best, Sam"')
    na.add_argument("app")
    na.add_argument("text")
    nr = nsub.add_parser("remove", help="forget every note for an app")
    nr.add_argument("app")
    nsub.add_parser("clear", help="forget all notes for all apps")
    notes.set_defaults(func=cmd_notes)
    return p


def _running_apps() -> list[tuple[str, str]]:
    """(bundle file name, name macOS shows) for each running app; empty off
    macOS or without AppKit."""
    if sys.platform != "darwin":
        return []
    try:
        from AppKit import NSWorkspace
    except Exception:
        return []
    out = []
    for running in NSWorkspace.sharedWorkspace().runningApplications():
        shown, url = running.localizedName(), running.bundleURL()
        if shown and url is not None:
            out.append((str(url.lastPathComponent()), str(shown)))
    return out


def cmd_notes(args) -> int:
    from .app_notes import MAX_APPS, MAX_CHARS, MAX_LINES, AppNotes, AppNotesError, shown_name_hint

    try:
        cfg = _config_from_args(args)
    except ConfigError as exc:
        if not getattr(args, "json", False):
            raise
        # Freefall.app shows this line in Settings instead of a silent failure.
        message = f"The brain's config file has an error, so notes cannot be read or changed until it is fixed: {exc}"
        print(json.dumps({"ok": False, "error": message, "app": None, "apps": {}, "enabled": True}))
        return 2
    store = AppNotes.in_data_dir(cfg.data_dir)
    if getattr(args, "json", False):
        return _notes_json(args, cfg, store)
    try:
        match args.notes_cmd or "list":
            case "add":
                app, lines = store.add(args.app, args.text)
                print(f"{app}: {len(lines)} of {MAX_LINES} notes")
                if shown := shown_name_hint(app, _running_apps()):
                    print(
                        f'note: macOS shows this app as "{shown}" here, and notes are matched by that name, '
                        f'so these will not be used. Add them under it: freefall notes add "{shown}" "..."',
                        file=sys.stderr,
                    )
            case "remove":
                app = store.remove(args.app)
                if app is None:
                    print(f"no notes for {args.app.strip()}")
                    return 1
                print(f"removed the notes for {app}")
            case "clear":
                store.clear()
                print("removed all app notes")
            case _:
                notes = store.all()
                if not notes:
                    print('no app notes yet: freefall notes add <App> "<note>"')
                for app, lines in notes.items():
                    print(f"{app}:")
                    for line in lines:
                        print(f"  - {line}")
                print(
                    f"(up to {MAX_APPS} apps, {MAX_LINES} notes each, {MAX_CHARS} characters per note; "
                    f"stored in {store.path})"
                )
                if not cfg.app_notes:
                    print("note: app_notes is off in the config, so these are not sent to the model")
    except AppNotesError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def _notes_json(args, cfg, store) -> int:
    """One JSON object for Freefall.app (Settings > Privacy): the outcome, the
    app name the notes are stored under, every app's notes, and whether notes
    are sent at all. Exit 0 when the action worked. ASCII only (\\u escapes,
    which Swift decodes): the output survives any locale's stdout encoding."""
    from .app_notes import AppNotesError

    out = {"ok": True, "error": None, "app": None, "apps": {}, "enabled": bool(cfg.app_notes)}
    try:
        match args.notes_cmd or "list":
            case "add":
                out["app"], _ = store.add(args.app, args.text)
            case "remove":
                out["app"] = store.remove(args.app)
                if out["app"] is None:
                    out.update(ok=False, error=f"no notes for {args.app.strip()}")
            case "clear":
                store.clear()
    except AppNotesError as exc:
        out.update(ok=False, error=str(exc))
    try:
        out["apps"] = store.all()  # what is stored now, also after a refused change
    except AppNotesError as exc:
        out.update(ok=False, error=out["error"] or str(exc))
    print(json.dumps(out, ensure_ascii=True))
    return 0 if out["ok"] else 1


def serve_notes(cfg: Config) -> list[str]:
    """Adjust cfg for an unattended brain and say what changed, in plain words."""
    notes = list(cfg.kept_local)  # public #1220, applied by load_config
    if not _vendor_has_key(cfg, cfg.decider):
        notes.append(f"safety checker {cfg.decider} has no key, using the offline 'local' checker")
        cfg.decider = "local"
    if (
        not _vendor_has_key(cfg, cfg.stt)
        and _key_vendor(cfg.provider) == "deepseek"
        and _vendor_has_key(cfg, cfg.provider)
    ):
        # Only when DeepSeek is the planner: it already gets the screen, so
        # voice never goes to a company the app did not name.
        notes.append(f"speech-to-text {cfg.stt} has no key, using deepseek:asr")
        cfg.stt = "deepseek:asr"
    if not _vendor_has_key(cfg, cfg.stt):
        # As the checker above: a speech-to-text without its key is never
        # reported in session.created as a company the app must name (public
        # #1250), and push to talk says to pick a speech model instead.
        notes.append(
            f"speech-to-text {cfg.stt} has no key, so push to talk is off until you pick a speech model "
            "on this computer or give it its key"
        )
        cfg.stt = "off"
    from_app = os.environ.get(APP_KEYS_ENV)
    key_vendor = _key_vendor(cfg.provider)
    if not _vendor_has_key(cfg, cfg.provider):
        env = KEY_ENV_FOR.get(key_vendor or "", f"a {key_vendor} key")
        if from_app is not None:
            notes.append(
                f"model {cfg.provider} needs {env}, which is not saved in Freefall.app: tasks will fail "
                "until you paste it in Settings > Models or pick another model"
            )
        elif sys.platform == "win32":
            notes.append(
                f"model {cfg.provider} needs {env}, which is not set. Tasks will fail until you add "
                f"{env} to your user environment variables and restart both the brain and Freefall, "
                "or pick another model."
            )
        else:
            note = (
                f"model {cfg.provider} needs {env}, which is not set: tasks will fail until you export "
                f"{env}=... before starting this brain, or pick another model."
            )
            if sys.platform == "darwin":
                note += " Keys saved in Freefall.app reach only the brain the app starts"
            notes.append(note)
    elif key_vendor is not None:
        src = cfg.api_key_source(key_vendor)
        supplied = set(filter(None, (from_app or "").split(",")))
        where = "from Freefall.app (Keychain)" if src in supplied else "from this environment"
        notes.append(f"model {cfg.provider} uses {src}, {where}")
    from .audio.stt import LOCAL_VENDOR, LocalURLError, language_name, loopback_url

    if split_spec(cfg.stt)[0] == LOCAL_VENDOR:
        try:
            notes.append(
                f"speech-to-text {cfg.stt} at {loopback_url(cfg.base_url_unchecked(LOCAL_VENDOR))}: "
                "audio stays on this Mac"
            )
        except LocalURLError as exc:
            notes.append(f"speech-to-text {cfg.stt} is refused: {exc}")
    if cfg.stt_language:
        notes.append(f"spoken language: {language_name(cfg.stt_language)} ({cfg.stt_language})")
    return notes


def interpreter_line(executable: str | None = None, prefix: str | None = None, base_prefix: str | None = None) -> str:
    """One startup line naming the Python that runs this brain, so a log shows
    whether the app used its bundled runtime, a venv, or another Python."""
    import platform

    exe = executable or sys.executable
    prefix = prefix or sys.prefix
    base_prefix = base_prefix or sys.base_prefix
    p = Path(prefix)
    if p.name == "python" and p.parent.name == "brain" and (p.parent / "manifest.json").exists():
        origin = "bundled in Freefall.app"
    elif prefix != base_prefix:
        origin = f"venv {prefix}"
    elif p.name == "python" and (p.parent / "AppRun").is_file() and (p.parent / "usr/bin/freefall-linux").is_file():
        origin = "bundled in Freefall AppImage"
    else:
        origin = "not bundled"
    return f"brain python: {exe} (Python {platform.python_version()}, {origin})"


def exit_with_app(stdin=None) -> None:
    """Freefall.app keeps our stdin open; when the app goes away (even a crash
    or force quit) stdin closes and the brain it started exits with it, so a
    stale brain with old keys never outlives the app."""
    import signal
    import threading

    stream = stdin or sys.stdin.buffer

    def watch():
        try:
            while stream.read(4096):
                pass
        except (OSError, ValueError):
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, name="exit-with-app", daemon=True).start()


def cmd_serve(args):
    from .server import serve

    cfg = _config_from_args(args)
    if getattr(args, "runs_dir", None):
        cfg.log_sessions = True
    if getattr(args, "only_named_hosted", False):
        from .safety.egress import keep_unnamed_local

        cfg.kept_local += keep_unnamed_local(cfg, "this brain sends data only to hosted services you named")
    print(interpreter_line(), flush=True)
    if cfg.provider_note:
        print(f"note: {cfg.provider_note}", flush=True)
    for note in serve_notes(cfg):
        print(f"note: {note}", flush=True)
    if os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        exit_with_app()
    from .audio import local_speech

    if local_speech.is_local(cfg.stt):
        if why := local_speech.problem(cfg.stt):
            print(f"note: push to talk will not work yet. {why}", flush=True)
        local_speech.preload(cfg.stt)
    if cfg.pointer and cfg.pointer.strip().lower() not in ("off", "none"):
        from .point import PointerError, pointer_url

        try:
            print(
                f"pointer lane: {cfg.pointer} at {pointer_url(cfg.pointer, cfg)} "
                "(used only by clients with a target app)",
                flush=True,
            )
        except PointerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    # A port outside 0-65535 reaches bind() as an OverflowError traceback, and
    # a host that cannot be resolved reaches it as socket.gaierror: both are
    # values the user typed, so say which one is wrong instead of crashing.
    if not 0 <= args.port <= 65535:
        print(f"error: port must be 0-65535, got {args.port}", file=sys.stderr)
        return 2
    print(
        f"brain listening on ws://{args.host}:{args.port}/v1/session (provider={cfg.provider} decider={cfg.decider})",
        flush=True,
    )
    try:
        asyncio.run(serve(args.host, args.port, cfg))
    except OSError as exc:
        # 48 on macOS, 98 on Linux; Windows sockets report WSAEADDRINUSE (10048).
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None)):
            check = f"netstat -ano | findstr :{args.port}" if sys.platform == "win32" else f"lsof -i :{args.port}"
            print(
                f"error: port {args.port} is already in use. Another brain may be running "
                f"(check with: {check}), or pass --port.",
                file=sys.stderr,
            )
            return 2
        if isinstance(exc, socket.gaierror):
            print(f"error: cannot listen on {args.host}:{args.port}: {exc.strerror or exc}", file=sys.stderr)
            return 2
        raise
    except KeyboardInterrupt:
        return 0


def cmd_speech_model(args):
    """Short lines Freefall.app reads. status: "unavailable" (wrong Python), or
    "needs-runtime" if the local-stt extra is missing, then "<spec>
    ready|missing" per model. install: "progress 0.42" lines, then "ready"
    or "error <why>". The local-stt extra ships with the brain; nothing here
    installs Python packages."""
    import signal
    import threading

    from .audio import local_speech

    if args.action == "remove":
        try:
            local_speech.remove(args.model)
        except local_speech.LocalSpeechError as exc:
            print(f"error {exc}", flush=True)
            return 1
        print("missing", flush=True)
        return 0
    runtime = local_speech.runtime_available()
    if args.action == "status":
        if not local_speech.python_supported():
            print("unavailable", flush=True)
            print(local_speech.UNSUPPORTED, file=sys.stderr)
            return 0
        if not runtime:
            print("needs-runtime", flush=True)
        for spec in local_speech.MODELS:
            print(spec, "ready" if runtime and local_speech.installed(spec) else "missing", flush=True)
        return 0
    # Cancel in the app is a SIGTERM: exit through the cleanup, which deletes
    # the partial file.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    shown = -1

    def progress(p):
        nonlocal shown
        if int(p * 100) > shown:
            shown = int(p * 100)
            print(f"progress {p:.2f}", flush=True)

    try:
        if not local_speech.python_supported():
            raise local_speech.LocalSpeechError(local_speech.UNSUPPORTED)
        if not runtime:
            raise local_speech.LocalSpeechError(local_speech.NO_RUNTIME)
        local_speech.install(args.model, progress)
    except local_speech.LocalSpeechError as exc:
        print(f"error {exc}", flush=True)
        return 1
    print("ready", flush=True)
    return 0


def cmd_mcp(args):
    from .mcp import run

    run(args.http)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
