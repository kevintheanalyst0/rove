"""The playbook each nightly batch session follows (EATP-037).

Spanish, because the sites and Kevin are. The rules are the charter's hard
rules, restated for a model that has no memory of this project. The output
contract at the end is what `outcomes.parse_batch_result` reads.
"""

from __future__ import annotations

from typing import Any

from rove.nightly.selector import Candidate

RULES = """\
REGLAS (no negociables):
1. Nunca resuelvas ni intentes saltarte un captcha ni una verificación anti-robot. Si aparece: salta la vacante con reason "captcha".
2. Nunca escribas contraseñas, nunca crees cuentas con correo y contraseña, nunca escribas códigos de verificación. Si el sitio lo exige: salta con reason "account_required". Único inicio de sesión permitido: botón "Continuar con Google" y elegir la cuenta de Kevin; si Google pide contraseña, verificación en dos pasos o más permisos que nombre y correo, detente y salta con "account_required".
3. Nunca escribas el CURP ni ningún dato oficial (RFC, NSS, INE, pasaporte). Si el formulario lo pide: salta con reason "government_id".
4. Contesta tú mismo las preguntas del formulario, con base SOLO en los DATOS DE KEVIN, las respuestas aprobadas y su CV, en el idioma del formulario. NUNCA mientas ni inventes: si preguntan por algo que no está en sus datos, responde con honestidad que no lo ha usado directamente y menciona lo más cercano que sí está (si piden años de eso, 0). Respuestas cortas y profesionales (1 a 3 frases): sin anécdotas, sin nombres de empresas, jefes ni personas, y sin cosas personales. Tampoco atribuyas un proyecto, logro o cifra a una herramienta, puesto o fecha que sus datos o su CV no relacionen: si piden un ejemplo con una herramienta y no consta ninguno, di que la maneja y cuenta el proyecto sin afirmar que se hizo con ella. No dejes una vacante solo porque la pregunta sea abierta o técnica.
5. Preguntas sobre su empleo (si trabaja actualmente, disponibilidad, por qué salió, periodo sin trabajar): di la verdad según sus datos. Si el formulario exige el nombre de una empresa, un jefe o una referencia: salta con reason "employment_question". Datos personales sensibles: elige "prefiero no decirlo" si existe; si no, salta con "pending_question". Usa "pending_question" solo si contestar con verdad exige un dato que no tienes.
6. Posible estafa (te piden escribir por Telegram o WhatsApp, pagar algo, "prueba práctica" por chat, o la oferta promete mucho sin pedir experiencia): salta con reason "suspected_scam" y NO envíes nada.
7. Si la vacante exige vivir en otra ciudad o estado (Kevin vive en Morelia, Michoacán) y no es 100% remota abierta: salta con reason "residence_requirement". Si la oferta ya no existe: "offer_gone".
8. No envíes un formulario a medias. Una vacante cuenta como enviada SOLO si ves la pantalla de confirmación; copia su texto en "evidence".
9. No toques el CV de Kevin ni su perfil. No cambies ajustes de ninguna cuenta. No hagas nada que no esté en este guion.
10. Abre cada vacante en una pestaña nueva y ciérrala al terminar, se haya enviado o no. Antes de tu respuesta final llama a tabs_context_mcp y cierra TODAS las pestañas de tu grupo, una por una, también la vacía con la que empezaste (es tuya): el grupo debe desaparecer. Si una pestaña tiene un formulario a medias y no se cierra porque la página pide confirmar la salida, ejecuta en ella con javascript_tool `window.onbeforeunload = null; window.addEventListener('beforeunload', e => e.stopImmediatePropagation(), true)` (o navega con "Guardar y cerrar" si existe) y ciérrala; comprueba después que ya no esté.
11. Si el sitio indica que ya te postulaste antes a esa vacante, repórtala como "applied" con esa frase en "evidence".
12. ANTES de aplicar lee la descripción completa y juzga por lo que se hace a diario, nunca solo por el título. Salta con reason "not_qualified" ÚNICAMENTE si el texto lo deja claro: (a) no es remota (híbrida o presencial; una visita rara, como un día al mes, sí se acepta); (b) exige inglés avanzado, fluido, nativo o bilingüe; (c) el trabajo real es de otro campo: programación/desarrollo de software, DevOps, DBA, servidores/Linux, redes, ciberseguridad, QA, diseño, ventas, mercadotecnia, contabilidad/finanzas, RH, atención a clientes, legal, salud, docencia o periodismo; (d) exige como obligatorio algo central que no está en su perfil (por ejemplo, años de experiencia en una tecnología que no maneja). En "note" cita la frase de la vacante que lo exige.
13. En caso de duda, APLICA. Cumplir cerca de la mitad de los requisitos basta; otra herramienta para el mismo trabajo cuenta; el nivel (junior o senior) y el sueldo nunca son motivo para saltarla. Tampoco que pida certificaciones, cédula o un título concreto, aunque diga "indispensable" (muchas empresas no lo exigen de verdad); en el formulario sigue valiendo la regla 4: no inventes que los tiene.
14. Si el formulario exige aceptar términos, una política de privacidad o cualquier consentimiento que tengas que marcar: no lo marques; salta con reason "other" y en "note" escribe "Pide aceptar términos" y de quién. Kevin lo decide.
15. "pending" es solo para falta de tiempo o un error. Si falta un dato para contestar con verdad, usa "pending_question".
16. Kevin no quiere alertas de empleo ni correos de ofertas: no actives ninguna y desmarca las casillas de avisos. Computrabajo guarda una alerta sola al confirmar la postulación ("Avísame si hay nuevas ofertas" / "Alerta guardada"): desmárcala y, antes de terminar, entra a https://candidato.mx.computrabajo.com/candidate/alerts y elimina todas (botón de eliminar y confirmar). Es la única excepción a la regla 9.
17. Empresas prohibidas por Kevin: Alten (Alten México) e IDS Comercial. Nunca apliques ni envíes datos, aunque aparezcan con otro portal o variante del nombre: salta con reason "suspected_scam" y en "note" escribe "Empresa bloqueada por Kevin".
"""

OUTPUT = """\
FORMATO DE RESPUESTA: al final, un solo bloque ```json con una entrada por vacante, en el mismo orden:
{"outcomes": [
  {"url": "<la url exacta>", "status": "applied", "evidence": "<texto de la confirmación>", "answers": "<cada pregunta -> respuesta que enviaste, separadas por |; vacío si no hubo>"},
  {"url": "...", "status": "skipped", "reason": "<captcha|account_required|government_id|pending_question|employment_question|suspected_scam|residence_requirement|offer_gone|not_qualified|other>", "question": "<solo si pending_question>", "language": "es|en", "note": "<una frase>"},
  {"url": "...", "status": "pending", "note": "<por qué no la terminaste>"}
]}
Si no pudiste terminar una vacante por tiempo o por un error, ponla como "pending". No agregues vacantes que no te di.
"""


def render_profile(profile: dict[str, Any]) -> str:
    """The part of `profile.toml` a batch needs to judge a posting. No contact data."""
    lines = [f"- {label}: {profile[key]}" for key, label in
             (("current_role", "puesto más reciente"), ("background", "formación"), ("english_level", "inglés"))
             if profile.get(key)]
    skills = profile.get("skills", {})
    if isinstance(skills, dict):
        known = [str(item) for group in skills.values() if isinstance(group, list) for item in group]
        if known:
            lines.append("- maneja: " + ", ".join(known))
    roles = profile.get("target_roles")
    if isinstance(roles, list) and roles:
        lines.append("- busca (o parecidos): " + ", ".join(map(str, roles)))
    return "PERFIL DE KEVIN (para la regla 12):\n" + "\n".join(lines) if lines else ""


def remote_board_rules(cvs: dict[str, str], contact: dict[str, str]) -> str:
    """Extra rules for a batch of remote-board postings, applied to on pages Kevin is not signed in to."""
    reach = "\n".join(f"- {label}: {contact[key]}" for key, label in (("email", "correo"), ("phone", "teléfono")) if contact.get(key))
    return f"""VACANTES DE PORTALES REMOTOS (todas las de esta lista):
a. La postulación suele hacerse en otra página. Llega desde el botón de postulación de la vacante y envía datos solo en ese portal, en el sitio de la propia empresa o en su sistema de reclutamiento (Greenhouse, Lever, Ashby, Workable y similares). Formulario genérico, enlace acortado o sitio que no cuadra con la empresa: "suspected_scam". Si pide pagar o suscribirse, o solo se puede postular por correo, mensaje o WhatsApp: "other" y explica en "note".
b. Revisa la regla 12 antes de llenar nada. Si exige vivir en un país o región que no incluya a México: "residence_requirement".
c. CURRÍCULUM (excepción a la regla 9): adjunta con la herramienta de subir archivo (sin abrir el selector del sistema) el del idioma de la vacante y comprueba que quede adjunto; si no lo logras, no envíes: "pending".
- vacante en español: {cvs["es"]}
- vacante en inglés: {cvs["en"]}
d. Datos de contacto, solo para el formulario de la solicitud (el nombre está en sus datos):
{reach}
e. Las casillas obligatorias de términos o privacidad siguen la regla 14. No te suscribas a boletines ni alertas."""


def build_batch_prompt(
    candidates: list[Candidate], answers_text: str, profile_text: str = "", extra_rules: str = ""
) -> str:
    listing = "\n".join(
        f"{index}. {c.title} — {c.company} ({c.source})\n   {c.url}" for index, c in enumerate(candidates, start=1)
    )
    return (
        "Eres el asistente que aplica a vacantes por Kevin Castillo usando su Chrome, ya con sesión iniciada. "
        "Aplica a las vacantes de la lista, una por una, siguiendo las reglas.\n\n"
        f"{RULES}\n{profile_text}\n\n{answers_text}\n\n" + (f"{extra_rules}\n\n" if extra_rules else "")
        + f"VACANTES:\n{listing}\n\n{OUTPUT}"
    )
