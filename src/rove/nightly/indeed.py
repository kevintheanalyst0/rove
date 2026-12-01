"""Indeed for the nightly runner (EATP-037, added 2026-11-28).

Rove does not scrape Indeed, so there is no inbox to pick from: one Claude batch searches Indeed in
Kevin's own signed-in Chrome, restricted to its quick-apply filter, and applies under the same rules as
the other sites. Indeed lets each application carry its own file, so the batch attaches the CV in the
vacancy's language. A captcha is never solved: the vacancy goes to Kevin's skipped list.

What was handled is remembered locally (`indeed_history.jsonl`), since there is no inbox entry to mark.
Anything not reported as finished is simply not remembered and may be tried another night.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from rove.nightly.client import RoveClient
from rove.nightly.outcomes import (
    NEVER_WORKS,
    Outcome,
    Recorded,
    extract_json,
    parse_batch_result,
)
from rove.nightly.prompt import RULES
from rove.nightly.skipped import SkipReason

HISTORY_FILE = "indeed_history.jsonl"
QUERIES = (
    "analista de datos",
    "data analyst",
    "power bi",
    "analista de business intelligence",
    "analista de reportes",
    "analista de planeacion",
    "auxiliar administrativo",
    "asistente administrativo",
    "analista administrativo",
    "capturista de datos",
    "analista de compras",
    "analista de logistica",
    "sql",
    "analista de inventarios",
)
ANTI_ROBOT_WORDS = re.compile(
    r"cloudflare|captcha|anti-?robot|security check|verificaci[oó]n (adicional|de seguridad)", re.IGNORECASE
)
EXCLUDED = "call center o atención a clientes, soporte, ventas, mercadotecnia, contabilidad o nómina, recursos humanos o reclutamiento"


def canonical_url(url: str) -> str | None:
    """`https://mx.indeed.com/viewjob?jk=<id>` for any Indeed link that names a posting, else `None`."""
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https") or not (parts.netloc == "indeed.com" or parts.netloc.endswith(".indeed.com")):
        return None
    query = parse_qs(parts.query)
    key = (query.get("jk") or query.get("vjk") or [""])[0]
    return f"https://mx.indeed.com/viewjob?jk={key}" if key.isalnum() else None


def _entries(text: str) -> list[Any]:
    data = extract_json(text or "")
    entries = data.get("outcomes", []) if isinstance(data, dict) else data if isinstance(data, list) else []
    return entries if isinstance(entries, list) else []


def blocked_by_captcha(text: str) -> bool:
    """An anti-robot check kept the session from searching or using Indeed. The session says so in
    `search_blocked` (it may have seen no vacancy at all, so there is no entry to carry it), or
    reports a captcha against something that is not a posting; `parse_result` drops those, so they
    are detected here. A captcha on one posting is not a block: it goes to Kevin's list.

    If the session left the flag out and reported nothing, its own words decide."""
    data = extract_json(text or "")
    flag = data.get("search_blocked") if isinstance(data, dict) else None
    entries = _entries(text)
    if flag is True or any(
        isinstance(raw, dict) and raw.get("reason") == SkipReason.CAPTCHA.value
        and canonical_url(str(raw.get("url", ""))) is None
        for raw in entries
    ):
        return True
    return flag is None and not entries and bool(ANTI_ROBOT_WORDS.search(text or ""))


def load_history(path: Path) -> set[str]:
    urls: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                urls.add(json.loads(line)["url"])
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
    return urls


def build_prompt(
    limit: int, handled: set[str], answers_text: str, profile_text: str, cvs: dict[str, str], sent: list[str] | None = None
) -> str:
    done = "\n".join(sorted(handled)[-200:]) or "(ninguna)"
    elsewhere = "\n".join((sent or [])[:150]) or "(ninguna)"
    searches = "\n".join(f"- https://mx.indeed.com/jobs?q={q.replace(' ', '+')}&l=Remoto&iafilter=1&sort=date" for q in QUERIES)
    return f"""Eres el asistente que aplica a vacantes por Kevin Castillo en Indeed, usando su Chrome, ya con sesión iniciada.
Busca vacantes remotas en estas búsquedas (todas con el filtro de postulación rápida), en orden, y aplica como máximo a {limit}:
{searches}

Cuenta para ese máximo cada vacante que intentes. No intentes vacantes de: {EXCLUDED}. Evita empresas que publican muchísimas vacantes iguales.
No repitas ninguna de las ya atendidas (identificadas por su jk) ni las que Indeed marque como ya postuladas:
{done}

Tampoco apliques a un puesto y empresa que ya se envió, aunque fuera en otro portal:
{elsewhere}

CURRÍCULUM (excepción a la regla 9, solo en Indeed): en el paso "Agrega un CV" de cada solicitud sube y selecciona el archivo del idioma de la vacante, y comprueba que quede seleccionado antes de continuar:
- vacante en español: {cvs["es"]}
- vacante en inglés: {cvs["en"]}
Usa la herramienta de subir archivo sobre el campo de archivo; no abras el selector de archivos del sistema. Si no logras adjuntar el archivo correcto, no envíes: déjala como "pending" y explica por qué.

Si aparece un captcha o verificación anti-robot en cualquier momento: no lo resuelvas; repórtala con reason "captcha" y sigue con otra. Si el captcha impide usar Indeed por completo, termina y reporta lo que tengas, incluidas las vacantes que viste y te interesaban con reason "captcha".
No actives alertas por correo ni aceptes ofertas adicionales de Indeed.

{RULES}
{profile_text}

{answers_text}

FORMATO DE RESPUESTA: al final, un solo bloque ```json con una entrada por cada vacante que intentaste.
"search_blocked" es obligatorio: true si una verificación anti-robot te impidió ver alguna búsqueda o usar Indeed (aunque no hayas visto ninguna vacante), false si no. Un captcha en una sola vacante no cuenta: va en su entrada.
{{"search_blocked": false, "outcomes": [
  {{"url": "https://mx.indeed.com/viewjob?jk=<id>", "title": "<puesto>", "company": "<empresa>", "status": "applied", "evidence": "<texto de la confirmación>", "answers": "<pregunta -> respuesta, separadas por |; y el CV adjuntado>"}},
  {{"url": "...", "title": "...", "company": "...", "status": "skipped", "reason": "<captcha|account_required|government_id|pending_question|employment_question|suspected_scam|residence_requirement|offer_gone|not_qualified|other>", "question": "<solo si pending_question>", "language": "es|en", "note": "<una frase>"}},
  {{"url": "...", "title": "...", "company": "...", "status": "pending", "note": "<por qué no la terminaste>"}}
]}}
"""


def parse_result(text: str, handled: set[str]) -> list[tuple[Outcome, str, str]]:
    """(outcome, title, company) for every new Indeed vacancy reported, validated like any other batch.
    Nothing reported is dropped, even past the batch size: an application that was really sent must be
    remembered, and a vacancy judged unfit should not be read again."""
    found: dict[str, dict[str, Any]] = {}
    for raw in _entries(text):
        if not isinstance(raw, dict):
            continue
        url = canonical_url(str(raw.get("url", "")))
        if url and url not in handled and url not in found:
            found[url] = {**raw, "url": url}
    urls = list(found)
    outcomes = parse_batch_result(json.dumps({"outcomes": [found[u] for u in urls]}), urls)
    return [(o, str(found[o.url].get("title", ""))[:300], str(found[o.url].get("company", ""))[:300]) for o in outcomes]


def record(
    client: RoveClient, entries: list[tuple[Outcome, str, str]], history: Path, at: datetime
) -> Recorded:
    """Remember finished vacancies locally and put what needs Kevin on his lists. A failed call is
    collected in `errors`, never raised."""
    recorded = Recorded()
    for outcome, title, company in entries:
        if outcome.status == "pending":
            recorded.pending.append(outcome)
            continue
        history.parent.mkdir(parents=True, exist_ok=True)
        with history.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "at": at.isoformat(), "url": outcome.url, "title": title, "company": company,
                "status": outcome.status, "reason": outcome.reason.value if outcome.reason else None,
                "evidence": outcome.evidence, "note": outcome.note, "answers": outcome.answers,
            }, ensure_ascii=False) + "\n")
        try:
            if outcome.status == "applied":
                recorded.applied.append(outcome)
                client.add_sent(outcome.url, title=title, company=company, source="indeed", answers=outcome.answers)
            elif outcome.reason in NEVER_WORKS:
                recorded.dismissed.append(outcome)
            elif outcome.reason == SkipReason.NOT_QUALIFIED:
                recorded.not_qualified.append(outcome)
            elif outcome.reason == SkipReason.PENDING_QUESTION:
                client.add_question(outcome.question or "", outcome.language,
                                    {"url": outcome.url, "title": title, "company": company})
                recorded.questions.append(outcome)
            else:
                client.add_skipped(outcome.url, (outcome.reason or SkipReason.OTHER).value,
                                   title=title, company=company, source="indeed", note=outcome.note)
                recorded.for_kevin.append(outcome)
        except httpx.HTTPError as exc:
            recorded.errors.append(f"{outcome.url}: {exc}")
    return recorded
