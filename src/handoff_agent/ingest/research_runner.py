"""Take one job from the queue and research that person.

The Slack profile feeds the research: the real name, a company parsed from the
title and, best of all, a company domain from a work email. The panel can also
hand the agent more than a correction (`panel_ayudar_research`, migration 0008):
a company name override, extra links, and free-text notes, on top of the
domain override `panel_corregir_web` (0007) already offered. Company priority
is override > Slack title > whatever is already stored; domain priority is
unchanged (override > work email > guessed by research/gather.py). Both
overrides are trusted input -- research/gather.py only ever verifies a domain
or a link it had to guess or was handed unvetted. System stops and a dead
token hand the job back untouched and propagate -- they need a person, not a
retry.

People found by the target-account radar (`li:<linkedin_id>`, reason
`radar`) have no Slack profile: Slack is not asked about them, and the domain
of their target account (stored in `prospects.company_domain` by
accounts/decisor.py) is trusted like an override.

`queue.complete`/`fail`/`give_up`/`release` are guarded so they only ever
change the job this worker actually claimed (see queue.py's started_at
check). If `reclaim_stale()` handed the job to a second worker while this one
was still mid-research, those calls come back as a no-op (None/False here).
That must never be reported as "reintento" or "hecho" -- the job is not ours
to report on any more, so the status is "descartado" instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .. import db
from ..delivery import sms
from ..delivery.deliver import deliver_for
from ..research import worker
from ..slack_client import SlackAuthFailed, SlackUnavailable, SlackUserNotFound
from . import queue
from .profile_hints import company_from_title, domain_from_email

logger = logging.getLogger(__name__)

# Estados de ResearchOutcome que dejaron un dossier entregable. "omitido" (bot,
# descartado, dossier aún vigente) no trae una versión nueva que anunciar.
DELIVERABLE_STATUSES = ("investigado", "incompleto")


def _prospect_overrides(slack_user_id: str) -> dict | None:
    """Todo lo que ya vive en `prospects` para esta persona: lo que guardó un
    research anterior (nombre, empresa) y lo que el panel fijó a mano
    (`panel_corregir_web`/`panel_ayudar_research`, migraciones 0007 y 0008).
    Una sola lectura, no cuatro: se pide junto para no ir y volver a la base
    por cada override. None si la persona todavía no existe -- para alguien
    nuevo no hay fila, y por tanto no hay overrides ni nada guardado."""
    return db.fetch_one(
        "select full_name, company_name, company_domain, company_domain_override, "
        "company_name_override, research_links, research_notes "
        "from prospects where slack_user_id = %s",
        (slack_user_id,),
    )


# Los mensajes de la persona que entran como contexto del research: como mucho
# los últimos 5, de las últimas 48 h, y cada uno recortado (un mensaje pegado
# de un documento no debe inflar el prompt).
MAX_MENSAJES = 5
HORAS_MENSAJES = 48
MAX_CHARS_MENSAJE = 2_000
# Una respuesta en un hilo ("we need the same") no dice nada sin el mensaje al
# que contesta, así que va con él delante, recortado: es contexto, no lo que se
# investiga, y no debe comerse el prompt.
MAX_CHARS_PRINCIPAL = 500


def _con_principal(texto: str, principal: str | None, autor_propio: bool) -> str:
    """El texto de una respuesta con el principal de su hilo delante. Se dice de
    quién es el principal porque la síntesis puntúa "necesidad_declarada" con lo
    que la persona pide en SUS mensajes: la necesidad de otro miembro no puede
    pasar por suya. Todo sigue siendo texto de terceros y va entero dentro de la
    misma valla `mensajes` que el resto (research/synthesize.py)."""
    if not principal or not principal.strip():
        return texto
    principal = " ".join(principal.split())
    if len(principal) > MAX_CHARS_PRINCIPAL:
        principal = principal[: MAX_CHARS_PRINCIPAL - 3].rstrip() + "..."
    de_quien = "their own earlier post" if autor_propio else "a post by another member"
    return f'(in reply to {de_quien}: "{principal}")\n{texto}'


def _person_messages(slack_user_id: str) -> tuple[str, ...]:
    """Lo que esta persona escribió hace poco en la comunidad, del más antiguo
    al más reciente. Los ignorados (ruido del lector) y los mensajes sin texto
    no cuentan. Sin mensajes devuelve () y el research queda como siempre.

    Si un mensaje es una respuesta en un hilo (`thread_ts` distinto de su `ts`,
    migración 0032), lleva delante el texto del principal ("in reply to: ..."),
    también si el principal es viejo (`archivado`), pero no si es `ignorado`:
    la misma regla que usa el detector de señales para el contexto del hilo."""
    rows = db.fetch_all(
        """
        select left(recientes.text, %s) as text, principal.text as principal,
               principal.user_id = recientes.user_id as autor_propio
        from (
            select channel_id, ts, thread_ts, user_id, text from slack_messages
            where user_id = %s and status <> 'ignorado'
              and btrim(coalesce(text, '')) <> ''
              and ts::numeric > extract(epoch from now()) - %s * 3600
            order by ts::numeric desc
            limit %s
        ) recientes
        left join slack_messages principal
          on recientes.thread_ts is not null and recientes.thread_ts <> recientes.ts
         and principal.channel_id = recientes.channel_id
         and principal.ts = recientes.thread_ts
         and principal.status <> 'ignorado'
        order by recientes.ts::numeric
        """,
        (MAX_CHARS_MENSAJE, slack_user_id, HORAS_MENSAJES, MAX_MENSAJES),
    )
    return tuple(
        _con_principal(row["text"], row["principal"], bool(row["autor_propio"])) for row in rows
    )


@dataclass(frozen=True)
class RunResult:
    # limitado | hecho | omitido | reintento | fallido | detenido | descartado
    status: str
    slack_user_id: str | None = None
    detail: str | None = None


def _discarded(job: dict, transition: str, uid: str, detail: str) -> RunResult:
    logger.warning(
        "run_next_job: la tarea %s ya no era nuestra al %s (reclamada por otro worker)",
        job["id"],
        transition,
    )
    return RunResult("descartado", uid, detail)


def _retry_or_fail(job: dict, uid: str, error: str) -> RunResult:
    status = queue.fail(job, error)
    if status is None:
        return _discarded(job, "reintentar", uid, error)
    return RunResult("fallido" if status == "fallido" else "reintento", uid, error)


def run_next_job(reader) -> RunResult | None:
    terminadas, tope = queue.finished_last_hour(), queue.hourly_limit()
    if terminadas >= tope:
        return RunResult("limitado")
    # Las tareas de un evento (0042) dejan libre la última parte del tope de la hora:
    # un lote de cientos no puede dejar sin sitio a quien escribe hoy.
    job = queue.claim_next(incluir_evento=terminadas < tope - queue.reserva_evento())
    if job is None:
        return None
    uid = job["slack_user_id"]
    del_radar = uid.startswith(queue.PREFIJO_LINKEDIN)

    try:
        # Una persona del radar no tiene perfil de Slack que leer: preguntar
        # por 'li:...' solo gastaría una llamada para oír user_not_found.
        profile = None if del_radar else reader.user_profile(uid)
    except SlackAuthFailed:
        queue.release(job)
        raise
    except SlackUserNotFound:
        # Sin perfil de Slack (se fue del workspace, o la persona se creó a
        # mano): se investiga con lo que ya hay guardado, en vez de reintentar
        # algo que nunca va a aparecer. Si no hay nada guardado, research_person
        # levanta ValueError más abajo y el job se da por perdido.
        profile = None
    except SlackUnavailable as exc:
        return _retry_or_fail(job, uid, str(exc))

    if profile is not None and (profile.is_bot or profile.deleted):
        reason = "bot o usuario eliminado"
        if not queue.complete(job, {"estado": "omitido", "motivo": reason}):
            return _discarded(job, "completar", uid, reason)
        return RunResult("omitido", uid, reason)

    overrides = _prospect_overrides(uid)
    if profile is not None:
        full_name = profile.real_name or None
        title_company = company_from_title(profile.title)
        email_domain = domain_from_email(profile.email)
    else:
        full_name = overrides["full_name"] if overrides else None
        title_company = None
        email_domain = None
    # Empresa: lo que alguien fijó a mano en el panel gana siempre -- lo puso
    # después de ver un título de Slack ambiguo o vacío. Sin override, el
    # título manda; sin ninguno de los dos (o sin perfil de Slack), lo que ya
    # había guardado un research anterior.
    company = (
        (overrides["company_name_override"] if overrides else None)
        or title_company
        or (overrides["company_name"] if overrides else None)
    )
    domain = (overrides["company_domain_override"] if overrides else None) or email_domain
    if del_radar and not domain and overrides:
        # El dominio de una persona del radar es el de su cuenta objetivo, que
        # dio de alta una persona: tan de fiar como un override. Fuera del
        # radar, company_domain es lo que adivinó un research anterior y no lo es.
        domain = overrides["company_domain"]
    extra_links = tuple((overrides["research_links"] if overrides else None) or ())
    notes = overrides["research_notes"] if overrides else None
    try:
        outcome = worker.research_person(
            full_name,
            company,
            domain,
            slack_user_id=uid,
            # Un job manual ("Investigar más" del panel o de la tarjeta) tiene
            # que forzar aunque el dossier siga vigente -- si no, siempre
            # termina en "omitido: dossier vigente" y el botón no hace nada.
            force=(job["reason"] == "manual"),
            extra_links=extra_links,
            notes=notes,
            mensajes=_person_messages(uid),
            # El perfil ya está leído aquí arriba: su correo se guarda para poder
            # crear el contacto en HubSpot sin duplicarlo (0035). Hasta ahora solo
            # se usaba para deducir el dominio y se descartaba.
            email=profile.email if profile is not None else None,
        )
    except worker.SYSTEM_STOPS:
        queue.release(job)
        raise
    except ValueError as exc:  # ni nombre ni empresa: no hay a quién investigar
        if not queue.give_up(job, str(exc)):
            return _discarded(job, "dar por perdida", uid, str(exc))
        return RunResult("fallido", uid, str(exc))
    except Exception as exc:  # noqa: BLE001 - se reintenta con espera
        return _retry_or_fail(job, uid, f"{type(exc).__name__}: {exc}")

    if not queue.complete(
        job,
        {
            "estado": outcome.status,
            "version": outcome.version,
            "coste_usd": str(outcome.cost_usd),
            "motivo": outcome.reason,
            "empresa": company,
            "dominio": domain,
        },
    ):
        return _discarded(job, "completar", uid, outcome.status)

    # La investigación ya quedó pagada y guardada (complete() ya corrió), así
    # que cualquier fallo de entrega -- Slack caído, Twilio caído, un error de
    # base de datos, un bug -- se registra y se traga: nunca puede convertir
    # un research terminado en un reintento o un fallo. El SMS de la Task 7
    # corre dentro de la misma protección, justo después de la tarjeta, y
    # solo cuando la tarjeta de verdad salió con banda alta.
    if outcome.status in DELIVERABLE_STATUSES and outcome.version:
        try:
            # El motivo de la tarea viaja hasta la tarjeta: no es lo mismo alguien que
            # acaba de entrar que alguien que pidió algo en un canal.
            band = deliver_for(outcome.prospect_id, reader, reason=job["reason"])
            if band == "alta":
                # Un research pedido a mano es motivo para repetir el aviso; uno
                # automático no (una tarjeta y un SMS por persona y plazo, 0040).
                sms.maybe_send(outcome.prospect_id, band, forzar=job["reason"] == "manual")
        except Exception:
            # logger.exception ya evita que ruff lo marque como "except" ciego.
            logger.exception("run_next_job: la entrega falló tras completar la tarea %s", job["id"])

    return RunResult("hecho", uid, outcome.status)
