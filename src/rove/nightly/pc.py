"""The real outside world for the nightly runner, on Kevin's PC (WSL side, EATP-037).

Everything here is a thin shell over something that already exists: the
`claude` CLI (Sonnet, driving his real Chrome through the extension), two
PowerShell helpers in `pc/nightly/`, the Vigilante project's keep-awake script
and its Home Assistant config for phone notices, and Windows' own `shutdown /h`.
`runner.py` only ever sees these through `Ports`, so none of it runs in tests.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

from rove import config
from rove.nightly import answers as answers_mod
from rove.nightly.client import RoveClient
from rove.nightly.prompt import render_profile
from rove.nightly.quota import Quota, parse_quota, parse_quota_error
from rove.nightly.runner import ClaudeResult, Ports, RunConfig

logger = logging.getLogger("rove.nightly.pc")

PC_SCRIPTS = Path(__file__).resolve().parents[3] / "pc" / "nightly"
VIGILANTE_DIR = Path(os.getenv("VIGILANTE_DIR", "/mnt/d/Development/Vigilante"))
VIGILANTE_CONFIG = Path(os.getenv("VIGILANTE_CONFIG", str(Path.home() / ".config" / "vigilante" / "config")))
# `claude -p` must NOT run inside the Rove checkout: it would load this repo's
# CLAUDE.md (the EATP operating contract) into a session that only applies to jobs.
WORK_DIR = Path(os.getenv("ROVE_NIGHTLY_WORKDIR", str(Path.home() / "rove-nightly-work")))
CLAUDE_BIN = os.getenv("CLAUDE_BIN", str(Path.home() / ".local" / "bin" / "claude"))
POWERSHELL = "powershell.exe"
SHUTDOWN = "/mnt/c/Windows/System32/shutdown.exe"
CLAUDE_TOOLS = "mcp__claude-in-chrome"


def _win(path: Path) -> str:
    return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=True).stdout.strip()


def _run_ps(script: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", _win(script), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# --- quota ------------------------------------------------------------------


MAX_RETRY_AFTER = 330  # seconds; longer than this and waiting is not worth it


def read_quota(*, attempts: int = 3, sleep: Callable[[float], None] = time.sleep) -> Quota | None:
    """Read the usage, retrying a rate limit (HTTP 429 asks to wait `Retry-After`
    seconds) or a blip a few times. A rate limit that will not clear gives a `limited`
    quota (the runner caps the night); anything else fails closed with `None`."""
    status = 0
    for attempt in range(attempts):
        try:
            completed = _run_ps(PC_SCRIPTS / "read_quota.ps1", timeout=45)
            reading = parse_quota(completed.stdout)
            if reading is not None:
                return reading
            status, retry_after = parse_quota_error(completed.stdout)
        except (OSError, subprocess.SubprocessError):
            status, retry_after = 0, 0
        if attempt == attempts - 1:
            break
        if status == 429 and retry_after <= MAX_RETRY_AFTER:
            sleep(retry_after + 3)
        elif status == 429:
            break
        else:
            sleep(15)
    return Quota(0.0, 0.0, limited=True) if status == 429 else None


QUOTA_REUSE_SECONDS = 240


def reuse_recent(
    reader: Callable[[], Quota | None], ttl: float = QUOTA_REUSE_SECONDS, clock: Callable[[], float] = time.monotonic
) -> Callable[[], Quota | None]:
    """The usage endpoint rate-limits, and short batches ask every minute or so: a good reading is
    reused for a few minutes. A failed or limited one is never kept."""
    last: list[tuple[float, Quota]] = []

    def read() -> Quota | None:
        if last and clock() - last[0][0] < ttl:
            return last[0][1]
        reading = reader()
        last[:] = [(clock(), reading)] if reading is not None and not reading.limited else []
        return reading

    return read


# --- Claude -----------------------------------------------------------------


def run_claude(prompt: str, *, model: str = "sonnet", max_turns: int = 120, timeout: int = 2400) -> ClaudeResult:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    command = [
        CLAUDE_BIN, "-p", prompt, "--chrome", "--allowedTools", CLAUDE_TOOLS,
        "--model", model, "--max-turns", str(max_turns), "--output-format", "json",
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, cwd=WORK_DIR)
    except subprocess.TimeoutExpired:
        return ClaudeResult(ok=False, error=f"tiempo agotado ({timeout} s)")
    except OSError as exc:
        return ClaudeResult(ok=False, error=f"no pude lanzar claude: {exc}")
    try:
        data: dict[str, Any] = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return ClaudeResult(ok=False, error=f"salida ilegible (código {completed.returncode})")
    ok = (not data.get("is_error")) and data.get("subtype") == "success"
    return ClaudeResult(
        ok=ok,
        text=str(data.get("result") or ""),
        error="" if ok else str(data.get("subtype") or "error"),
        cost_usd=data.get("total_cost_usd"),
        turns=data.get("num_turns"),
    )


# --- phone notices (reuses the Vigilante project's Home Assistant config) ----


def _vigilante_config() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in VIGILANTE_CONFIG.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.removeprefix("export ").partition("=")
            parts = shlex.split(raw)
            values[key.strip()] = parts[0] if parts else ""
    except (OSError, ValueError):
        pass
    return values


def notify(title: str, message: str) -> None:
    """Phone notice through the Vigilante's single notice script (it also keeps the history
    page); if that script is not there, straight to the devices."""
    cfg = _vigilante_config()
    try:
        token_path = os.path.expanduser(os.path.expandvars(cfg["TOKEN_FILE"]))
        token = Path(token_path).read_text(encoding="utf-8").strip()
        base, devices = cfg["HA"].rstrip("/"), cfg["NOTIFY_DEVICES"].split()
    except (KeyError, OSError):
        logger.warning("sin configuración de avisos; no pude notificar: %s", title)
        return
    headers = {"Authorization": f"Bearer {token}"}
    with contextlib.suppress(httpx.HTTPError):
        response = httpx.post(
            f"{base}/api/services/script/aviso_pc",
            headers=headers,
            json={"titulo": title, "mensaje": message, "telefono": True},
            timeout=20,
        )
        if response.status_code == 200:
            return
    for device in devices:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(
                f"{base}/api/services/notify/{device}",
                headers=headers,
                json={"title": title, "message": message},
                timeout=15,
            )


CHROME_START_WAIT = 30  # seconds for Chrome and the extension to come up after launching it


def ensure_chrome(*, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Start Chrome if it is not running (Kevin's rule: the Claude extension only connects while
    Chrome is open, and he has always fixed it by opening Chrome first). Returns True if it had to
    launch it. Best effort: a failure here just means the batch will fail and be retried."""
    try:
        completed = subprocess.run(
            [POWERSHELL, "-NoProfile", "-Command",
             "if (Get-Process chrome -ErrorAction SilentlyContinue) { 'running' } else { Start-Process chrome; 'started' }"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if "started" in completed.stdout:
        logger.info("Chrome estaba cerrado: lo abrí; espero %s s a que conecte la extensión", CHROME_START_WAIT)
        sleep(CHROME_START_WAIT)
        return True
    return False


CLAUDE_APP_START_WAIT = 20
# Launching it the way the Start menu does (it is a packaged Windows app, not on the startup list).
_CLAUDE_APP_SCRIPT = (
    "$p = Get-Process claude -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '*\\Claude_*\\app\\Claude.exe' }; "
    "if ($p) { 'running' } else { "
    "$id = (Get-StartApps | Where-Object { $_.Name -eq 'Claude' } | Select-Object -First 1).AppID; "
    "if ($id) { Start-Process ('shell:AppsFolder\\' + $id); 'started' } else { 'missing' } }"
)


def ensure_claude_app(*, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Open the Claude desktop app if it is not running (Kevin's request: keep it open just in case).
    Matches the packaged app by path so a Claude CLI process is not mistaken for it. Best effort."""
    try:
        completed = subprocess.run(
            [POWERSHELL, "-NoProfile", "-Command", _CLAUDE_APP_SCRIPT], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if "started" in completed.stdout:
        logger.info("La app de Claude estaba cerrada: la abrí; espero %s s", CLAUDE_APP_START_WAIT)
        sleep(CLAUDE_APP_START_WAIT)
        return True
    if "missing" in completed.stdout:
        logger.warning("No encontré la app de Claude en el menú Inicio: no pude abrirla")
    return False


# --- keep the PC awake / let it sleep ----------------------------------------


@contextlib.contextmanager
def keep_awake(minutes: int = 180) -> Iterator[None]:
    script = VIGILANTE_DIR / "scripts" / "mantener-despierto.ps1"
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", _win(script), "-Minutos", str(minutes)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("no pude pedir mantener despierto")
    try:
        yield
    finally:
        if process is not None and process.poll() is None:
            process.terminate()


VIGILANTE_STATE_DIR = Path(os.getenv("VIGILANTE_STATE", str(Path.home() / ".cache" / "vigilante")))


def charger_off() -> bool:
    """Turn the laptop's charger (Kevin's smart plug in Home Assistant) off before hibernating,
    like the Vigilante does: Kevin never wants it left on while the PC sleeps. Also leaves the
    Vigilante's `apagando` marker so it does not switch it straight back on. Best effort."""
    cfg = _vigilante_config()
    try:
        token = Path(os.path.expanduser(os.path.expandvars(cfg["TOKEN_FILE"]))).read_text(encoding="utf-8").strip()
        base, switch = cfg["HA"].rstrip("/"), cfg.get("SWITCH", "switch.laptop")
    except (KeyError, OSError):
        logger.warning("sin configuración de Home Assistant: no pude apagar el cargador")
        return False
    try:
        VIGILANTE_STATE_DIR.mkdir(parents=True, exist_ok=True)
        (VIGILANTE_STATE_DIR / "apagando").write_text(str(int(time.time())), encoding="utf-8")
        response = httpx.post(
            f"{base}/api/services/switch/turn_off",
            headers={"Authorization": f"Bearer {token}"},
            json={"entity_id": switch},
            timeout=15,
        )
        return response.status_code == 200
    except (OSError, httpx.HTTPError):
        return False


# --- is Kevin working with Claude remotely? ---------------------------------

CLAUDE_PROJECTS_DIR = Path(os.getenv("CLAUDE_PROJECTS_DIR", str(Path.home() / ".claude" / "projects")))
RECENT_CHAT_MINUTES = 15  # same "you are here" threshold the Vigilante uses before asking
_CLAUDE_SESSION_PATTERN = r"\.local/share/claude/versions/|\.claude/remote/ccd-cli/"
_SESSION_COMMAND = re.compile(r"(ba)?sh -c ")


def session_running_command(run: Callable[..., Any] = subprocess.run) -> bool:
    """True if some Claude session is executing a command (it shows up as a child shell)."""
    sessions = run(["pgrep", "-f", "--", _CLAUDE_SESSION_PATTERN], capture_output=True, text=True, timeout=20)
    for pid in sessions.stdout.split():
        children = run(["pgrep", "-P", pid, "-a"], capture_output=True, text=True, timeout=20)
        if any(_SESSION_COMMAND.search(line) and "vigilante-inactividad" not in line
               for line in children.stdout.splitlines()):
            return True
    return False


def claude_in_use(
    *,
    now: Callable[[], float] = time.time,
    command_running: Callable[[], bool] = session_running_command,
) -> bool:
    """Remote work never touches the keyboard, so look at Claude itself: a conversation written
    in the last minutes (the nightly batches' own transcripts do not count) or a command running.
    Any doubt means in use."""
    own = str(WORK_DIR).replace("/", "-").replace(".", "-")
    try:
        for transcript in CLAUDE_PROJECTS_DIR.glob("**/*.jsonl"):
            if transcript.relative_to(CLAUDE_PROJECTS_DIR).parts[0] == own:
                continue
            if now() - transcript.stat().st_mtime < RECENT_CHAT_MINUTES * 60:
                return True
        return command_running()
    except (OSError, subprocess.SubprocessError):
        return True


def hibernate_if_idle(min_idle_minutes: float = 10.0) -> bool:
    """Hibernate (charger off first) only when Windows can prove Kevin has been away and nobody
    is working through Claude; any doubt (script failed, unreadable number) means he is present
    and nothing happens. The Vigilante takes it from there."""
    if claude_in_use():
        logger.info("Hay trabajo reciente con Claude: no hiberno")
        return False
    try:
        completed = _run_ps(PC_SCRIPTS / "idle_minutes.ps1", timeout=30)
        idle = float(completed.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return False
    if idle < min_idle_minutes:
        return False
    charger_off()
    subprocess.run([SHUTDOWN, "/h"], check=False)
    return True


def _load_profile() -> dict[str, Any]:
    try:
        with config.PROFILE_FILE.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        logger.warning("no pude leer profile.toml: el lote juzgará solo con las reglas")
        return {}


CV_DIR = Path(os.getenv("ROVE_CV_DIR", "/mnt/d/Descargas/CV´s/nuevo-data/corregido"))
CV_FILES = {"es": "Kevin_Castillo_CV_Analista_de_Datos.pdf", "en": "Kevin_Castillo_CV_Data_Analyst.pdf"}


def prepare_indeed_cvs() -> dict[str, str]:
    """Copy both CVs into the batch's working folder (the browser tool only reads files from there).
    Any missing file gives `{}`, which keeps Indeed off: never apply with the wrong CV."""
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        copies = {}
        for language, name in CV_FILES.items():
            shutil.copyfile(CV_DIR / name, WORK_DIR / name)
            copies[language] = str(WORK_DIR / name)
        return copies
    except OSError as exc:
        logger.warning("no pude preparar los CV para Indeed: %s", exc)
        return {}


def _candidate_profile() -> str:
    try:
        facts = config.NIGHTLY_FACTS_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        facts = ""
        logger.warning("no hay applicant_facts.md: las preguntas sin respuesta aprobada quedarán para Kevin")
    profile = _load_profile()
    if facts:  # the facts file is newer and names no company: it replaces the profile's last job
        profile.pop("current_role", None)
    return "\n\n".join(part for part in (render_profile(profile), facts) if part)


def _contact() -> dict[str, str]:
    application = _load_profile().get("application", {})
    return {key: str(application[key]) for key in ("email", "phone") if application.get(key)}


# --- assembly ----------------------------------------------------------------


class _ReadOnlyClient(RoveClient):
    """Dry run: reads are real, every write to Rove is a no-op, and the kill
    switch is ignored (the point is to see what *would* run)."""

    def get_settings(self) -> dict[str, Any]:
        return {**super().get_settings(), "allowed": True, "reason": "dry-run (ignora el interruptor)"}

    def consume_skip(self) -> dict[str, Any]:
        return {}

    def track(self, signature: str, action: str) -> dict[str, Any]:
        return {}

    def add_skipped(self, url: str, reason: str, **fields: str) -> dict[str, Any]:
        return {}

    def add_sent(self, url: str, **fields: str) -> dict[str, Any]:
        return {}

    def add_question(self, question: str, language: str, vacancy: dict[str, str]) -> dict[str, Any]:
        return {}


def real_ports(*, dry_run: bool, cfg: RunConfig) -> Ports:
    if not dry_run:
        return Ports(
            client=RoveClient(),
            read_quota=reuse_recent(read_quota),
            run_claude=run_claude,
            notify=notify,
            keep_awake=keep_awake,
            hibernate_if_idle=lambda: hibernate_if_idle(cfg.min_idle_minutes),
            candidate_profile=_candidate_profile,
            indeed_cvs=prepare_indeed_cvs,
            contact=_contact,
            applicant_answers=answers_mod.load_applicant_answers,
            ensure_chrome=ensure_chrome,
            ensure_claude_app=ensure_claude_app,
        )

    def fake_claude(prompt: str) -> ClaudeResult:
        print(f"[dry-run] prompt de {len(prompt)} caracteres, no se llama a Claude")
        if "VACANTES:" in prompt:
            print(prompt[prompt.index("VACANTES:") : prompt.index("FORMATO DE RESPUESTA")])
        return ClaudeResult(ok=True, text='{"outcomes": []}')

    return Ports(
        client=_ReadOnlyClient(),
        read_quota=read_quota,
        run_claude=fake_claude,
        notify=lambda title, message: print(f"[dry-run] aviso: {title} — {message}"),
        keep_awake=contextlib.nullcontext,
        hibernate_if_idle=lambda: False,
        candidate_profile=_candidate_profile,
        indeed_cvs=prepare_indeed_cvs,
        contact=_contact,
        applicant_answers=answers_mod.load_applicant_answers,
        progress_dir=Path(tempfile.mkdtemp(prefix="rove-nightly-dry-")),
    )
