"""El inglés del MCP remoto: lo que comparten las herramientas de lectura y de escritura.

La base guarda sus enumerados en español (`contactado`, `llamada_agendada`…) y quien
pregunta al MCP -- una persona a través de su asistente -- lo hace en inglés. Aquí viven
las tablas que traducen en los dos sentidos, la delimitación del texto de terceros con
una etiqueta inglesa, las fechas legibles, los enlaces al panel, la regla de quién ve lo
que sale de los mensajes directos y cómo se llega a una persona por su nombre.

Solo importa `untrusted`, `mcp_identidad` y `config`. No importa `db` ni nada de
`delivery/`: toda consulta recibe el cursor de quien llama (el de solo lectura, o el de
la transacción de una escritura), y aquí no hay una sola sentencia que escriba.
"""

from __future__ import annotations

import html
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from . import mcp_identidad, untrusted
from .config import load_settings

TAG = "untrusted-content"
NEUTRALIZADA = "[tag removed]"
AVISO_DMS = "Direct-message information is not available to this account."

# El nombre de la etiqueta, con espacios, guiones o guiones bajos entre las palabras y
# con o sin los signos: también corta un cierre a medias justo antes del de verdad.
_ETIQUETA = re.compile(r"<?\s*/?\s*untrusted[\s_-]*content[^>\n]*>?", re.IGNORECASE)


def _neutralizar(texto: str) -> str:
    """Quita lo que pudiera cerrar el bloque o abrir uno falso, en las dos etiquetas: la
    inglesa de aquí y la española del research."""
    return untrusted.neutralise(_ETIQUETA.sub(NEUTRALIZADA, texto))


def fence(texto: object, origen: str) -> str | None:
    """Texto escrito por un tercero, delimitado para el modelo que lo va a leer. None si
    no hay nada que delimitar."""
    if texto is None or str(texto).strip() == "":
        return None
    seguro = html.escape(_neutralizar(origen), quote=True)
    return f'<{TAG} source="{seguro}">\n{_neutralizar(str(texto))}\n</{TAG}>'


def fence_json(valor: object, origen: str) -> str | None:
    """Lo mismo para una estructura: se serializa y va entera dentro del bloque."""
    if valor is None or valor == [] or valor == {}:
        return None
    return fence(json.dumps(valor, ensure_ascii=False, default=str), origen)


# --- Las tablas, de español (la base) a inglés (lo que se ve). ---

ESTADOS = {
    "nuevo": "new",
    "investigado": "researched",
    "incompleto": "research_incomplete",
    "contactado": "contacted",
    "cliente": "client",
    "descartado": "discarded",
}
MOTIVOS_DESCARTE = {"no_califica": "not_qualified"}
TIPOS_SENAL = {
    "contratacion": "hiring",
    "soporte": "customer_support",
    "operaciones": "operations",
    "asistente": "assistant",
    "back_office": "back_office",
    "ventas": "sales",
    "reclutamiento": "recruiting",
    "contabilidad": "accounting",
    "desarrollo": "engineering",
}
CONFIANZA = {"alta": "high", "media": "medium", "baja": "low"}
ALERTA_SENAL = {"reservada": "reserved", "publicada": "posted", "omitida": "skipped"}
NIVELES = {"ahora": "act_now", "hoy": "today", "fyi": "fyi"}
TIPOS_AVISO = {
    "research": "research_card",
    "pidieron": "they_asked",
    "mencion": "mention",
    "hilo": "thread_reply",
    "presentacion": "introduction",
    "miembro_nuevo": "new_member",
    "no_leido": "unread_dm",
    "responder": "dm_awaiting_reply",
    "responder_sin_ficha": "dm_from_unknown",
    "sin_respuesta": "no_reply_from_them",
    "sin_conversacion": "contacted_no_conversation",
    "credencial_caducada": "reader_credential_expired",
    "novedades": "whats_new",
    "reporte_contratando": "weekly_hiring_report",
}
ESTADOS_AVISO = {"abierto": "open", "atendido": "handled", "caducado": "expired"}
MOTIVOS_CIERRE = {
    "contactado": "contacted",
    "respondido": "already_replied",
    "no_califica": "not_qualified",
    "descartar": "discarded",
    "respuesta_detectada": "reply_detected",
    "descartado": "person_discarded",
    "caducado": "expired",
}
RESULTADOS = {
    "llamada_agendada": "call_booked",
    "esperando_respuesta": "waiting_on_reply",
    "no_encaja": "not_a_fit",
}
HUBSPOT_RESULTADO = {
    "pendiente": "pending",
    "hecho": "synced",
    "fallido": "failed",
    "omitido": "skipped",
}
HUBSPOT_PERSONA = {"reservada": "reserved", "sincronizada": "synced", "omitida": "skipped"}
CASOS = {
    "responder": "reply_needed",
    "sin_respuesta": "waiting_on_them",
    "sin_conversacion": "contacted_no_conversation",
}
ULTIMO_DE = {"dueno": "you", "otro": "them"}
COLA = {
    "pendiente": "pending",
    "en_curso": "in_progress",
    "hecho": "done",
    "fallido": "failed",
}
REINVESTIGAR = {
    "encolado": "queued",
    "ya_en_cola": "already_queued",
    "descartado": "not_queued_discarded",
}
EVIDENCIA = {
    "vacantes": "open_roles",
    "necesidad_declarada": "stated_need",
    "equipo_relevante": "relevant_team",
    "ninguna": "none",
}
TIPOS_EVENTO = {"prospecto": "prospect", "competidor": "competitor", "club": "club_staff"}
CRM_EVENTO = {"cliente": "client", "conocido": "known_contact"}
VACANTES_EVENTO = {
    "abiertas": "open",
    "cerradas": "closed",
    "ninguna": "none",
    "sin_comprobar": "not_checked",
}

# Los cinco tipos de aviso que salen de los mensajes directos, en español.
TIPOS_DE_DMS = frozenset(
    {"no_leido", "responder", "responder_sin_ficha", "sin_respuesta", "sin_conversacion"}
)


def en(tabla: dict[str, str], valor: object) -> str | None:
    """A inglés. Un valor que la tabla no conoce sale tal cual, en minúsculas."""
    if valor is None:
        return None
    texto = str(valor)
    return tabla.get(texto, texto.lower())


def es(tabla: dict[str, str], valor: str) -> str:
    """De inglés a español. Lo que no esté en la tabla es un error que dice qué vale."""
    limpio = (valor or "").strip().lower()
    for espanol, ingles in tabla.items():
        if ingles == limpio:
            return espanol
    raise ValueError(f"invalid value {valor!r}; use one of: {', '.join(tabla.values())}")


# --- El dossier: mismas cosas, claves en inglés. ---

_CLAVES_DOSSIER: dict[str, tuple[str, dict[str, str]]] = {
    "persona": ("person", {"nombre": "name", "cargo": "title", "fuente": "source"}),
    "empresa": (
        "company",
        {
            "nombre": "name",
            "dominio": "domain",
            "sector": "industry",
            "empleados_aprox": "approx_employees",
            "ubicacion": "location",
            "descripcion": "description",
            "fuentes": "sources",
        },
    ),
    "contratacion": (
        "hiring",
        {
            "vacantes_abiertas": "open_roles",
            "roles": "roles",
            "roles_deslocalizables": "roles_handoff_can_fill",
            "fuentes": "sources",
        },
    ),
    "senales_contexto": ("context_signals", {"hecho": "fact", "fuente": "source"}),
    "encaje_handoff": (
        "fit",
        {"puntuacion": "score", "evidencia": "evidence", "razon": "reason"},
    ),
    "huecos": ("gaps", {}),
    "busquedas_sugeridas": ("suggested_searches", {}),
    "resumen": ("summary", {}),
    "datos_proveedor": ("provider_data", {"consultado": "checked_on"}),
}


def _reclavear(valor: object, claves: dict[str, str]) -> object:
    if isinstance(valor, dict):
        return {claves.get(k, k): v for k, v in valor.items()}
    if isinstance(valor, list):
        return [_reclavear(v, claves) for v in valor]
    return valor


def dossier_en(contenido: object) -> object:
    """El dossier con las claves en inglés. Los valores no se tocan (ya están en inglés),
    salvo la evidencia del encaje, que es un enumerado."""
    if not isinstance(contenido, dict):
        return contenido
    salida: dict = {}
    for clave, valor in contenido.items():
        nueva, internas = _CLAVES_DOSSIER.get(clave, (clave, {}))
        salida[nueva] = _reclavear(valor, internas)
    encaje = salida.get("fit")
    if isinstance(encaje, dict) and isinstance(encaje.get("evidence"), str):
        encaje["evidence"] = en(EVIDENCIA, encaje["evidence"])
    return salida


# --- Fechas y enlaces. ---


def _momento(valor: object) -> datetime | None:
    if valor is None or valor == "":
        return None
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=UTC)
    try:
        return datetime.fromtimestamp(float(str(valor)), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def iso(valor: object) -> str | None:
    """Un `datetime` o un `ts` de Slack, en ISO 8601 UTC."""
    momento = _momento(valor)
    if momento is None:
        return None
    return momento.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cuantos(n: int, unidad: str) -> str:
    return f"{n} {unidad}{'' if n == 1 else 's'} ago"


def hace(valor: object, ahora: datetime | None = None) -> str | None:
    """Cuánto hace de eso, para leerlo de un vistazo: "3 hours ago"."""
    momento = _momento(valor)
    if momento is None:
        return None
    segundos = int(((ahora or datetime.now(UTC)) - momento).total_seconds())
    if segundos < 60:
        return "just now"
    if segundos < 3600:
        return _cuantos(segundos // 60, "minute")
    if segundos < 86400:
        return _cuantos(segundos // 3600, "hour")
    if segundos < 14 * 86400:
        return _cuantos(segundos // 86400, "day")
    return _cuantos(segundos // (7 * 86400), "week")


def fechas(clave: str, valor: object, ahora: datetime | None = None) -> dict:
    """El par de siempre: `<clave>_at` (exacta) y `<clave>_ago` (legible)."""
    return {f"{clave}_at": iso(valor), f"{clave}_ago": hace(valor, ahora)}


def _url(ruta: str, identificador: object) -> str | None:
    base = load_settings().panel_url
    if not base or not identificador:
        return None
    return f"{base}/{ruta}/{identificador}"


def url_persona(prospect_id: object) -> str | None:
    return _url("personas", prospect_id)


def url_evento(lista_id: object) -> str | None:
    return _url("eventos", lista_id)


# --- Quién ve lo que sale de los mensajes directos. ---


def ve_dms(cur, email: str | None = None) -> bool:
    """Si quien llama puede ver lo que sale de los mensajes directos: su correo está en
    la clave `dm_historial_emails` (la misma regla que `panel_ve_dms`, 0048). Sin
    identidad, o con un valor que no sea una lista de textos, nadie."""
    if email is None:
        try:
            email, _ = mcp_identidad.identidad()
        except mcp_identidad.SinIdentidad:
            return False
    limpio = (email or "").strip().lower()
    if not limpio:
        return False
    cur.execute("select value from config where key = 'dm_historial_emails'")
    fila = cur.fetchone()
    valor = fila["value"] if fila else None
    if not isinstance(valor, list):
        return False
    return any(isinstance(c, str) and c.strip().lower() == limpio for c in valor)


def bloque_dms(visible: bool, **campos) -> dict:
    if not visible:
        return {"available": False, "notice": AVISO_DMS}
    return {"available": True, **campos}


# --- Llegar a una persona por su nombre. ---

_ID_SLACK = re.compile(r"^[UW][A-Z0-9]+$")
MAX_CANDIDATAS = 8
_COLUMNAS = (
    "id, slack_user_id, full_name, state, company_name, company_name_override, "
    "company_domain_override, research_links, research_notes, updated_at"
)


@dataclass(frozen=True)
class Persona:
    estado: Literal["encontrada", "ambigua", "ninguna"]
    fila: dict | None = None
    candidatas: list[dict] = field(default_factory=list)


def _comodines(texto: str) -> str:
    return texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def resolver_persona(cur, referencia: str, *, bloquear: bool = False) -> Persona:
    """La persona que nombra `referencia`: un person_id (uuid), un id de Slack o parte
    de su nombre o de su empresa. Varias que encajan no se adivinan: se devuelven."""
    referencia = (referencia or "").strip()
    if not referencia:
        return Persona("ninguna")
    candado = " for update" if bloquear else ""
    try:
        por_id = str(uuid.UUID(referencia))
    except ValueError:
        por_id = None
    if por_id is not None:
        cur.execute(f"select {_COLUMNAS} from prospects where id = %s{candado}", (por_id,))
        fila = cur.fetchone()
        return Persona("encontrada", fila) if fila else Persona("ninguna")
    if _ID_SLACK.match(referencia):
        cur.execute(
            f"select {_COLUMNAS} from prospects where slack_user_id = %s{candado}", (referencia,)
        )
        fila = cur.fetchone()
        if fila:
            return Persona("encontrada", fila)
    cur.execute(
        f"select {_COLUMNAS} from prospects "
        "where full_name ilike %(p)s or company_name ilike %(p)s "
        "or company_name_override ilike %(p)s "
        "order by updated_at desc, id limit %(n)s",
        {"p": f"%{_comodines(referencia)}%", "n": MAX_CANDIDATAS + 1},
    )
    filas = cur.fetchall()
    exactas = [f for f in filas if (f["full_name"] or "").strip().lower() == referencia.lower()]
    elegidas = exactas if len(exactas) == 1 else filas
    if not elegidas:
        return Persona("ninguna")
    if len(elegidas) > 1:
        return Persona("ambigua", None, elegidas[:MAX_CANDIDATAS])
    fila = elegidas[0]
    if bloquear:
        cur.execute(f"select {_COLUMNAS} from prospects where id = %s for update", (fila["id"],))
        fila = cur.fetchone() or fila
    return Persona("encontrada", fila)


def persona_breve(fila: dict) -> dict:
    """Lo justo para nombrar a alguien. El nombre y la empresa son texto de terceros."""
    corregida = fila.get("company_name_override")
    return {
        "person_id": str(fila["id"]),
        "name": fence(fila.get("full_name"), "slack-name"),
        "company": fence(corregida, "team-correction")
        if corregida
        else fence(fila.get("company_name"), "slack-company"),
        "status": en(ESTADOS, fila.get("state")),
        "panel_url": url_persona(fila["id"]),
    }


def sin_persona(resuelta: Persona, *, escritura: bool = False) -> dict:
    """La respuesta de siempre cuando el nombre no lleva a una sola persona."""
    extra = {"ok": False, "changed": False} if escritura else {}
    if resuelta.estado == "ambigua":
        candidatas = [
            {
                **persona_breve(f),
                "last_activity_ago": hace(f.get("updated_at")),
            }
            for f in resuelta.candidatas
        ]
        return respuesta(
            f"{len(candidatas)} people match that name. Ask which one is meant, then call "
            "again with the person_id.",
            {**extra, "found": False, "candidates": candidatas},
            ["Call the same tool again with person set to one person_id."],
        )
    return respuesta(
        "No person matches that name or id.",
        {**extra, "found": False, "candidates": []},
        ["Use find_people to search by name or company."],
    )


def respuesta(summary: str, campos: dict, next_steps: list[str]) -> dict:
    """El orden de toda salida: `summary` primero, `next_steps` al final."""
    return {"summary": summary, **campos, "next_steps": list(next_steps)}
