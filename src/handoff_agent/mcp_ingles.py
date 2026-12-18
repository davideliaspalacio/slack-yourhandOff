"""Lo que el MCP remoto dice en inglés: las tablas de traducción, la delimitación del
texto de terceros, las fechas, los enlaces, la regla de los mensajes directos y cómo se
llega a una persona por su nombre.

La base guarda sus enums en español (`contactado`, `pidieron`, `llamada_agendada`…) y
el dossier lleva las claves en español. Quien pregunta por el MCP lo hace en inglés y
con el asistente que tenga, así que todo lo que sale por `mcp_remoto.py` y
`mcp_escritura.py` pasa por aquí: los valores con `en`, las entradas con `es`, el
dossier con `dossier_en`.

Lo comparten las herramientas de lectura y las de escritura, y por eso es estrecho a
propósito (un test lo vigila):

- Solo importa `untrusted`, `mcp_identidad` y `config`. Ni `db` ni nada de `delivery/`:
  toda consulta recibe el cursor de quien llama, que en la lectura es de solo lectura.
- No contiene SQL de escritura.

La delimitación de aquí (`fence`) es la del MCP remoto, con la etiqueta en inglés
`<untrusted-content source="…">`. El research y el servidor local siguen con la
española de `untrusted.py`, que no se toca; `fence` neutraliza las dos, porque el texto
de un tercero puede traer cualquiera.

La regla de los mensajes directos (`ve_dms`) es la misma que `panel_ve_dms` (0048):
solo quien tiene su correo en la clave `dm_historial_emails` de config. Sin identidad,
o con cualquier otro valor en esa clave, nadie.
"""

from __future__ import annotations

import html
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from mcp.server.mcpserver.exceptions import ToolError

from . import mcp_identidad, untrusted
from .config import load_settings

TAG = "untrusted-content"
NEUTRALISED = "[tag removed]"
AVISO_DMS = "Direct-message information is not available to this account."

# El nombre de la etiqueta en cualquier caja y con espacios, guiones o guiones bajos
# entre las dos palabras, igual que hace `untrusted.py` con la suya: también caza un
# "</untrusted-content" a medio cerrar justo antes de nuestro cierre.
_TAG_NAME = re.compile(r"<?\s*/?\s*untrusted[\s_-]*content[^>\n]*>?", re.IGNORECASE)


def _neutralizar(texto: str) -> str:
    """Quita lo que pudiera abrir un bloque falso o cerrar el de verdad, en las dos
    etiquetas. La marca que queda es la inglesa en los dos casos: la lee una IA."""
    limpio = _TAG_NAME.sub(NEUTRALISED, texto)
    return untrusted.neutralise(limpio).replace(untrusted.NEUTRALISED, NEUTRALISED)


def fence(texto: object, origen: str) -> str | None:
    """Texto de un tercero, delimitado para que otro modelo lo lea como dato. Nada o
    vacío se queda en None."""
    if texto is None or str(texto).strip() == "":
        return None
    origen_seguro = html.escape(_neutralizar(origen), quote=True)
    return f'<{TAG} source="{origen_seguro}">\n{_neutralizar(str(texto))}\n</{TAG}>'


def fence_json(valor: object, origen: str) -> str | None:
    """Lo mismo para una estructura: va como JSON dentro del bloque."""
    if valor is None:
        return None
    return fence(json.dumps(valor, ensure_ascii=False, indent=2, default=str), origen)


# Un nombre de canal de Slack: letras, números, guiones, guiones bajos y puntos, con su
# `#` delante o sin él. Viene de un Slack ajeno y es lo único de allí que sale sin
# delimitar (un nombre corto dentro de una frase), así que lo que no tenga exactamente
# esa forma -- espacios, signos, más de 80 caracteres -- no se enseña.
_NOMBRE_DE_CANAL = re.compile(r"^#?[\w.-]{1,80}$")


def nombre_de_canal(etiqueta: object) -> str | None:
    """La etiqueta de un canal (`#founders-general`) si tiene forma de nombre de canal;
    None si no la tiene o no hay."""
    texto = etiqueta if isinstance(etiqueta, str) else ""
    return texto if _NOMBRE_DE_CANAL.match(texto) else None


# Lo que alguien dice alrededor de un nombre cuando habla: "the retreat", "the hiring
# channel". No forma parte del nombre.
_ARTICULOS = frozenset({"the", "a", "an"})


def sin_relleno(texto: object, relleno: tuple[str, ...] = ()) -> str:
    """El texto sin `#`, sin artículos y sin las palabras genéricas de `relleno`
    ("channel", "event"). Si no queda nada, el texto tal cual."""
    bruto = texto.strip() if isinstance(texto, str) else ""
    fuera = _ARTICULOS | {r.lower() for r in relleno}
    palabras = [p for p in bruto.replace("#", " ").split() if p.lower() not in fuera]
    return " ".join(palabras) or bruto


def elegir_por_nombre(filas: list[dict], referencia: str, relleno: tuple[str, ...]) -> list[dict]:
    """Las filas cuyo `nombre` casa con lo que alguien dijo: el nombre exacto si lo hay;
    si no, las que contienen la frase; si no, las que tienen todas sus palabras."""
    buscado = sin_relleno(referencia, relleno).lower()
    if not buscado:
        return []
    exactas = [f for f in filas if (f["nombre"] or "").strip().lower() == buscado]
    if exactas:
        return exactas
    contienen = [f for f in filas if buscado in (f["nombre"] or "").lower()]
    if contienen:
        return contienen
    palabras = set(re.findall(r"\w+", buscado))
    return [
        f
        for f in filas
        if palabras and palabras <= set(re.findall(r"\w+", (f["nombre"] or "").lower()))
    ]


# ---------------------------------------------------------------------------------
# Tablas: español (la base) -> inglés (el MCP). Un test comprueba que cada constante
# de origen tiene su traducción.
# ---------------------------------------------------------------------------------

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
# La confianza de una señal y la banda de una tarjeta comparten palabras.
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
# Los tipos de aviso que salen de los mensajes directos, en español: son dato de DMs.
TIPOS_DE_DMS = frozenset(
    {"no_leido", "responder", "responder_sin_ficha", "sin_respuesta", "sin_conversacion"}
)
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
# `lista_asistentes.marca` solo admite los tres primeros; la vista añade `cliente` al
# deducir el tipo, y por eso está aquí también.
TIPOS_EVENTO = {
    "prospecto": "prospect",
    "competidor": "competitor",
    "club": "club_staff",
    "cliente": "client",
}
CRM_EVENTO = {"cliente": "client", "conocido": "known_contact"}
VACANTES_EVENTO = {
    "abiertas": "open",
    "cerradas": "closed",
    "ninguna": "none",
    "sin_comprobar": "not_checked",
}


def en(tabla: dict[str, str], valor: object) -> str | None:
    """Un valor de la base, en inglés. Lo desconocido sale tal cual, en minúsculas; nada
    sigue siendo nada."""
    if valor is None:
        return None
    texto = str(valor)
    return tabla.get(texto, texto.lower())


def es(tabla: dict[str, str], valor: str) -> str:
    """Un valor que llega en inglés, en el español de la base. Lo desconocido es un
    `ValueError` que dice, en inglés, cuáles valen."""
    inversa = {ingles: espanol for espanol, ingles in tabla.items()}
    try:
        return inversa[str(valor).strip().lower()]
    except KeyError:
        validos = ", ".join(inversa)
        raise ValueError(f"invalid value {str(valor)!r}; use one of: {validos}") from None


# Las claves del dossier. Cada sección tiene su nombre en inglés y la tabla de sus
# claves; los valores ya están en inglés (regla 10 del prompt de research/synthesize.py).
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
    # Lo que rellena el proveedor externo (tools/enrichment.py), con sus listas.
    "datos_proveedor": (
        "provider_data",
        {
            "consultado": "checked_on",
            "fuente": "source",
            "empleados_linkedin": "linkedin_employees",
            "rango_empleados": "employee_range",
            "empleados_crm": "crm_employees",
            "empleados_por_area": "employees_by_area",
            "evolucion_mensual": "monthly_headcount",
            "crecimiento": "growth",
            "ingresos_anuales_usd": "annual_revenue_usd",
            "anio_fundacion": "founded_year",
            "sede": "headquarters",
            "ubicacion_linkedin": "linkedin_location",
            "seguidores_linkedin": "linkedin_followers",
            "antiguedad_media": "average_tenure",
            "mes": "month",
            "empleados": "employees",
            "area": "area",
        },
    ),
}
# El único valor fijo en español que escribe el código, no el modelo.
_FUENTE_PROVEEDOR = {"proveedor externo (sin verificar)": "external provider (unverified)"}


def _reclavear(valor: object, claves: dict[str, str]) -> object:
    if isinstance(valor, dict):
        return {claves.get(k, k): _reclavear(v, claves) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_reclavear(v, claves) for v in valor]
    return valor


def dossier_en(contenido: object) -> object:
    """El dossier con las claves en inglés. Los valores no se tocan, salvo la evidencia
    del encaje, que es un enum. Una clave que la tabla no conoce pasa sin cambiar."""
    if not isinstance(contenido, dict):
        return contenido
    salida: dict = {}
    for clave, valor in contenido.items():
        nombre, claves = _CLAVES_DOSSIER.get(clave, (clave, {}))
        salida[nombre] = _reclavear(valor, claves)
    encaje = salida.get("fit")
    if isinstance(encaje, dict) and isinstance(encaje.get("evidence"), str):
        encaje["evidence"] = en(EVIDENCIA, encaje["evidence"])
    proveedor = salida.get("provider_data")
    if isinstance(proveedor, dict) and isinstance(proveedor.get("source"), str):
        proveedor["source"] = _FUENTE_PROVEEDOR.get(proveedor["source"], proveedor["source"])
    return salida


# ---------------------------------------------------------------------------------
# Fechas y enlaces
# ---------------------------------------------------------------------------------


def _momento(valor: object) -> datetime | None:
    """Un `datetime`, o un `ts` de Slack ("1765432100.000200"), como instante en UTC."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, datetime):
        return (valor if valor.tzinfo else valor.replace(tzinfo=UTC)).astimezone(UTC)
    try:
        return datetime.fromtimestamp(float(str(valor)), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def iso(valor: object) -> str | None:
    """ISO 8601 en UTC, al segundo: `2026-12-18T14:02:00Z`."""
    momento = _momento(valor)
    return None if momento is None else momento.strftime("%Y-%m-%dT%H:%M:%SZ")


def _plural(cuantos: int, unidad: str) -> str:
    return f"{cuantos} {unidad}{'' if cuantos == 1 else 's'} ago"


def hace(valor: object, ahora: datetime | None = None) -> str | None:
    """Cuánto hace, para leerlo de un vistazo: `just now`, `5 minutes ago`,
    `3 hours ago`, `2 days ago`, `3 weeks ago`. Algo del futuro es `just now`."""
    momento = _momento(valor)
    if momento is None:
        return None
    segundos = ((ahora or datetime.now(UTC)) - momento).total_seconds()
    if segundos < 60:
        return "just now"
    if segundos < 3600:
        return _plural(int(segundos // 60), "minute")
    if segundos < 86400:
        return _plural(int(segundos // 3600), "hour")
    dias = int(segundos // 86400)
    if dias < 14:
        return _plural(dias, "day")
    return _plural(dias // 7, "week")


def fechas(clave: str, valor: object, ahora: datetime | None = None) -> dict:
    """El par de toda fecha: `<clave>_at` (ISO) y `<clave>_ago` (para leer)."""
    return {f"{clave}_at": iso(valor), f"{clave}_ago": hace(valor, ahora)}


def _url(ruta: str, identificador: object) -> str | None:
    base = load_settings().panel_url
    if not base or identificador is None:
        return None
    return f"{base}/{ruta}/{identificador}"


def url_persona(prospect_id: object) -> str | None:
    """La ficha de la persona en el panel; None si no hay `PANEL_URL`."""
    return _url("personas", prospect_id)


def url_evento(lista_id: object) -> str | None:
    """La lista del evento en el panel; None si no hay `PANEL_URL`."""
    return _url("eventos", lista_id)


# ---------------------------------------------------------------------------------
# Mensajes directos: quién puede ver lo que sale de ellos
# ---------------------------------------------------------------------------------


def ve_dms(cur, email: str | None = None) -> bool:
    """Si ese correo (o, sin él, el de quien llama) puede ver lo que sale de los
    mensajes directos: está en `dm_historial_emails`. Sin identidad, nadie."""
    if email is None:
        try:
            email = mcp_identidad.identidad()[0]
        except ToolError:
            return False
    correo = (email or "").strip().lower()
    if not correo:
        return False
    cur.execute(
        """
        select exists (
            select 1
              from config c
             cross join lateral jsonb_array_elements(
                       case when jsonb_typeof(c.value) = 'array' then c.value
                            else '[]'::jsonb end
                   ) as e(correo)
             where c.key = 'dm_historial_emails'
               and jsonb_typeof(e.correo) = 'string'
               and lower(btrim(e.correo #>> '{}')) = %s
        ) as ve
        """,
        (correo,),
    )
    fila = cur.fetchone()
    return bool(fila and fila["ve"])


def bloque_dms(visible: bool, **campos) -> dict:
    """El bloque `direct_messages` de una respuesta: con sus campos para quien puede
    verlos, y con el aviso (y nada más) para quien no."""
    if visible:
        return {"available": True, **campos}
    return {"available": False, "notice": AVISO_DMS}


# ---------------------------------------------------------------------------------
# Llegar a una persona por su nombre
# ---------------------------------------------------------------------------------

MAX_CANDIDATAS = 8
_ID_SLACK = re.compile(r"^[UW][A-Z0-9]{2,}$")
_COLUMNAS_PERSONA = (
    "id, slack_user_id, full_name, state::text as state, company_name, "
    "company_name_override, company_domain_override, research_links, research_notes, "
    "updated_at"
)


@dataclass(frozen=True)
class Persona:
    """A quién se refería quien llama: una, varias o nadie."""

    estado: Literal["encontrada", "ambigua", "ninguna"]
    fila: dict | None = None
    candidatas: list[dict] = field(default_factory=list)
    # Una sola candidata que solo casa a medias (un trozo del nombre, o la empresa): no
    # basta para cambiar nada, hay que confirmarla.
    parcial: bool = False


def _comodines(texto: str) -> str:
    """El texto como patrón de ILIKE que solo busca lo escrito: `%` y `_` van escapados."""
    escapado = texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escapado}%"


def _palabra_completa(texto: str, nombre: object) -> bool:
    """Si `texto` está en el nombre como palabras enteras: "John" en "John Doe", pero no
    "Ria" en "Maria"."""
    patron = rf"(?<!\w){re.escape(texto)}(?!\w)"
    return bool(re.search(patron, nombre if isinstance(nombre, str) else "", re.IGNORECASE))


_POSESIVO = re.compile(r"^(.+?)['\u2019]s\s+\S")


def resolver_persona(
    cur, referencia: str, *, bloquear: bool = False, estricta: bool = False
) -> Persona:
    """La persona a la que apunta `referencia`: su id (uuid), su id de Slack o parte de
    su nombre o de su empresa, sin distinguir mayúsculas.

    Un nombre completo exacto gana a las coincidencias parciales; una sola parcial vale;
    varias son `ambigua` con hasta `MAX_CANDIDATAS`; ninguna, `ninguna`. Con `bloquear`
    la fila encontrada se lee `for update`.

    Con `estricta` (las escrituras) una sola coincidencia parcial NO vale: solo el id,
    el id de Slack, el nombre completo o palabras enteras del nombre. Un trozo de
    palabra ("Ria" por Maria) o la empresa devuelven esa candidata como `ambigua` y
    `parcial`, para que el asistente confirme antes de cambiar a nadie."""
    texto = (referencia or "").strip()
    if not texto:
        return Persona("ninguna")

    def por(columna: str, valor: str) -> Persona:
        cur.execute(
            f"select {_COLUMNAS_PERSONA} from prospects where {columna} = %s"
            + (" for update" if bloquear else ""),
            (valor,),
        )
        fila = cur.fetchone()
        return Persona("encontrada", fila) if fila else Persona("ninguna")

    try:
        return por("id", str(uuid.UUID(texto)))
    except ValueError:
        pass
    if _ID_SLACK.match(texto) or " " not in texto:
        # Un id de Slack (`U…`/`W…`), o el de una persona del radar (`li:…`): cualquier
        # texto de una sola palabra se prueba como id, que es una búsqueda exacta.
        encontrada = por("slack_user_id", texto)
        if encontrada.estado == "encontrada":
            return encontrada
        # Si no lo es, puede ser un nombre ("WILL" tiene la forma de un id): se busca.

    patron = _comodines(texto)
    cur.execute(
        f"""
        select {_COLUMNAS_PERSONA} from prospects
         where full_name ilike %(patron)s escape '\\'
            or company_name ilike %(patron)s escape '\\'
            or company_name_override ilike %(patron)s escape '\\'
         order by updated_at desc, id
         limit 50
        """,
        {"patron": patron},
    )
    filas = cur.fetchall()
    exactas = [f for f in filas if (f["full_name"] or "").strip().lower() == texto.lower()]
    elegidas = exactas or filas
    if not elegidas:
        # "Acme's founder": al leer, se prueba con lo que va antes del posesivo.
        posesivo = None if estricta else _POSESIVO.match(texto)
        if posesivo:
            return resolver_persona(cur, posesivo.group(1), bloquear=bloquear)
        return Persona("ninguna")
    if len(elegidas) > 1:
        return Persona("ambigua", None, elegidas[:MAX_CANDIDATAS])
    if estricta and not exactas and not _palabra_completa(texto, elegidas[0]["full_name"]):
        return Persona("ambigua", None, elegidas, parcial=True)
    return por("id", str(elegidas[0]["id"])) if bloquear else Persona("encontrada", elegidas[0])


def persona_breve(fila: dict) -> dict:
    """Lo mínimo para nombrar a alguien en una respuesta, con nombre y empresa
    delimitados (los escribió un tercero)."""
    return {
        "person_id": str(fila["id"]),
        "name": fence(fila.get("full_name"), "slack-name"),
        "company": fence(
            fila.get("company_name_override") or fila.get("company_name"), "slack-company"
        ),
        "status": en(ESTADOS, fila.get("state")),
        "panel_url": url_persona(fila["id"]),
    }


def sin_persona(resuelta: Persona, *, escritura: bool = False) -> dict:
    """La respuesta estándar cuando no hay una sola persona: las candidatas para que el
    asistente pregunte, o que no hay nadie. No es un error de protocolo."""
    campos: dict = {"ok": False, "changed": False} if escritura else {}
    campos["found"] = False
    if resuelta.estado == "ambigua":
        campos["candidates"] = []
        for f in resuelta.candidatas:
            breve = persona_breve(f)
            enlace = breve.pop("panel_url")
            campos["candidates"].append(
                {**breve, "last_activity_ago": hace(f.get("updated_at")), "panel_url": enlace}
            )
        resumen = (
            f"{len(resuelta.candidatas)} people match that name. Ask which one is meant, "
            "then call again with the person_id."
        )
        if resuelta.parcial:
            resumen = (
                "1 person only partly matches that name (part of a word, or the company), "
                "so nothing was changed. Confirm with the person that this is who they "
                "mean, then call again with the person_id."
            )
        return respuesta(
            resumen,
            campos,
            ["Call the same tool again with person set to one person_id."],
        )
    campos["candidates"] = []
    return respuesta(
        "No person matches that name or id.",
        campos,
        ["Use find_people to search by name or company."],
    )


def respuesta(summary: str, campos: dict, next_steps: list[str]) -> dict:
    """La forma de toda respuesta: `summary` lo primero y `next_steps` lo último."""
    return {"summary": summary, **campos, "next_steps": list(next_steps)}
