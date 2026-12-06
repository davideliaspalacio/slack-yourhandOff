"""Las notas de un evento, directas al HubSpot de Handoff (migración 0050).

En el retiro, Anthony marca "talked" y apunta una nota desde el móvil. Cada una
de esas personas tiene que quedar como contacto en HubSpot, con sus notas, sin
que nadie la pase a mano: así el equipo comercial puede hacer el seguimiento
sin esperarle. Esto es aparte de `hubspot_sync` (que lleva al CRM a quien pasa
a `contactado` con la conclusión del research): aquí manda lo que una persona
de Handoff vio y escribió en persona, así que no hace falta dossier.

Qué se escribe, y en qué orden:

1. El contacto, buscado por correo. Si ya existe en HubSpot se usa tal cual y
   no se le cambia nada: puede ser un cliente con su nombre y su `source` bien
   puestos por el equipo. Solo a un contacto nuevo se le ponen nombre y origen.
2. Su empresa, si se sabe cuál es con la misma regla de `hubspot_sync._dominio`
   (dominio puesto a mano, o el del research si no quedó sin confirmar). Sin
   eso no se asocia ninguna: un dominio adivinado ataría a esta persona a la
   empresa de otro.
3. Cada nota de `lista_notas`, una sola vez, con su contexto delante. Quien no
   tiene ninguna nota recibe una que dice que se habló con esa persona.

**Nunca se inventa un correo.** El único que vale es `prospects.email`, el del
perfil público del club, que es el mismo en que confía `hubspot_sync._correo`.
Sin correo no hay contacto (`sin_email`), y con un correo gratuito tampoco
(`correo_personal`, por lo mismo que en 0035: duplicaría a alguien que el equipo
ya tiene con el de trabajo). Las dos cosas se vuelven a mirar solas cada pocos
minutos, sin llamar a HubSpot, por si el dato aparece.

**Cada nota, una vez.** Antes de llamar se reserva la nota (`hubspot_at`); una
nota reservada no se vuelve a mandar. Si HubSpot falla, la reserva se devuelve y
se reintenta; si lo que falla es apuntar el id después de escribirla, se queda
reservada: mejor una nota sin id aquí que dos iguales en el CRM.

**Desmarcar "talked" no borra nada.** Este módulo no tiene ninguna llamada que
borre: solo deja de mirar a esa persona.

Los frenos son los de siempre y no se relaja ninguno: `hubspot_activo`, el kill
switch, el presupuesto del mes y, dentro del cliente (`tools/hubspot.py`), la
llave, la pausa y el tope diario de llamadas. Además tiene su interruptor
propio, `hubspot_evento_activo`. `sincronizar_pendientes` nunca lanza.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import db, db_config, guards
from ..research.worker import DEGRADED_KEY
from . import hubspot_sync

logger = logging.getLogger(__name__)

CLAVE_ACTIVO = "hubspot_evento_activo"

# Cuánta gente toca HubSpot en una pasada. La pasada va en cada vuelta del bucle
# (ver `ingest/loop._hubspot_evento`), así que tres por vuelta sobran para un
# evento y una vuelta nunca se queda atascada aquí.
PERSONAS_POR_PASADA = 3
NOTAS_POR_PERSONA = 10
# Quien no tiene correo no cuesta ninguna llamada, pero tampoco puede dar vueltas
# sin fin: como mucho se miran estas filas por pasada.
FILAS_POR_PASADA = 25

# Cada cuánto se vuelve a mirar si ya hay correo de quien no lo tenía.
MINUTOS_RECOMPROBAR = 5
# La espera tras un fallo se dobla en cada intento (5, 10, 20… hasta 6 horas): una
# persona que HubSpot rechaza siempre no puede gastarse el tope diario de llamadas.
MINUTOS_REINTENTO = 5
MINUTOS_REINTENTO_MAX = 360
# Si un worker muere a media persona, cuándo puede cogerla otro.
MINUTOS_RESERVA = 10

ESTADO_SINCRONIZADA = "sincronizada"
ESTADO_SIN_EMAIL = "sin_email"
ESTADO_CORREO_PERSONAL = "correo_personal"
ESTADO_ERROR = "error"

ACCION_SINCRONIZADA = "hubspot_evento_sincronizada"
ACCION_FALLIDA = "hubspot_evento_fallida"

# Las paradas que no son culpa de la persona: no gastan intento y cortan la pasada.
PARADAS = (*hubspot_sync.PARADAS_HUBSPOT, "HubSpotTopeDiario", "KillSwitchActive")
# Lo que se lee en el panel (`lista_asistentes.hubspot_error`): en inglés.
_TEXTO_PARADA = {
    "HubSpotTopeDiario": "Daily HubSpot call limit reached; it continues tomorrow",
    "HubSpotPausado": "HubSpot sync is turned off in Settings",
    "HubSpotNoConfigurado": "No HubSpot key in Settings",
    "KillSwitchActive": "The agent is paused",
}
_HTTP = re.compile(r"HTTP (\d{3})")

# Si la opción "Founders Club" de su `source` está lista. Se comprueba una vez por
# proceso y solo cuando hay un contacto nuevo que crear: son varias llamadas.
_origen_listo: bool | None = None


def _cliente():
    return hubspot_sync._cliente()


# --- a quién le toca ---------------------------------------------------------

# Coge a UNA persona y le pone la marca del intento en la misma sentencia, con
# `skip locked`: dos workers no pueden llevarse a la misma.
_SIGUIENTE_SQL = """
with siguiente as (
    select a.lista_id, a.slack_user_id
      from lista_asistentes a
     where a.hablado_at is not null
       and (
            (a.hubspot_estado is null
             and (a.hubspot_intento_at is null
                  or a.hubspot_intento_at < now() - make_interval(mins => %(reserva)s)))
         or (a.hubspot_estado = 'sincronizada'
             and exists (select 1 from lista_notas n
                          where n.lista_id = a.lista_id
                            and n.slack_user_id = a.slack_user_id
                            and n.hubspot_at is null))
         or (a.hubspot_estado in ('sin_email', 'correo_personal')
             and a.hubspot_intento_at < now() - make_interval(mins => %(recomprobar)s))
         or (a.hubspot_estado = 'error'
             and a.hubspot_intento_at < now() - make_interval(mins => least(
                    %(reintento)s * power(2, least(greatest(a.hubspot_intentos - 1, 0), 10)),
                    %(reintento_max)s)::int))
       )
     order by a.hubspot_intento_at nulls first, a.hablado_at
     limit 1
       for update of a skip locked
)
update lista_asistentes a
   set hubspot_intento_at = now()
  from siguiente s, listas_evento l
 where a.lista_id = s.lista_id and a.slack_user_id = s.slack_user_id and l.id = a.lista_id
returning a.lista_id, a.slack_user_id, a.nombre, a.hablado_at, a.hablado_por,
          a.hubspot_estado, a.hubspot_contact_id, a.hubspot_company_id,
          a.hubspot_encuentro_at, l.nombre as lista_nombre
"""


def _siguiente() -> dict | None:
    return db.fetch_one(
        _SIGUIENTE_SQL,
        {
            "reserva": MINUTOS_RESERVA,
            "recomprobar": MINUTOS_RECOMPROBAR,
            "reintento": MINUTOS_REINTENTO,
            "reintento_max": MINUTOS_REINTENTO_MAX,
        },
    )


def _persona(slack_user_id: str) -> dict:
    """La ficha del agente de esta persona, o un dict vacío si aún no tiene."""
    fila = db.fetch_one(
        "select id, full_name, email, company_name, company_name_override, "
        "company_domain, company_domain_override from prospects where slack_user_id = %s",
        (slack_user_id,),
    )
    return fila or {}


def _apuntar(asistente: dict, **columnas) -> None:
    asignaciones = ", ".join(f"{columna} = %s" for columna in columnas)
    db.execute(
        f"update lista_asistentes set {asignaciones} where lista_id = %s and slack_user_id = %s",
        (*columnas.values(), asistente["lista_id"], asistente["slack_user_id"]),
    )


# --- los textos que van a HubSpot (en inglés: los lee el equipo) -------------


def _zona() -> ZoneInfo:
    nombre = db_config.value("zona_horaria", "America/New_York")
    try:
        return ZoneInfo(nombre)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/New_York")


def _fecha(momento: datetime | None, zona: ZoneInfo) -> str:
    if momento is None:
        return "date unknown"
    local = momento.astimezone(zona)
    return f"{local:%b} {local.day}, {local.year}"


def _html(texto: str) -> str:
    """El cuerpo de una nota de HubSpot es HTML: lo que alguien dictó no puede
    romperlo, y sus saltos de línea tienen que verse."""
    return html.escape(texto, quote=False).replace("\n", "<br>")


def texto_nota(lista: str, nota: dict, zona: ZoneInfo) -> str:
    autor = (nota.get("autor") or "").strip() or "the Handoff team"
    cabecera = f"{lista} — note by {autor}, {_fecha(nota.get('created_at'), zona)}:"
    return f"{_html(cabecera)}<br>{_html(nota['texto'].strip())}"


def texto_encuentro(asistente: dict, zona: ZoneInfo) -> str:
    quien = (asistente.get("hablado_por") or "").strip() or "the Handoff team"
    return _html(
        f"{asistente['lista_nombre']} — met in person on "
        f"{_fecha(asistente.get('hablado_at'), zona)} (marked as talked by {quien}). "
        "No note was taken."
    )


def _texto_error(paso: str, exc: BaseException) -> str:
    parada = _TEXTO_PARADA.get(type(exc).__name__)
    if parada:
        return parada
    codigo = _HTTP.search(str(exc))
    detalle = f"HTTP {codigo.group(1)}" if codigo else type(exc).__name__
    return f"Couldn't {paso} ({detalle}); retrying automatically"[:300]


# --- la escritura de una persona ---------------------------------------------


def _origen(cliente) -> bool:
    """Si a un contacto nuevo se le puede poner `source = Founders Club`.

    `asegurar_propiedades` añade esa opción a la enumeración del equipo sin tocar
    las suyas; si su portal no tiene esa propiedad, el contacto va sin origen
    antes que con un valor que HubSpot rechazaría."""
    global _origen_listo
    if _origen_listo is None:
        resultado = cliente.asegurar_propiedades()
        _origen_listo = isinstance(resultado, dict) and resultado.get("source") in (
            "ya estaba",
            "añadida",
        )
    return _origen_listo


def _propiedades_contacto(cliente, asistente: dict, persona: dict, email: str) -> dict:
    propiedades = {"email": email}
    nombre, apellidos = hubspot_sync._nombre_y_apellidos(
        persona.get("full_name") or asistente.get("nombre")
    )
    if nombre:
        propiedades["firstname"] = nombre
    if apellidos:
        propiedades["lastname"] = apellidos
    if _origen(cliente):
        propiedades[hubspot_sync.PROP_CONTACTO_ORIGEN] = hubspot_sync.ORIGEN
    return propiedades


def _empresa_conocida(persona: dict) -> tuple[str | None, str | None]:
    """El dominio que se puede escribir y el nombre de la empresa, o (None, None).

    La misma regla que `hubspot_sync`: un dominio puesto a mano vale siempre; el
    del research, solo con un dossier sano que no lo marque como sin confirmar.
    Sin dossier no se sabe si está confirmado, así que no se usa."""
    if not persona:
        return None, None
    dossier = hubspot_sync._dossier(persona["id"])
    if dossier is None or dossier.get(DEGRADED_KEY):
        dominio = (persona.get("company_domain_override") or "").strip().casefold() or None
        dossier = {}
    else:
        dominio, _ = hubspot_sync._dominio(persona, dossier)
    if not dominio:
        return None, None
    nombre = hubspot_sync._nombre_empresa(persona, dossier)
    # El nombre lo escribe un modelo a partir de webs ajenas: la misma red que
    # `hubspot_sync._auditar`, pero aquí solo se cae el nombre, no la persona.
    if nombre and hubspot_sync._tiene_rastro_de_slack(nombre):
        nombre = None
    return dominio, nombre


def _notas_pendientes(asistente: dict) -> list[dict]:
    return db.fetch_all(
        "select id, texto, autor, created_at from lista_notas "
        "where lista_id = %s and slack_user_id = %s and hubspot_at is null "
        "order by created_at, id limit %s",
        (asistente["lista_id"], asistente["slack_user_id"], NOTAS_POR_PERSONA),
    )


def _tiene_notas(asistente: dict) -> bool:
    return (
        db.fetch_one(
            "select 1 as hay from lista_notas where lista_id = %s and slack_user_id = %s limit 1",
            (asistente["lista_id"], asistente["slack_user_id"]),
        )
        is not None
    )


def _escribir_nota(cliente, nota: dict, texto: str, contact_id: str) -> bool:
    """Reserva, escribe y apunta una nota. False si otro worker ya la tenía."""
    reservada = db.fetch_one(
        "update lista_notas set hubspot_at = now() "
        "where id = %s and hubspot_at is null returning id",
        (nota["id"],),
    )
    if reservada is None:
        return False
    try:
        note_id = cliente.crear_nota(texto, contact_id=contact_id)
    except BaseException:
        db.execute(
            "update lista_notas set hubspot_at = null where id = %s and hubspot_note_id is null",
            (nota["id"],),
        )
        raise
    try:
        db.execute(
            "update lista_notas set hubspot_note_id = %s where id = %s", (note_id, nota["id"])
        )
    except Exception:
        # Ya está en HubSpot: se queda reservada, que es lo que impide mandarla otra vez.
        logger.exception(
            "hubspot evento: nota %s escrita (%s) pero sin apuntar", nota["id"], note_id
        )
    return True


def _escribir_encuentro(cliente, asistente: dict, contact_id: str, zona: ZoneInfo) -> bool:
    """La nota de "se habló con esta persona", con la misma reserva que las demás."""
    clave = (asistente["lista_id"], asistente["slack_user_id"])
    reservada = db.fetch_one(
        "update lista_asistentes set hubspot_encuentro_at = now() "
        "where lista_id = %s and slack_user_id = %s and hubspot_encuentro_at is null "
        "returning slack_user_id",
        clave,
    )
    if reservada is None:
        return False
    try:
        note_id = cliente.crear_nota(texto_encuentro(asistente, zona), contact_id=contact_id)
    except BaseException:
        db.execute(
            "update lista_asistentes set hubspot_encuentro_at = null "
            "where lista_id = %s and slack_user_id = %s and hubspot_encuentro_note_id is null",
            clave,
        )
        raise
    try:
        _apuntar(asistente, hubspot_encuentro_note_id=note_id)
    except Exception:
        logger.exception("hubspot evento: nota de encuentro escrita (%s) pero sin apuntar", note_id)
    return True


def _escribir(cliente, asistente: dict, persona: dict, email: str | None, paso: list[str]) -> dict:
    """Contacto, empresa y notas de una persona. Cada cosa que sale bien se apunta
    en el momento, así que un fallo a medias no repite lo ya hecho.

    `paso` lleva lo que se estaba haciendo, para decirlo si falla."""
    contact_id = asistente["hubspot_contact_id"]
    if not contact_id:
        paso[0] = "create the contact"
        # Primero se busca: a un contacto que ya existe no se le toca nada.
        contact_id = cliente.buscar_contacto_por_email(email)
        if not contact_id:
            contact_id = cliente.crear_o_actualizar_contacto(
                email, _propiedades_contacto(cliente, asistente, persona, email)
            )
        _apuntar(asistente, hubspot_contact_id=contact_id)

    company_id = asistente["hubspot_company_id"]
    if not company_id:
        dominio, nombre = _empresa_conocida(persona)
        if dominio:
            paso[0] = "link the company"
            company_id = cliente.buscar_empresa_por_dominio(dominio)
            if not company_id:
                company_id = cliente.crear_o_actualizar_empresa(
                    dominio, {"name": nombre} if nombre else {}
                )
            cliente.asociar_contacto_con_empresa(contact_id, company_id)
            _apuntar(asistente, hubspot_company_id=company_id)

    paso[0] = "write the note"
    zona = _zona()
    escritas = 0
    if not _tiene_notas(asistente):
        if asistente["hubspot_encuentro_at"] is None:
            escritas += _escribir_encuentro(cliente, asistente, contact_id, zona)
    else:
        for nota in _notas_pendientes(asistente):
            escritas += _escribir_nota(
                cliente, nota, texto_nota(asistente["lista_nombre"], nota, zona), contact_id
            )
    return {"contact_id": contact_id, "company_id": company_id, "notas": escritas}


def _sincronizar_una(cliente, asistente: dict) -> bool | None:
    """Una persona ya cogida. True si quedó al día en HubSpot, None si no se puede
    escribir todavía (sin correo: no costó ninguna llamada) y False si HubSpot
    falló o está parado, que corta la pasada."""
    persona = _persona(asistente["slack_user_id"])
    prospect_id = str(persona["id"]) if persona else None
    email = None
    if not asistente["hubspot_contact_id"]:
        email, motivo = hubspot_sync._correo(persona)
        if email is None:
            estado = (
                ESTADO_CORREO_PERSONAL
                if motivo == hubspot_sync.MOTIVO_SIN_CONTACTO_FREE_MAIL
                else ESTADO_SIN_EMAIL
            )
            _apuntar(asistente, hubspot_estado=estado, hubspot_error=None)
            return None

    paso = ["reach HubSpot"]
    try:
        hecho = _escribir(cliente, asistente, persona, email, paso)
    except Exception as exc:  # noqa: BLE001 - se apunta en la fila y se reintenta
        parada = type(exc).__name__ in PARADAS
        logger.warning(
            "hubspot evento: %s no se pudo sincronizar (%s: %s)",
            asistente["slack_user_id"],
            type(exc).__name__,
            exc,
        )
        try:
            if parada:
                # No es culpa de esta persona: no gasta intento, y quien aún no
                # tenía estado vuelve a estar libre para la pasada siguiente.
                db.execute(
                    "update lista_asistentes set hubspot_error = %s, "
                    "hubspot_intento_at = case when hubspot_estado is null then null "
                    "else hubspot_intento_at end where lista_id = %s and slack_user_id = %s",
                    (_texto_error(paso[0], exc), asistente["lista_id"], asistente["slack_user_id"]),
                )
            else:
                db.execute(
                    "update lista_asistentes set hubspot_estado = 'error', hubspot_error = %s, "
                    "hubspot_intentos = hubspot_intentos + 1, hubspot_intento_at = now() "
                    "where lista_id = %s and slack_user_id = %s",
                    (_texto_error(paso[0], exc), asistente["lista_id"], asistente["slack_user_id"]),
                )
        except Exception:
            logger.exception("hubspot evento: no se pudo apuntar el fallo")
        if not parada:
            hubspot_sync._registrar(
                ACCION_FALLIDA,
                {"lista_id": str(asistente["lista_id"]), "motivo": f"{type(exc).__name__}: {exc}"},
                prospect_id,
            )
        return False

    db.execute(
        "update lista_asistentes set hubspot_estado = 'sincronizada', hubspot_at = now(), "
        "hubspot_error = null, hubspot_intentos = 0 where lista_id = %s and slack_user_id = %s",
        (asistente["lista_id"], asistente["slack_user_id"]),
    )
    hubspot_sync._registrar(
        ACCION_SINCRONIZADA, {"lista_id": str(asistente["lista_id"]), **hecho}, prospect_id
    )
    return True


# --- la pasada ---------------------------------------------------------------


def _sincronizar() -> int:
    if not db_config.value(CLAVE_ACTIVO, True):
        return 0
    if not db_config.value(hubspot_sync.CLAVE_ACTIVO, False):
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        # Sin fila en el ledger: esta pasada va en cada vuelta y lo llenaría.
        logger.info("hubspot evento detenido: %s", exc)
        return 0

    # Crear el cliente no llama a nadie; se hace antes de coger a la primera persona.
    cliente = _cliente()
    hechas = 0
    con_llamadas = 0
    for _ in range(FILAS_POR_PASADA):
        if con_llamadas >= PERSONAS_POR_PASADA:
            break
        asistente = _siguiente()
        if asistente is None:
            break
        resultado = _sincronizar_una(cliente, asistente)
        if resultado is None:
            continue
        con_llamadas += 1
        if not resultado:
            # HubSpot falla o está parado: no se insiste con los demás, que
            # siguen pendientes para la vuelta siguiente.
            break
        hechas += 1
    return hechas


def sincronizar_pendientes() -> int:
    """Una pasada: devuelve cuántas personas quedaron al día en HubSpot. Nunca lanza."""
    try:
        return _sincronizar()
    except Exception:
        logger.exception("hubspot evento: fallo inesperado; se reintenta en la vuelta siguiente")
        return 0
