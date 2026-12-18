"""Herramientas de ESCRITURA del MCP remoto: lo que una persona del equipo puede hacer,
de viva voz, sobre lo que el agente encontró. Marcar a alguien como contactado y decir
cómo fue, decir que ya contestó, descartar, posponer un aviso rojo, apuntar una nota,
corregir lo que el research no supo, volver a investigar, marcar un cliente, cambiar
los canales vigilados y apuntar con quién habló en un evento. Lo mismo que los botones
de Slack y el panel, y nada más.

Se registran en `mcp_remoto.py` junto a las de lectura (que siguen sin poder escribir:
corren en una transacción `READ ONLY`) a partir de `HERRAMIENTAS`. Aquí cada una pasa por
`_escribir`, el único camino a la base, que impone en este orden:

1. Quién llama. La identidad (correo y sufijo del token) la fija la puerta
   (`mcp_identidad`); sin ella la herramienta falla antes de tocar nada.
2. Que ese correo esté en `panel_users` (`_mcp_exigir_panel`, migración 0024). Va antes
   de buscar a la persona, para que un correo ajeno no pueda averiguar quién existe.
3. El tope diario de escrituras por persona (`mcp_escrituras_por_dia`), aparte del tope
   general de llamadas. Un candado de la base serializa a quien llama dos veces a la vez,
   así que no se cuela ninguna por encima.
4. La escritura, que la hace una función SQL `mcp_*` (migraciones 0024, 0025 y 0062) con
   el correo como primer argumento. Replican lo que hacen el panel y los botones de
   Slack, sentencia a sentencia. Nada de SQL de escritura vive aquí salvo la auditoría.
5. La auditoría: una fila `mcp_escritura` en `agent_actions` con quién, qué herramienta y
   el antes y el después. Va en LA MISMA transacción que el cambio: o quedan las dos cosas
   o ninguna. Nunca lleva el token (esta capa ni siquiera lo conoce).

Dos cosas más que valen para todas:

- **La persona se dice por su nombre.** Se resuelve DENTRO de la transacción, después de
  comprobar el acceso (`mcp_ingles.resolver_persona`, en modo estricto). Si el nombre
  lleva a varias, a ninguna, o a una sola que solo casa a medias (un trozo de palabra, o
  la empresa), no se escribe nada ni queda auditoría: la herramienta devuelve las
  candidatas para que el asistente pregunte (`_Directa`).
- **Lo de los mensajes directos.** Si quien llama no está en `dm_historial_emails`
  (`mcp_ingles.ve_dms`), nada de lo que devuelve una herramienta sale de un DM, y lo que
  hace tampoco toca lo que sale de uno más allá de lo que haría sin saberlo.

Todo lo que ve el asistente está en inglés: nombres, parámetros, descripciones, claves,
valores (la base guarda `contactado`; aquí se dice `contacted`) y errores.

Lo que NO hay y no debe haber: borrar, tocar el interruptor de emergencia ni los
presupuestos, publicar en Slack o mandar un mensaje a nadie.
`tests/test_mcp_escritura.py` lo vigila (lista blanca de herramientas, de importaciones
y de SQL de este módulo).
"""

from __future__ import annotations

import functools
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import canales, db, mcp_identidad, mcp_ingles
from .config import load_settings

logger = logging.getLogger(__name__)

ACCION = "mcp_escritura"
TOPE_POR_DEFECTO = 100
NOTA_MAXIMA = 500
NOTA_EVENTO_MAXIMA = 4000
MOTIVO_MAXIMO = 500
HORAS_MAXIMAS = 72
MAX_CANDIDATOS = 8

# Lo que `set_person_status` deja poner. 'contacted' y 'discarded' tienen su propia
# herramienta (cierran avisos y guardan el resultado); 'research_incomplete' lo decide el
# research, no una persona.
ESTADOS_A_MANO = {e: mcp_ingles.ESTADOS[e] for e in ("nuevo", "investigado", "cliente")}
MOTIVOS_DE_DESCARTE = {"no_califica": "not_qualified", "descartar": "other"}
BORRABLES = ("company", "website", "links", "notes")

# Canales vigilados: la clave de config de la migración 0016. El formato y el máximo
# viven en `canales`, que también los usa la lectura.
CLAVE_CANALES = "slack_channel_ids"

_ID_SLACK = re.compile(r"^[UW][A-Z0-9]+$")

PERSONA = Annotated[
    str,
    Field(
        description="Person's full name, the person_id returned by another tool, or "
        "their Slack user id. Example: 'Ada Ruiz'. A partial name or a company name is "
        "not enough to change someone: the tool then returns the candidate to confirm."
    ),
]
SIGUE_RESEARCH = "get_person in a few minutes to read the new dossier."
SIGUE_DESCARTADA = "set_person_status with status='researched' first, then research_person_again."


@dataclass
class Resultado:
    """Lo que devuelve una operación de escritura a `_escribir`."""

    respuesta: dict  # lo que ve Claude
    cambio: dict  # el antes y el después, para la auditoría
    estado: dict = field(default_factory=dict)  # lo que quedó guardado (columna `result`)
    prospect_id: str | None = None
    clave: str | None = None


def _valor(cur, clave: str) -> object:
    """Un valor de config, leído con el cursor de la transacción en curso.

    No se usa `db_config.value`: pide su propia conexión al pool, y una escritura que ya
    tiene una abierta (la de la transacción) se quedaría esperando otra; con varias
    escrituras a la vez el pool se agotaría y todas esperarían a todas."""
    cur.execute("select value from config where key = %s", (clave,))
    fila = cur.fetchone()
    return fila["value"] if fila else None


def _tope(cur) -> int:
    valor = _valor(cur, "mcp_escrituras_por_dia")
    if isinstance(valor, bool) or not isinstance(valor, int | float):
        return TOPE_POR_DEFECTO
    return max(0, int(valor))


def _exigir_tope(cur, email: str, sufijo: str) -> None:
    zona = mcp_identidad.zona_desde(_valor(cur, "zona_horaria"))
    hoy = datetime.now(zona).date().isoformat()
    cur.execute(
        """
        select count(*) as n from agent_actions
         where action = %(accion)s
           and payload ->> 'email' = %(email)s
           and (created_at at time zone %(zona)s)::date = %(hoy)s::date
        """,
        {"accion": ACCION, "email": email, "zona": zona.key, "hoy": hoy},
    )
    hechas = cur.fetchone()["n"]
    tope = _tope(cur)
    if hechas >= tope:
        logger.warning("mcp: tope de escrituras alcanzado (%s ...%s)", email, sufijo)
        raise ToolError(
            f"daily write limit reached ({tope} changes per person per day); "
            "reads still work, and writes resume tomorrow"
        )


def _error_de_base(exc: psycopg.Error, email: str, sufijo: str) -> ToolError:
    """Traduce un fallo de la base a un error que Claude pueda leer, sin filtrar nada más."""
    if isinstance(exc, psycopg.errors.RaiseException):
        mensaje = exc.diag.message_primary or "the change was rejected"
        if mensaje == "not authorized":
            logger.warning(
                "mcp: escritura rechazada, correo fuera del panel (%s ...%s)", email, sufijo
            )
            return ToolError(
                "not authorized: the owner of this token is not on the panel team, "
                "so it cannot change anything"
            )
        return ToolError(mensaje)
    logger.error("mcp: fallo de la base en una escritura: %s", type(exc).__name__)
    return ToolError("the database could not save the change; nothing was changed")


def _escribir(herramienta: str, operacion: Callable[[Any, str], Resultado]) -> dict:
    """El único camino a la base de las herramientas de escritura (ver la cabecera)."""
    email, sufijo = mcp_identidad.identidad()
    try:
        with db.transaction() as cur:
            # 1. Autorización, antes que nada: un correo ajeno no averigua nada.
            cur.execute("select public._mcp_exigir_panel(%s)", (email,))
            # 2. Un candado por persona: dos llamadas a la vez no se cuelan por encima.
            cur.execute("select pg_advisory_xact_lock(hashtext(%s))", (f"mcp_escrituras:{email}",))
            _exigir_tope(cur, email, sufijo)
            # 3. La escritura y 4. su auditoría, en la misma transacción.
            resultado = operacion(cur, email)
            payload = {
                "herramienta": herramienta,
                "email": email,
                "sufijo": sufijo,
                "cambio": resultado.cambio,
            }
            if resultado.prospect_id is not None:
                payload["prospect_id"] = resultado.prospect_id
            if resultado.clave is not None:
                payload["clave"] = resultado.clave
            cur.execute(
                "insert into agent_actions (prospect_id, action, payload, result) "
                "values (%s, %s, %s::jsonb, %s::jsonb)",
                (
                    resultado.prospect_id,
                    ACCION,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    json.dumps(resultado.estado, ensure_ascii=False, default=str),
                ),
            )
    except psycopg.Error as exc:
        raise _error_de_base(exc, email, sufijo) from None
    return resultado.respuesta


class _Directa(Exception):
    """Una respuesta que se da SIN escribir nada: el nombre lleva a varias personas, o a
    ninguna, o lo pedido ya estaba hecho. Sale de dentro de `_escribir`, que al dejarla
    pasar deshace la transacción: no hay cambio, ni auditoría, ni gasto del tope."""

    def __init__(self, respuesta: dict):
        super().__init__("sin escritura")
        self.respuesta = respuesta


class _SinPersona(_Directa):
    """El nombre no lleva a una sola persona."""

    def __init__(self, resuelta: mcp_ingles.Persona):
        super().__init__(mcp_ingles.sin_persona(resuelta, escritura=True))
        self.resuelta = resuelta


def _directa(herramienta: Callable[..., dict]) -> Callable[..., dict]:
    """Convierte una `_Directa` en lo que devuelve la herramienta."""

    @functools.wraps(herramienta)
    def envuelta(*args, **kwargs) -> dict:
        try:
            return herramienta(*args, **kwargs)
        except _Directa as directa:
            return directa.respuesta

    return envuelta


def _f(texto: object, origen: str) -> str | None:
    """Texto escrito por un tercero, delimitado como en las herramientas de lectura."""
    return mcp_ingles.fence(texto, origen)


def _persona(cur, referencia: str, bloquear: bool = False) -> dict:
    """La persona que nombra `referencia`, o la respuesta con las candidatas."""
    resuelta = mcp_ingles.resolver_persona(cur, referencia, bloquear=bloquear, estricta=True)
    if resuelta.estado != "encontrada" or resuelta.fila is None:
        raise _SinPersona(resuelta)
    return resuelta.fila


def _quien(p: dict, estado: str | None = None) -> dict:
    return mcp_ingles.persona_breve({**p, "state": estado or p["state"]})


def _llamar(cur, sql: str, parametros: tuple) -> dict:
    cur.execute(sql, parametros)
    return cur.fetchone()["r"]


def _texto(valor: object, maximo: int, nombre: str) -> str:
    """Un texto libre recortado de espacios, o un error si no cabe."""
    limpio = valor.strip() if isinstance(valor, str) else ""
    if len(limpio) > maximo:
        raise ToolError(f"{nombre} is too long: {len(limpio)} characters, maximum {maximo}")
    return limpio


def _de_lista(tabla: dict[str, str], valor: object, nombre: str) -> str:
    """El valor español de un enumerado dicho en inglés, o un error con los que valen."""
    try:
        return mcp_ingles.es(tabla, valor if isinstance(valor, str) else "")
    except ValueError:
        raise ToolError(
            f"invalid {nombre} {valor!r}; use one of: {', '.join(tabla.values())}"
        ) from None


def _plural(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def _legible(valor: str | None) -> str:
    return (valor or "").replace("_", " ")


def _hubspot(encendido: object) -> str:
    if encendido:
        return " The agent will copy this to HubSpot."
    return " HubSpot sync is switched off right now, so it stays in the agent until it is on."


def _comodines(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------------------------------------------------------------------------------
# Contactar, contestar, descartar, posponer, anotar
# ---------------------------------------------------------------------------------


@_directa
def mark_contacted(
    person: PERSONA,
    outcome: Annotated[
        str,
        Field(
            json_schema_extra={"enum": ["none", "call_booked", "waiting_on_reply", "not_a_fit"]},
            description="How the contact went, if the person said; 'none' leaves it "
            "unanswered. Default 'none'.",
        ),
    ] = "none",
    note: Annotated[
        str,
        Field(
            description="Optional short note about the contact, up to 500 characters; "
            "it is copied to HubSpot. Default empty."
        ),
    ] = "",
) -> dict:
    """CHANGES a person to contacted, the same as the Contacted button in Slack: use it when the person says they reached out to someone ('mark Ada as contacted, we booked a call'), or to record or update how that contact went. It closes the person's open red alerts, stops their reminders and stores the outcome and note, which the agent then copies to HubSpot. outcome='not_a_fit' discards the person instead, like the Not a fit button, and records the contact with that outcome; if nobody talked to the person, use discard_person instead. Only call it when the person explicitly asks. Returns the previous and new status, the outcome on record and how many red alerts were closed."""
    pedido = (outcome or "none").strip().lower() if isinstance(outcome, str) else ""
    resultado = (
        None
        if pedido == "none"
        else _de_lista({"": "none", **mcp_ingles.RESULTADOS}, pedido, "outcome")
    )
    nota = _texto(note, NOTA_MAXIMA, "note")

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        ve = mcp_ingles.ve_dms(cur, email)
        r = _llamar(
            cur,
            "select public.mcp_marcar_contactado(%s, %s, %s, %s, %s) as r",
            (email, p["id"], resultado, nota or None, ve),
        )
        cerrados = r["avisos_cerrados"] if ve else r["avisos_cerrados_visibles"]
        en_registro = mcp_ingles.en(mcp_ingles.RESULTADOS, r["resultado"])
        if r["descartada"]:
            frases = [
                (
                    "This person is discarded, so nothing was marked. set_person_status can "
                    "bring them back first."
                )
            ]
        elif resultado == "no_encaja":
            frases = [
                "Discarded as not a fit: no more cards or alerts for this person."
                if r["estado"] != r["estado_anterior"]
                else "This person was already discarded."
            ]
        elif r["estado"] != r["estado_anterior"]:
            frases = ["Marked as contacted."]
        else:
            estado = mcp_ingles.en(mcp_ingles.ESTADOS, r["estado"])
            frases = [f"This person was already marked as {_legible(estado)}."]
        if resultado is not None and not r["descartada"]:
            if r["resultado_cambiado"]:
                frases.append(f"Outcome: {_legible(en_registro)}.")
            elif r["resultado"] == resultado:
                frases.append(f"The outcome was already {_legible(en_registro)}.")
            elif r["resultado"] is not None:
                frases.append(
                    f"An outcome was already on record ({_legible(en_registro)}); it was "
                    "not replaced."
                )
        if cerrados:
            frases.append(
                "1 red alert closed and its reminders stopped."
                if cerrados == 1
                else f"{cerrados} red alerts closed and their reminders stopped."
            )
        if r["nota_guardada"]:
            frases.append("Note saved.")
        resumen = " ".join(frases)
        if r["resultado_cambiado"] or r["nota_guardada"]:
            if r["de_dms"]:
                resumen += (
                    " This contact comes from a direct message, so it is not copied to HubSpot."
                )
            else:
                resumen += _hubspot(r["hubspot_encendido"])
        cambio: dict[str, Any] = {
            "estado": {"antes": r["estado_anterior"], "despues": r["estado"]},
            "avisos_cerrados": r["avisos_cerrados_visibles"],
        }
        if r["descartada"]:
            pasos = ["set_person_status with status='researched' first, then mark_contacted."]
        elif r["resultado"] is None:
            pasos = [
                "mark_contacted again with an outcome when the person knows how it went.",
                "add_note to attach or replace the note later.",
            ]
        else:
            pasos = [
                "add_note to attach or replace the note later.",
                (
                    "set_person_status changes the status back, but it does not reopen "
                    "alerts or remove the recorded outcome."
                ),
            ]
        if r["resultado_cambiado"] and not r["de_dms"]:
            cambio["resultado"] = r["resultado"]
        if r["nota_guardada"]:
            cambio["nota"] = True
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": bool(r["cambio"]),
                    "person": _quien(p, r["estado"]),
                    "previous_status": mcp_ingles.en(mcp_ingles.ESTADOS, r["estado_anterior"]),
                    "status": mcp_ingles.en(mcp_ingles.ESTADOS, r["estado"]),
                    "outcome": en_registro,
                    "outcome_changed": bool(r["resultado_cambiado"]),
                    "note_saved": bool(r["nota_guardada"]),
                    "red_alerts_closed": cerrados,
                    "crm_sync": mcp_ingles.en(mcp_ingles.HUBSPOT_RESULTADO, r["hubspot_estado"])
                    or "not_applicable",
                },
                pasos,
            ),
            cambio=cambio,
            estado={"estado": r["estado"]},
            prospect_id=str(p["id"]),
        )

    return _escribir("mark_contacted", operacion)


@_directa
def mark_replied(person: PERSONA) -> dict:
    """CHANGES the follow-ups for a person to answered, the same as Already replied in the Daily Brief: use it when the person says they already replied to someone and wants the reminders to stop. It closes that person's open red alerts and clears what was waiting on a reply until they write again; it does not change the person's status and does not send anything. Only call it when the person explicitly asks. Returns what was closed."""

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        ve = mcp_ingles.ve_dms(cur, email)
        r = _llamar(
            cur, "select public.mcp_marcar_respondido(%s, %s, %s) as r", (email, p["id"], ve)
        )
        if r["cambio"]:
            resumen = "Marked as already replied: quiet until they write again."
            if r["avisos_cerrados"]:
                resumen += f" {_plural(r['avisos_cerrados'], 'red alert', 'red alerts')} closed."
        else:
            resumen = "Nothing was waiting on a reply for this person."
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": bool(r["cambio"]),
                    "person": _quien(p),
                    "red_alerts_closed": r["avisos_cerrados"],
                    "channel_follow_ups_cleared": r["canal_resueltos"],
                    "direct_messages": mcp_ingles.bloque_dms(
                        ve, follow_up_cleared=bool(r["dm_resuelto"])
                    ),
                },
                [
                    "mark_contacted if the person also reached out and wants it recorded.",
                    "get_attention_list to see what is still open.",
                ],
            ),
            cambio={"respondido": bool(r["cambio"])},
            estado={"respondido": bool(r["cambio"])},
            prospect_id=str(p["id"]),
        )

    return _escribir("mark_replied", operacion)


@_directa
def discard_person(
    person: PERSONA,
    reason: Annotated[
        str,
        Field(
            json_schema_extra={"enum": ["not_qualified", "other"]},
            description="Why: 'not_qualified' when the person is not a fit for Handoff, "
            "'other' for anything else. Default 'other'.",
        ),
    ] = "other",
    note: Annotated[
        str,
        Field(
            description="Optional reason in the person's words, up to 500 characters; "
            "kept in the audit log only. Default empty."
        ),
    ] = "",
) -> dict:
    """CHANGES a person to discarded, the same as the Discard and Not qualified buttons: use it when the person says someone is not a fit or should stop showing up. Use this when nobody reached out; if someone DID talk to them and it was not a fit, use mark_contacted with outcome='not_a_fit' so the outcome reaches HubSpot. The person stays in the database but no longer produces cards, alerts or research, and their open red alerts are closed. Nothing is deleted, and set_person_status can bring them back. Only call it when the person explicitly asks. Returns the previous and new status."""
    motivo = _de_lista(MOTIVOS_DE_DESCARTE, reason or "other", "reason")
    nota = _texto(note, MOTIVO_MAXIMO, "note")

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        ve = mcp_ingles.ve_dms(cur, email)
        r = _llamar(cur, "select public.mcp_descartar(%s, %s, %s) as r", (email, p["id"], motivo))
        cerrados = r["avisos_cerrados"] if ve else r["avisos_cerrados_visibles"]
        if not r["cambio"]:
            resumen = "This person was already discarded; nothing changed."
        elif r["descarte_motivo"] == "no_califica":
            resumen = "Discarded as not qualified: no more cards or alerts for this person."
        else:
            resumen = "Discarded: no more cards or alerts for this person."
        if cerrados:
            resumen += f" {_plural(cerrados, 'red alert', 'red alerts')} closed."
        cambio: dict[str, Any] = {
            "estado": {"antes": r["estado_anterior"], "despues": r["estado"]},
            "descarte_motivo": r["descarte_motivo"],
        }
        if nota:
            cambio["motivo"] = nota
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": bool(r["cambio"]),
                    "person": _quien(p, r["estado"]),
                    "previous_status": mcp_ingles.en(mcp_ingles.ESTADOS, r["estado_anterior"]),
                    "status": mcp_ingles.en(mcp_ingles.ESTADOS, r["estado"]),
                    "discard_reason": mcp_ingles.en(
                        mcp_ingles.MOTIVOS_DESCARTE, r["descarte_motivo"]
                    ),
                    "red_alerts_closed": cerrados,
                },
                [
                    (
                        "set_person_status with status='researched' brings the person "
                        "back; it does not reopen the red alerts that were closed."
                    )
                ],
            ),
            cambio=cambio,
            estado={"estado": r["estado"]},
            prospect_id=str(p["id"]),
        )

    return _escribir("discard_person", operacion)


def _duracion(minutos: int) -> str:
    if minutos % 60 == 0:
        return _plural(minutos // 60, "hour", "hours")
    return _plural(minutos, "minute", "minutes")


def _persona_del_aviso(cur, referencia: str, ve: bool) -> str:
    """Si `referencia` es el `alert_id` de un aviso rojo (lo enseña `get_attention_list`),
    el id de su persona; si no, la referencia tal cual. Un aviso que sale de un mensaje
    directo no existe para quien no puede verlos."""
    try:
        aviso = str(uuid.UUID((referencia or "").strip()))
    except ValueError:
        return referencia
    cur.execute(
        "select prospect_id::text as persona from avisos_rojos where id = %s "
        "and prospect_id is not null "
        "and (%s or (not de_dms and tipo <> all(%s::text[])))",
        (aviso, ve, list(mcp_ingles.TIPOS_DE_DMS)),
    )
    fila = cur.fetchone()
    return fila["persona"] if fila else referencia


@_directa
def snooze_alert(
    person: Annotated[
        str,
        Field(
            description="Whose alert: the person's full name, their person_id or Slack "
            "user id, or the alert_id shown by get_attention_list. Example: 'Ada Ruiz'."
        ),
    ],
    hours: Annotated[
        int,
        Field(
            description="How long to pause the reminders, 1 to 72 hours; 0 uses the "
            "team's default. Default 0."
        ),
    ] = 0,
) -> dict:
    """CHANGES when the agent reminds about a person's open red alert, the same as Remind me later: use it when the person says to snooze an alert or to be reminded later. Pass the person or the alert_id from get_attention_list; every open red alert of that person is snoozed. The alert stays open and shows in get_attention_list as snoozed, at fyi priority, until the time returned; only its reminders pause. Only call it when the person explicitly asks. Returns how many alerts were snoozed and until when."""
    if isinstance(hours, bool) or not isinstance(hours, int) or not 0 <= hours <= HORAS_MAXIMAS:
        raise ToolError(
            f"invalid hours {hours!r}: use 1 to {HORAS_MAXIMAS}, or 0 for the team's default"
        )
    minutos = hours * 60 if hours else None

    def operacion(cur, email: str) -> Resultado:
        ve = mcp_ingles.ve_dms(cur, email)
        p = _persona(cur, _persona_del_aviso(cur, person, ve))
        r = _llamar(
            cur,
            "select public.mcp_posponer_avisos(%s, %s, %s, %s) as r",
            (email, p["id"], minutos, ve),
        )
        pospuestos = r["avisos"]
        hasta = mcp_ingles.iso(datetime.fromisoformat(r["hasta"])) if pospuestos else None
        durante = _duracion(r["minutos"]) if pospuestos else None
        if pospuestos:
            resumen = (
                f"{_plural(pospuestos, 'red alert', 'red alerts')} snoozed for {durante}. "
                f"{'It stays' if pospuestos == 1 else 'They stay'} open."
            )
        else:
            resumen = "This person has no open red alert to snooze."
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": pospuestos > 0,
                    "person": _quien(p),
                    "alerts_snoozed": pospuestos,
                    "snoozed_until_at": hasta,
                    "snoozed_for": durante,
                },
                [
                    "mark_contacted or mark_replied closes the alert for good.",
                    "get_attention_list shows it as snoozed while it is open.",
                ],
            ),
            cambio={"pospuestos": pospuestos, "hasta": hasta},
            estado={"pospuestos": pospuestos},
            prospect_id=str(p["id"]),
        )

    return _escribir("snooze_alert", operacion)


@_directa
def add_note(
    person: PERSONA,
    note: Annotated[str, Field(description="The note, up to 500 characters.")],
) -> dict:
    """CHANGES the note on the latest contact with a person, the same as Add a note in Slack: use it when the person wants to write down something about a contact ('add a note to Ada: wants two support reps in January'). This is a note about a contact that already happened, not a reminder and not research input (for that use update_research_info with notes; for a conversation at an event use log_event_meeting). The note replaces the previous note of that contact and the agent copies it to HubSpot. It needs a contact on record: if there is none it fails, and mark_contacted (which also accepts a note) would change the person's status to contacted, so ask first. Only call it when the person explicitly asks. Returns whether a previous note was replaced."""
    nota = _texto(note, NOTA_MAXIMA, "note")
    if not nota:
        raise ToolError("the note is empty: pass the text to save, up to 500 characters")

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        ve = mcp_ingles.ve_dms(cur, email)
        try:
            r = _llamar(
                cur,
                "select public.mcp_nota_contacto(%s, %s, %s, %s) as r",
                (email, p["id"], nota, ve),
            )
        except psycopg.errors.RaiseException as exc:
            if exc.diag.message_primary == "no contact on record":
                raise ToolError(
                    "No contact is on record for this person yet, so there is nothing to "
                    "attach the note to; nothing was saved. mark_contacted also accepts a "
                    "note, but it changes their status to contacted: use it only if the "
                    "person did reach out. For research input use update_research_info "
                    "with notes."
                ) from None
            raise
        if r["cambio"]:
            resumen = "Note saved on the latest contact." + _hubspot(r["hubspot_encendido"])
        else:
            resumen = "That note was already saved on the latest contact; nothing changed."
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": bool(r["cambio"]),
                    "person": _quien(p),
                    "replaced_previous_note": bool(r["reemplazo"]),
                    "crm_sync": mcp_ingles.en(mcp_ingles.HUBSPOT_RESULTADO, r["hubspot_estado"])
                    or "not_applicable",
                },
                ["get_person shows the contact and its note."],
            ),
            cambio={"nota": bool(r["cambio"]), "reemplazo": bool(r["reemplazo"])},
            estado={"nota": bool(r["cambio"])},
            prospect_id=str(p["id"]),
        )

    return _escribir("add_note", operacion)


# ---------------------------------------------------------------------------------
# El research y el estado
# ---------------------------------------------------------------------------------


_CON_ESQUEMA = re.compile(r"^https?://\S+$", re.IGNORECASE)
# Lo que alguien dicta sin el `https://`: un dominio y, si acaso, su ruta.
_SIN_ESQUEMA = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9-]+)+(/\S*)?$", re.IGNORECASE)


def _urls(texto: object) -> list[str]:
    """Las URLs de un texto, separadas por espacios, comas o saltos de línea. A la que
    llega sin esquema (`linkedin.com/in/ada`) se le pone `https://`; lo que no es una
    dirección web es un error que dice cómo se escribe."""
    urls = []
    for trozo in re.split(r"[\s,]+", texto if isinstance(texto, str) else ""):
        if not trozo:
            continue
        if _SIN_ESQUEMA.match(trozo):
            trozo = f"https://{trozo}"
        if not _CON_ESQUEMA.match(trozo):
            raise ToolError(
                f"invalid link {trozo!r}: links must be web addresses such as "
                "https://acme.com/team, separated by spaces or commas; nothing was changed"
            )
        urls.append(trozo)
    return urls


@_directa
def update_research_info(
    person: PERSONA,
    company: Annotated[
        str, Field(description="The real company name. Default empty: keep what is stored.")
    ] = "",
    website: Annotated[
        str,
        Field(
            description="The company's website or domain, for example acme.com. Default "
            "empty: keep what is stored."
        ),
    ] = "",
    links: Annotated[
        str,
        Field(
            description="One or more web addresses separated by spaces or commas (https:// "
            "is added when missing); they are added to the existing ones, maximum 10 in "
            "total. Default empty: keep them."
        ),
    ] = "",
    notes: Annotated[
        str,
        Field(
            description="Free text for the research, up to 2000 characters; replaces the "
            "previous notes. Default empty: keep them."
        ),
    ] = "",
    clear: Annotated[
        str,
        Field(
            json_schema_extra={"enum": ["none", "company", "website", "links", "notes"]},
            description="Erase one of the stored fields; erasing a field that is already "
            "empty changes nothing and queues nothing. Default 'none'.",
        ),
    ] = "none",
) -> dict:
    """CHANGES what the team knows about a person that the agent got wrong or could not find (real company, website, useful links, notes) and QUEUES a new research with that information, the same as Help the research in the panel. Research costs money, within the usual hourly and monthly caps; a discarded person is not researched. Only what you pass changes. Only call it when the person explicitly asks. Returns what is now stored and whether research was queued."""
    borrar = (clear or "none").strip().lower() if isinstance(clear, str) else ""
    if borrar not in ("none", *BORRABLES):
        raise ToolError(f"invalid clear {clear!r}; use one of: none, {', '.join(BORRABLES)}")
    dados: dict[str, Any] = {
        "company": company.strip() if isinstance(company, str) else "",
        "website": website.strip() if isinstance(website, str) else "",
        "links": _urls(links),
        "notes": notes.strip() if isinstance(notes, str) else "",
    }
    if borrar != "none" and dados[borrar]:
        raise ToolError(f"clear='{borrar}' cannot be combined with a new value for {borrar}")
    if borrar == "none" and not any(dados.values()):
        raise ToolError("Nothing to change: pass company, website, links, notes or clear.")

    def guardado_en(valores: dict) -> dict:
        return {
            "company": _f(valores["company"], "team-correction"),
            "domain": _f(valores["website"], "team-correction"),
            "links": [_f(e, "team-link") for e in valores["links"]],
            "notes": _f(valores["notes"], "team-notes"),
        }

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person, bloquear=True)
        antes: dict[str, Any] = {
            "company": p["company_name_override"],
            "website": p["company_domain_override"],
            "links": list(p["research_links"] or []),
            "notes": p["research_notes"],
        }
        # Lo no indicado se conserva: la función SQL (como la del panel) guarda el estado
        # completo del formulario, y NULL o vacío significa "borra".
        nuevo = {campo: dados[campo] or antes[campo] for campo in antes}
        nuevo["links"] = antes["links"] + dados["links"]
        if borrar != "none":
            if not antes[borrar] and not any(dados.values()):
                # Borrar lo que ya está vacío no cambia nada: no se encola un research
                # (que cuesta dinero) por eso, ni queda auditoría.
                raise _Directa(
                    mcp_ingles.respuesta(
                        f"The stored {borrar} was already empty; nothing changed.",
                        {
                            "ok": True,
                            "changed": False,
                            "person": _quien(p),
                            "stored": guardado_en(antes),
                            "research": "not_queued",
                        },
                        ["get_person shows what is stored for this person."],
                    )
                )
            nuevo[borrar] = [] if borrar == "links" else ""
        try:
            r = _llamar(
                cur,
                "select public.mcp_ayudar_research(%s, %s, %s, %s, %s, %s) as r",
                (
                    email,
                    p["id"],
                    nuevo["company"],
                    nuevo["website"],
                    nuevo["links"],
                    nuevo["notes"],
                ),
            )
        except psycopg.errors.RaiseException as exc:
            # La base lo llama "domain"; el parámetro se llama `website`.
            if (exc.diag.message_primary or "").startswith("invalid domain"):
                raise ToolError(
                    f"invalid website {dados['website']!r}: use the company's domain, for "
                    "example acme.com; nothing was changed"
                ) from None
            raise
        despues = {
            "company": r["empresa"],
            "website": r["dominio"],
            "links": r["enlaces"],
            "notes": r["notas"],
        }
        claves = {"company": "empresa", "website": "dominio", "links": "enlaces", "notes": "notas"}
        cambio: dict[str, Any] = {
            claves[campo]: {"antes": antes[campo], "despues": despues[campo]}
            for campo in antes
            if antes[campo] != despues[campo]
        }
        guardado = bool(cambio)
        cambio["encolado"] = r["encolado"]
        if r["encolado"]:
            research, cola = "queued", "new research queued."
        elif r["estado"] == "descartado":
            research = "not_queued_discarded"
            cola = "no research was queued because the person is discarded."
        else:
            research, cola = "already_queued", "a research was already in the queue."
        resumen = ("Research info updated; " if guardado else "Nothing new to store; ") + cola
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": guardado or bool(r["encolado"]),
                    "person": _quien({**p, "company_name_override": despues["company"]}),
                    "stored": guardado_en(despues),
                    "research": research,
                },
                [SIGUE_DESCARTADA if research == "not_queued_discarded" else SIGUE_RESEARCH],
            ),
            cambio=cambio,
            estado={claves[campo]: valor for campo, valor in despues.items()},
            prospect_id=str(p["id"]),
        )

    return _escribir("update_research_info", operacion)


@_directa
def research_person_again(person: PERSONA) -> dict:
    """QUEUES a new research for a person, the same as Research again in the panel: use it when the person asks to refresh or redo someone's research. It costs money, within the usual hourly and monthly caps; a discarded person is not researched and a person already in the queue is not queued twice. Only call it when the person explicitly asks. Returns whether it was queued."""

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        r = _llamar(cur, "select public.mcp_reinvestigar(%s, %s) as r", (email, p["id"]))
        resumen = {
            "encolado": "New research queued; the dossier updates in a few minutes.",
            "ya_en_cola": "A research for this person was already in the queue; nothing was added.",
            "descartado": "Not queued: this person is discarded. set_person_status can "
            "bring them back first.",
        }.get(r["resultado"], "Nothing was queued.")
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": r["resultado"] == "encolado",
                    "person": _quien(p, r["estado"]),
                    "research": mcp_ingles.en(mcp_ingles.REINVESTIGAR, r["resultado"]),
                },
                [SIGUE_DESCARTADA if r["resultado"] == "descartado" else SIGUE_RESEARCH],
            ),
            cambio={"resultado": r["resultado"]},
            estado={"resultado": r["resultado"]},
            prospect_id=str(p["id"]),
        )

    return _escribir("research_person_again", operacion)


# Los cierres que deja marcar a alguien como contactado o descartarlo.
_CIERRES_DE_UNA_MARCA = ["contactado", "no_califica", "descartar", "descartado"]
MARCA_DIAS = 30


def _lo_que_queda(cur, prospect_id: object, ve: bool) -> tuple[int, dict | None]:
    """Lo que sigue como estaba después de devolver a alguien a `researched` o `new`:
    cuántos avisos rojos cerró aquella marca (en los últimos días) y el contacto que
    quedó apuntado. Solo lo que quien llama puede ver: lo de los DMs, no."""
    cur.execute(
        "select count(*) as n from avisos_rojos where prospect_id = %s and estado <> 'abierto' "
        "and cierre_motivo = any(%s::text[]) "
        "and cerrado_at >= now() - make_interval(days => %s) "
        "and (%s or (not de_dms and tipo <> all(%s::text[])))",
        (prospect_id, _CIERRES_DE_UNA_MARCA, MARCA_DIAS, ve, list(mcp_ingles.TIPOS_DE_DMS)),
    )
    cerrados = cur.fetchone()["n"]
    cur.execute(
        "select resultado, nota, hubspot_estado from resultados_contacto "
        "where prospect_id = %s and (%s or not de_dms) "
        "and contactado_at >= now() - make_interval(days => %s) "
        "order by contactado_at desc, id limit 1",
        (prospect_id, ve, MARCA_DIAS),
    )
    fila = cur.fetchone()
    if fila is None or (fila["resultado"] is None and not fila["nota"]):
        return cerrados, None
    return cerrados, {
        "outcome": mcp_ingles.en(mcp_ingles.RESULTADOS, fila["resultado"]),
        "has_note": bool(fila["nota"]),
        "crm_sync": mcp_ingles.en(mcp_ingles.HUBSPOT_RESULTADO, fila["hubspot_estado"])
        or "not_applicable",
    }


def _frase_de_lo_que_queda(cerrados: int, contacto: dict | None) -> str:
    partes = []
    if cerrados:
        partes.append(
            f"does not reopen the {_plural(cerrados, 'red alert', 'red alerts')} that "
            f"{'was' if cerrados == 1 else 'were'} closed"
        )
    if contacto:
        detalle = [f"outcome: {_legible(contacto['outcome'])}"] if contacto["outcome"] else []
        if contacto["has_note"]:
            detalle.append("with a note")
        destino = {
            "pending": " and will still be copied to HubSpot",
            "synced": ", and it was already copied to HubSpot",
        }.get(contacto["crm_sync"], "")
        partes.append(f"the contact on record ({', '.join(detalle)}) stays{destino}")
    if not partes:
        return ""
    if cerrados and contacto:
        return f" This {partes[0]}, and {partes[1]}."
    if cerrados:
        return f" This {partes[0]}."
    return f" Note that {partes[0]}."


@_directa
def set_person_status(
    person: PERSONA,
    status: Annotated[
        str,
        Field(
            json_schema_extra={"enum": ["new", "researched", "client"]},
            description="The new status: 'client', or 'researched' or 'new' to take back a "
            "contacted or discarded status.",
        ),
    ],
    reason: Annotated[
        str, Field(description="Optional reason, kept in the audit log. Default empty.")
    ] = "",
) -> dict:
    """CHANGES a person's status to client, or back to researched or new: use it when the person says someone became a client, or to take back the STATUS of a contacted or discarded mark made by mistake. It changes the status only: it does not reopen the red alerts that mark closed and does not remove the recorded contact, its outcome or its note, which are still copied to HubSpot; the answer says what was left in place, so tell the person. For 'contacted' use mark_contacted and for 'discarded' use discard_person, which also close alerts and record the outcome. Only call it when the person explicitly asks. Returns the previous and new status, red_alerts_still_closed and contact_still_on_record."""
    pedido = status.strip().lower() if isinstance(status, str) else ""
    if pedido == "contacted":
        raise ToolError(
            "invalid status 'contacted' here: use mark_contacted, which also closes the "
            "person's red alerts and records the outcome"
        )
    if pedido == "discarded":
        raise ToolError(
            "invalid status 'discarded' here: use discard_person, which also closes the "
            "person's red alerts"
        )
    estado = _de_lista(ESTADOS_A_MANO, pedido, "status")
    motivo = _texto(reason, MOTIVO_MAXIMO, "reason")

    def operacion(cur, email: str) -> Resultado:
        p = _persona(cur, person)
        r = _llamar(
            cur, "select public.mcp_cambiar_estado(%s, %s, %s) as r", (email, p["id"], estado)
        )
        antes = mcp_ingles.en(mcp_ingles.ESTADOS, r["estado_anterior"])
        despues = mcp_ingles.en(mcp_ingles.ESTADOS, r["estado"])
        cambio: dict[str, Any] = {"estado": {"antes": r["estado_anterior"], "despues": r["estado"]}}
        if motivo:
            cambio["motivo"] = motivo
        resumen = (
            f"Status changed from {_legible(antes)} to {_legible(despues)}."
            if antes != despues
            else f"The status was already {_legible(despues)}; nothing changed."
        )
        cerrados, contacto = 0, None
        if antes != despues and r["estado_anterior"] in ("contactado", "descartado"):
            # Lo que este cambio NO deshace, para que el asistente no diga "deshecho".
            cerrados, contacto = _lo_que_queda(cur, p["id"], mcp_ingles.ve_dms(cur, email))
            resumen += _frase_de_lo_que_queda(cerrados, contacto)
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": antes != despues,
                    "person": _quien(p, r["estado"]),
                    "previous_status": antes,
                    "status": despues,
                    "red_alerts_still_closed": cerrados,
                    "contact_still_on_record": contacto,
                },
                [
                    "mark_contacted or discard_person for those two statuses.",
                    "get_person to see the full record.",
                ],
            ),
            cambio=cambio,
            estado={"estado": r["estado"]},
            prospect_id=str(p["id"]),
        )

    return _escribir("set_person_status", operacion)


# ---------------------------------------------------------------------------------
# Los canales vigilados
# ---------------------------------------------------------------------------------


def _nombre_de_canal(codigo: str, nombres: dict[str, str]) -> str | None:
    """El nombre de un canal si tiene forma de nombre de canal: viene de un Slack ajeno
    y aquí va sin delimitar (`mcp_ingles.nombre_de_canal`)."""
    etiqueta = canales.etiqueta(codigo, nombres[codigo]) if codigo in nombres else None
    return mcp_ingles.nombre_de_canal(etiqueta)


def _canales_vistos(cur, lista: list[str]) -> list[dict]:
    """Una lista de canales con el nombre de cada uno, si se conoce."""
    nombres = canales.nombres(cur, lista)
    return [{"channel_id": c, "name": _nombre_de_canal(c, nombres)} for c in lista]


def _resolver_canal(cur, referencia: str) -> str:
    """El código de un canal dicho por su código o por su nombre (con `#` o sin él)."""
    bruto = (referencia or "").strip()
    codigo = bruto.upper()
    if canales.CODIGO.match(codigo):
        return codigo
    # "the hiring channel" es el canal `hiring`.
    buscado = mcp_ingles.sin_relleno(bruto, ("channel",)).lower()
    cur.execute(
        "select channel_id, nombre from canales where nombre is not null and nombre <> '' "
        "order by nombre, channel_id"
    )
    conocidos = [(f["channel_id"], f["nombre"]) for f in cur.fetchall()]
    iguales = [c for c, n in conocidos if buscado and n.strip().lstrip("#").lower() == buscado]
    if len(iguales) == 1:
        return iguales[0]
    if len(iguales) > 1:
        raise _Directa(
            mcp_ingles.respuesta(
                f"{len(iguales)} channels share that name. Ask which one is meant, then "
                "call again with its channel_id.",
                {
                    "ok": False,
                    "changed": False,
                    "found": False,
                    "candidates": _canales_vistos(cur, iguales[:MAX_CANDIDATOS]),
                },
                ["Call set_channel_watch again with channel set to one channel_id."],
            )
        )
    nombres = dict(conocidos)
    pista = ", ".join(
        f"{etiqueta} ({c})"
        for c in list(nombres)[:40]
        if (etiqueta := _nombre_de_canal(c, nombres))
    )
    raise ToolError(
        "unknown channel: use the channel name or the id Slack shows at the bottom of the "
        f"channel details (it starts with C or G). Known channels: {pista or 'none yet'}"
    )


@_directa
def set_channel_watch(
    channel: Annotated[
        str,
        Field(
            description="Channel name, with or without #, or its Slack channel id. "
            "Example: 'founders-general' or 'C08MRLP46G6'."
        ),
    ],
    watching: Annotated[
        bool, Field(description="true to start watching the channel, false to stop.")
    ],
) -> dict:
    """CHANGES the list of Founders Club channels the agent reads, the same as Watched channels in the panel Settings: use it when the person asks to start or stop watching a channel. The agent only reads; it never joins or posts in a channel, so the reader account must already be a member. The channel where the agent posts its own cards can never be watched, the manual list holds 20 channels at most, and messages already read stay. Only call it when the person explicitly asks. Returns the resulting list."""
    if not isinstance(watching, bool):
        raise ToolError("invalid watching: use true to start watching or false to stop")
    if not isinstance(channel, str) or not channel.strip():
        raise ToolError("the channel is empty: pass a channel name or its Slack channel id")
    ajustes = load_settings()
    tarjetas = (ajustes.handoff_channel_id or "").strip().upper()
    respaldo = list(ajustes.slack_channel_ids)

    def operacion(cur, email: str) -> Resultado:
        canal = _resolver_canal(cur, channel)
        if watching and tarjetas and canal == tarjetas:
            raise ToolError(
                f"{canal} is the channel where the agent posts its cards: it can never be "
                "watched (the agent would end up reading its own cards)"
            )
        cur.execute("select public._canales_actuales(%s) as r", (respaldo,))
        actuales = list(cur.fetchone()["r"] or [])
        notas = (
            [
                (
                    "The agent is in automatic mode: it reads every channel its reader account "
                    "is in, so this manual list is not in use right now."
                )
            ]
            if _valor(cur, canales.CLAVE_MODO_TODOS) is True
            else []
        )

        def respuesta(resumen: str, lista: list[str], cambiado: bool) -> dict:
            return mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": cambiado,
                    "channel": _canales_vistos(cur, [canal])[0],
                    "watching": canal in lista,
                    "channels": _canales_vistos(cur, lista),
                    "watched_count": len(lista),
                    "max_manual": canales.MAXIMO,
                    "notes": notas,
                },
                ["list_channels shows every channel and whether the reader is a member."],
            )

        if (canal in actuales) == watching:
            # Ya estaba como se pide: no se escribe nada, y se dice.
            raise _Directa(
                respuesta(
                    "That channel was already watched; nothing changed."
                    if watching
                    else "That channel was not being watched; nothing changed.",
                    actuales,
                    False,
                )
            )
        if watching:
            r = _llamar(
                cur,
                "select public.mcp_canal_agregar(%s, %s, %s, %s) as r",
                (email, canal, tarjetas or None, respaldo),
            )
        else:
            r = _llamar(
                cur, "select public.mcp_canal_quitar(%s, %s, %s) as r", (email, canal, respaldo)
            )
        lista = list(r["canales"])
        if not lista and respaldo:
            # Una lista vacía en la base significa "sin valor del panel" y el worker
            # vuelve a la del entorno (ver secretos.slack_channel_ids): hay que decirlo.
            notas.append(
                "The watched list is now empty, so the SLACK_CHANNEL_IDS list from the "
                "worker's environment takes over again."
            )
        elif not lista and _valor(cur, canales.CLAVE_MODO_TODOS) is not True:
            notas.append("No channel is watched now: the agent reads nothing until one is added.")
        return Resultado(
            respuesta=respuesta(
                f"Now watching {_plural(len(lista), 'channel', 'channels')}. The agent "
                "picks the change up within a couple of minutes.",
                lista,
                True,
            ),
            cambio={"canales": {"antes": r["antes"], "despues": r["canales"]}},
            estado={"canales": r["canales"]},
            clave=CLAVE_CANALES,
        )

    return _escribir("set_channel_watch", operacion)


# ---------------------------------------------------------------------------------
# Las listas de evento
# ---------------------------------------------------------------------------------


def _evento_breve(fila: dict) -> dict:
    return {
        "event_id": fila["id"],
        "name": _f(fila["nombre"], "event-name"),
        "panel_url": mcp_ingles.url_evento(fila["id"]),
    }


def _evento(cur, referencia: str) -> dict:
    """La lista de evento (activa) que nombra `referencia`: su id o parte de su nombre."""
    bruto = (referencia or "").strip()
    columnas = "id::text as id, nombre"
    filas: list[dict] = []
    try:
        por_id = str(uuid.UUID(bruto))
    except ValueError:
        por_id = None
    if por_id is not None:
        cur.execute(f"select {columnas} from listas_evento where activa and id = %s", (por_id,))
        filas = cur.fetchall()
    elif bruto:
        # "the retreat", "the Miami dinner event": sin artículos ni "event", como en la
        # lectura (`get_event_shortlist`).
        cur.execute(
            f"select {columnas} from listas_evento where activa order by created_at desc, id"
        )
        filas = mcp_ingles.elegir_por_nombre(cur.fetchall(), bruto, ("event", "list"))
    if len(filas) == 1:
        return filas[0]
    if filas:
        filas = filas[:MAX_CANDIDATOS]
        resumen = (
            f"{len(filas)} events match that name. Ask which one is meant, then call again "
            "with its event_id."
        )
    else:
        cur.execute(
            f"select {columnas} from listas_evento where activa "
            "order by created_at desc, id limit %s",
            (MAX_CANDIDATOS,),
        )
        filas = cur.fetchall()
        resumen = (
            "No event matches that name. Ask which event is meant, then call again with "
            "its event_id."
            if filas
            else "There are no event lists yet."
        )
    raise _Directa(
        mcp_ingles.respuesta(
            resumen,
            {
                "ok": False,
                "changed": False,
                "found": False,
                "events": [_evento_breve(f) for f in filas],
            },
            ["Call log_event_meeting again with event set to one event_id."],
        )
    )


def _asistente_breve(fila: dict) -> dict:
    return {
        "slack_user_id": fila["slack_user_id"],
        "name": _f(fila["nombre"], "slack-name"),
        "company": _f(fila["empresa"], "slack-company"),
        "person_id": str(fila["prospect_id"]) if fila["prospect_id"] else None,
    }


def _asistente(cur, lista_id: str, referencia: str) -> dict:
    """Quién de esa lista: su id de Slack o parte de su nombre. Solo quien sale en la
    lista (sigue en el canal y no es un bot), que es lo que enseña el panel."""
    bruto = (referencia or "").strip()
    columnas = "slack_user_id, nombre, empresa, prospect_id"
    filas: list[dict] = []
    if _ID_SLACK.match(bruto):
        cur.execute(
            f"select {columnas} from lista_asistentes_vista "
            "where lista_id = %s and slack_user_id = %s",
            (lista_id, bruto),
        )
        filas = cur.fetchall()
    if not filas and bruto:
        cur.execute(
            f"select {columnas} from lista_asistentes_vista "
            "where lista_id = %s and nombre ilike %s order by nombre, slack_user_id limit %s",
            (lista_id, f"%{_comodines(bruto)}%", MAX_CANDIDATOS + 1),
        )
        filas = cur.fetchall()
        exactas = [f for f in filas if (f["nombre"] or "").strip().lower() == bruto.lower()]
        if len(exactas) == 1:
            filas = exactas
    if len(filas) == 1:
        return filas[0]
    filas = filas[:MAX_CANDIDATOS]
    raise _Directa(
        mcp_ingles.respuesta(
            f"{len(filas)} attendees match that name. Ask which one is meant, then call "
            "again with their slack_user_id."
            if filas
            else "No attendee of that event matches that name or id.",
            {
                "ok": False,
                "changed": False,
                "found": False,
                "candidates": [_asistente_breve(f) for f in filas],
            },
            [
                "Call log_event_meeting again with attendee set to one slack_user_id."
                if filas
                else "Use get_event_shortlist to see who is on the list."
            ],
        )
    )


@_directa
def log_event_meeting(
    event: Annotated[str, Field(description="Event name or event_id. Example: 'Miami dinner'.")],
    attendee: Annotated[
        str, Field(description="Attendee's name or Slack user id. Example: 'Ada Ruiz'.")
    ],
    note: Annotated[
        str,
        Field(
            description="Optional note about the conversation, up to 4000 characters. "
            "Default empty."
        ),
    ] = "",
) -> dict:
    """CHANGES an attendee of an event list to talked to and stores an optional note about the conversation, the same as the event page in the panel: use it when the person says they met or talked to someone at an event. The agent then copies the meeting and the note to HubSpot. Only call it when the person explicitly asks. Returns the attendee and how many notes they have. If the event or the attendee is ambiguous it returns the candidates instead of guessing."""
    nota = _texto(note, NOTA_EVENTO_MAXIMA, "note")

    def operacion(cur, email: str) -> Resultado:
        lista = _evento(cur, event)
        quien = _asistente(cur, lista["id"], attendee)
        r = _llamar(
            cur,
            "select public.mcp_evento_hablado(%s, %s, %s, %s) as r",
            (email, lista["id"], quien["slack_user_id"], nota or None),
        )
        if not r["cambio"]:
            resumen = "This attendee was already marked as talked to; nothing changed."
        else:
            resumen = (
                "Already marked as talked to at the event"
                if r["ya_hablado"]
                else "Marked as talked to at the event"
            )
            resumen += "; note saved." if r["nota_id"] else "."
            resumen += _hubspot(r["hubspot_encendido"])
        return Resultado(
            respuesta=mcp_ingles.respuesta(
                resumen,
                {
                    "ok": True,
                    "changed": bool(r["cambio"]),
                    "event": {"event_id": lista["id"], "name": _f(lista["nombre"], "event-name")},
                    "attendee": _asistente_breve(quien),
                    **mcp_ingles.fechas("talked", datetime.fromisoformat(r["hablado_at"])),
                    "notes_count": r["notas"],
                },
                ["get_event_shortlist shows who is left to talk to."],
            ),
            cambio={
                "evento": lista["id"],
                "asistente": quien["slack_user_id"],
                "hablado": not r["ya_hablado"],
                "nota": bool(r["nota_id"]),
            },
            estado={"hablado_at": r["hablado_at"], "notas": r["notas"]},
            prospect_id=str(quien["prospect_id"]) if quien["prospect_id"] else None,
        )

    return _escribir("log_event_meeting", operacion)


# Lo que `mcp_remoto.py` registra, en este orden. Añadir una herramienta aquí obliga a
# añadirla a la lista blanca de `tests/test_mcp_escritura.py`.
HERRAMIENTAS: tuple[Callable[..., dict], ...] = (
    mark_contacted,
    mark_replied,
    discard_person,
    snooze_alert,
    add_note,
    update_research_info,
    research_person_again,
    set_person_status,
    set_channel_watch,
    log_event_meeting,
)
