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
   puestos por el equipo. Si no existe se crea, y solo entonces lleva nombre y
   origen. Lo mismo con la empresa: aquí solo se llama a buscar y a crear, nunca
   a actualizar.
2. Su empresa, si se sabe cuál es con la misma regla de `hubspot_sync._dominio`
   (dominio puesto a mano, o el del research si no quedó sin confirmar) y nunca
   a partir de un dominio de correo gratuito. Antes de preguntar a HubSpot se
   mira si ya tenemos apuntada la empresa de ese dominio: el índice de búsqueda
   de HubSpot va con retraso, y dos personas de la misma empresa seguidas
   acabarían creando la empresa dos veces.
3. Cada nota de `lista_notas`, una sola vez, con su contexto delante y con la
   hora en que se apuntó. Quien no tiene ninguna nota recibe una que dice que
   se habló con esa persona.

**Un rato de gracia.** A quien no tiene ninguna nota no se le toca hasta que
pasan `MINUTOS_GRACIA` desde que se marcó: marcar "talked" y ponerse a escribir
la nota es lo normal, y un toque por error se deshace en segundos. Con una nota
ya apuntada va enseguida, y entonces la nota de "se habló" ya no se escribe.

**Nunca se inventa un correo.** El único que vale es `prospects.email`, el del
perfil público del club, que es el mismo que usa `hubspot_sync`. Sin correo no
hay contacto (`sin_email`) y se vuelve a mirar solo cada pocos minutos, sin
llamar a HubSpot. A diferencia de `hubspot_sync`, aquí un correo personal
(Gmail…) sí vale: es el que la propia persona puso en su perfil, y a quien se
conoció en persona hay que poder escribirle.

**Cada nota, una vez.** Antes de llamar se reserva la nota (`hubspot_at`); una
nota reservada no se vuelve a mandar. La reserva solo se devuelve cuando es
seguro que la nota NO se creó (un freno de antes de llamar, no se pudo conectar,
o HubSpot contestó un 4xx). Si no se sabe -- un timeout de lectura, un 5xx, una
respuesta sin id, un fallo al apuntarla -- la reserva se queda, no se reintenta
y la persona pasa a `sin_confirmar`, que el panel enseña: mejor avisar de una
nota dudosa que dejar dos iguales en el CRM.

**Desmarcar "talked" no borra nada.** Este módulo no tiene ninguna llamada que
borre: solo deja de mirar a esa persona.

Los frenos son los de siempre y no se relaja ninguno: `hubspot_activo`, el kill
switch, el presupuesto del mes y, dentro del cliente (`tools/hubspot.py`), la
llave, la pausa y el freno por llave rechazada. Tiene su interruptor propio,
`hubspot_evento_activo`, y su cupo diario de llamadas propio,
`hubspot_evento_por_dia`, para no gastar el de la sincronización general (ni al
revés). `sincronizar_pendientes` nunca lanza.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import db, db_config, guards
from ..ingest.profile_hints import FREE_MAIL_DOMAINS
from ..research.worker import DEGRADED_KEY
from ..tools import hubspot
from . import hubspot_sync

logger = logging.getLogger(__name__)

CLAVE_ACTIVO = "hubspot_evento_activo"
# Si la opción "Founders Club" de su `source` ya se comprobó alguna vez. Se guarda
# para no gastar esas llamadas en cada arranque del worker.
CLAVE_ORIGEN_LISTO = "hubspot_origen_listo"

# Cuánta gente toca HubSpot en una pasada. La pasada va en cada vuelta del bucle
# (ver `ingest/loop._hubspot_evento`), así que tres por vuelta sobran para un
# evento y una vuelta nunca se queda atascada aquí.
PERSONAS_POR_PASADA = 3
NOTAS_POR_PERSONA = 10
# Quien no tiene correo no cuesta ninguna llamada, pero tampoco puede dar vueltas
# sin fin: como mucho se miran estas filas por pasada.
FILAS_POR_PASADA = 25
# Y un tope de reloj: pasado este tiempo no se empieza con nadie más. Con el
# cliente sin reintentos, un HubSpot caído cuesta como mucho un timeout.
SEGUNDOS_POR_PASADA = 45

# Cuánto se espera a quien está marcado pero aún no tiene ninguna nota.
MINUTOS_GRACIA = 15
# Cada cuánto se vuelve a mirar si ya hay correo de quien no lo tenía.
MINUTOS_RECOMPROBAR = 5
# La espera tras un fallo se dobla en cada intento (5, 10, 20… hasta 6 horas): una
# persona que HubSpot rechaza siempre no puede gastarse el cupo diario de llamadas.
MINUTOS_REINTENTO = 5
MINUTOS_REINTENTO_MAX = 360
# Si un worker muere a media persona, cuándo puede cogerla otro.
MINUTOS_RESERVA = 10

ESTADO_SINCRONIZADA = "sincronizada"
ESTADO_SIN_EMAIL = "sin_email"
ESTADO_SIN_CONFIRMAR = "sin_confirmar"
ESTADO_ERROR = "error"

ACCION_SINCRONIZADA = "hubspot_evento_sincronizada"
ACCION_FALLIDA = "hubspot_evento_fallida"

# Las paradas que no son culpa de la persona: no gastan intento y cortan la pasada.
PARADAS = (
    "HubSpotNoConfigurado",
    "HubSpotPausado",
    "HubSpotTopeDiario",
    "HubSpotRateLimit",
    "KillSwitchActive",
)
# Lo que se lee en el panel (`lista_asistentes.hubspot_error`): en inglés.
_TEXTO_PARADA = {
    "HubSpotTopeDiario": "Daily HubSpot call limit for events reached; it continues tomorrow",
    "HubSpotPausado": "HubSpot sync is turned off in Settings",
    "HubSpotNoConfigurado": "No HubSpot key in Settings",
    "HubSpotRateLimit": "HubSpot is rate limiting; retrying shortly",
    "KillSwitchActive": "The agent is paused",
}
_TEXTO_LLAVE = "HubSpot rejected the key; check it in Settings"
TEXTO_SIN_CONFIRMAR = "A note may not have reached HubSpot; check this contact there"

# Si la opción "Founders Club" de su `source` está lista, en este proceso.
_origen_listo: bool | None = None


class NotaSinConfirmar(Exception):
    """Se mandó una nota y no se sabe si HubSpot la creó. No se reintenta."""

    def __init__(self, causa: BaseException) -> None:
        super().__init__(f"{type(causa).__name__}: {causa}")
        self.causa = causa


def _cliente():
    # Con su propio cupo diario y sin reintentos dentro del cliente: esta pasada
    # vuelve en la vuelta siguiente del bucle, que es su reintento.
    return hubspot.HubSpot(ambito=hubspot.AMBITO_EVENTO, reintentar=False)


def _reloj() -> float:
    return time.monotonic()


def _status(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _es_parada(exc: BaseException) -> bool:
    """Llave rechazada, límite de peticiones o un freno: cosa de la integración."""
    return type(exc).__name__ in PARADAS or _status(exc) in (401, 403, 429)


def _no_se_creo(exc: BaseException) -> bool:
    """Si es seguro que la petición que falló no escribió nada en HubSpot."""
    if getattr(exc, "sin_enviar", False) or type(exc).__name__ == "KillSwitchActive":
        return True
    status = _status(exc)
    return status is not None and 400 <= status < 500


# --- a quién le toca ---------------------------------------------------------

# Coge a UNA persona y le pone la marca del intento en la misma sentencia, con
# `skip locked`: dos workers no pueden llevarse a la misma.
_SIGUIENTE_SQL = """
with siguiente as (
    select a.lista_id, a.slack_user_id
      from lista_asistentes a
     where a.hablado_at is not null
       and (a.hablado_at < now() - make_interval(mins => %(gracia)s)
            or exists (select 1 from lista_notas n
                        where n.lista_id = a.lista_id and n.slack_user_id = a.slack_user_id))
       and (
            (a.hubspot_estado is null
             and (a.hubspot_intento_at is null
                  or a.hubspot_intento_at < now() - make_interval(mins => %(reserva)s)))
         or (a.hubspot_estado in ('sincronizada', 'sin_confirmar')
             and exists (select 1 from lista_notas n
                          where n.lista_id = a.lista_id
                            and n.slack_user_id = a.slack_user_id
                            and n.hubspot_at is null))
         or (a.hubspot_estado = 'sin_email'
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
            "gracia": MINUTOS_GRACIA,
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


def _correo(persona: dict) -> str | None:
    """El correo del perfil del club, o None. Ningún otro: no se deduce ni se adivina."""
    email = (persona.get("email") or "").strip().casefold()
    return email if "@" in email else None


def _apuntar(asistente: dict, **columnas) -> None:
    asignaciones = ", ".join(f"{columna} = %s" for columna in columnas)
    db.execute(
        f"update lista_asistentes set {asignaciones} where lista_id = %s and slack_user_id = %s",
        (*columnas.values(), asistente["lista_id"], asistente["slack_user_id"]),
    )
    asistente.update(columnas)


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


def _detalle(exc: BaseException) -> str:
    status = _status(exc)
    return f"HTTP {status}" if status else type(exc).__name__


def _texto_error(paso: str, exc: BaseException) -> str:
    parada = _TEXTO_PARADA.get(type(exc).__name__)
    if parada:
        return parada
    if _status(exc) in (401, 403):
        return _TEXTO_LLAVE
    if _status(exc) == 429:
        return _TEXTO_PARADA["HubSpotRateLimit"]
    return f"Couldn't {paso} ({_detalle(exc)}); retrying automatically"[:300]


# --- el contacto -------------------------------------------------------------


def _origen(cliente) -> bool:
    """Si a un contacto nuevo se le puede poner `source = Founders Club`.

    `asegurar_propiedades` añade esa opción a la enumeración del equipo sin tocar
    las suyas; si su portal no tiene esa propiedad, el contacto va sin origen
    antes que con un valor que HubSpot rechazaría. Son varias llamadas, así que
    solo se hace cuando hay un contacto nuevo que crear, y una vez comprobado se
    guarda en config para no repetirlo en cada arranque."""
    global _origen_listo
    if _origen_listo is None:
        if db_config.value(CLAVE_ORIGEN_LISTO, False):
            _origen_listo = True
        else:
            resultado = cliente.asegurar_propiedades()
            _origen_listo = isinstance(resultado, dict) and resultado.get("source") in (
                "ya estaba",
                "añadida",
            )
            if _origen_listo:
                db.execute(
                    "insert into config (key, value) values (%s, 'true'::jsonb) "
                    "on conflict (key) do update set value = excluded.value, updated_at = now()",
                    (CLAVE_ORIGEN_LISTO,),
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


def _resolver_contacto(cliente, asistente: dict, persona: dict, email: str) -> str:
    """Busca el contacto por correo y, solo si no está, lo crea. A uno que ya
    existe no se le toca nada: aquí no se llama a ningún método que actualice."""
    contact_id = cliente.buscar_contacto_por_email(email)
    if not contact_id:
        contact_id = cliente.crear_contacto(
            email, _propiedades_contacto(cliente, asistente, persona, email)
        )
    _apuntar(asistente, hubspot_contact_id=contact_id)
    return contact_id


# --- la empresa --------------------------------------------------------------


def _empresa_conocida(persona: dict) -> tuple[str | None, str | None]:
    """El dominio que se puede escribir y el nombre de la empresa, o (None, None).

    La misma regla que `hubspot_sync`: un dominio puesto a mano vale siempre; el
    del research, solo con un dossier sano que no lo marque como sin confirmar.
    Sin dossier no se sabe si está confirmado, así que no se usa. Y nunca un
    dominio de correo gratuito: gmail.com no es la empresa de nadie."""
    if not persona:
        return None, None
    dossier = hubspot_sync._dossier(persona["id"])
    if dossier is None or dossier.get(DEGRADED_KEY):
        dominio = persona.get("company_domain_override") or ""
        dossier = {}
    else:
        dominio, _ = hubspot_sync._dominio(persona, dossier)
    dominio = hubspot.normalizar_dominio(dominio or "")
    if not dominio or dominio in FREE_MAIL_DOMAINS:
        return None, None
    nombre = hubspot_sync._nombre_empresa(persona, dossier)
    # El nombre lo escribe un modelo a partir de webs ajenas: la misma red que
    # `hubspot_sync._auditar`, pero aquí solo se cae el nombre, no la persona.
    if nombre and hubspot_sync._tiene_rastro_de_slack(nombre):
        nombre = None
    return dominio, nombre


def _empresa_ya_apuntada(dominio: str) -> str | None:
    """El id de HubSpot que ya tenemos para ese dominio, de otra persona de un evento.

    Va antes que la búsqueda en HubSpot: su índice tarda en ver una empresa recién
    creada, y sin esto la segunda persona de la misma empresa la crearía otra vez. Solo
    se fía del dominio con el que ESTE módulo guardó el id; el de `prospects` no sirve,
    porque el dominio de una ficha puede cambiar después de sincronizarse y el id
    apuntaría a otra empresa."""
    fila = db.fetch_one(
        "select hubspot_company_id from lista_asistentes "
        "where hubspot_company_dominio = %s and hubspot_company_id is not null limit 1",
        (dominio,),
    )
    return fila["hubspot_company_id"] if fila else None


def _asociar_empresa(cliente, asistente: dict, persona: dict, contact_id: str) -> None:
    dominio, nombre = _empresa_conocida(persona)
    if not dominio:
        return
    company_id = _empresa_ya_apuntada(dominio)
    if company_id:
        try:
            cliente.asociar_contacto_con_empresa(contact_id, company_id)
        except Exception as exc:
            if _status(exc) != 404:
                raise
            # La que teníamos apuntada ya no existe en HubSpot: se busca de nuevo.
            company_id = None
    if not company_id:
        company_id = cliente.buscar_empresa_por_dominio(dominio)
        if not company_id:
            company_id = cliente.crear_empresa(dominio, {"name": nombre} if nombre else {})
        cliente.asociar_contacto_con_empresa(contact_id, company_id)
    _apuntar(asistente, hubspot_company_id=company_id, hubspot_company_dominio=dominio)


# --- las notas ---------------------------------------------------------------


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


def _mandar_nota(cliente, texto: str, contact_id: str, momento, soltar) -> str:
    """Manda una nota ya reservada. `soltar` devuelve la reserva, y solo se llama
    cuando es seguro que no se creó; si no se sabe, lanza `NotaSinConfirmar` con la
    reserva puesta, que es lo que impide mandarla otra vez."""
    try:
        return cliente.crear_nota(texto, contact_id=contact_id, momento=momento, reintentar=False)
    except Exception as exc:
        if _no_se_creo(exc):
            soltar()
            raise
        raise NotaSinConfirmar(exc) from exc


def _escribir_nota(cliente, nota: dict, texto: str, contact_id: str) -> bool:
    """Reserva, escribe y apunta una nota. False si otro worker ya la tenía."""
    reservada = db.fetch_one(
        "update lista_notas set hubspot_at = now() "
        "where id = %s and hubspot_at is null returning id",
        (nota["id"],),
    )
    if reservada is None:
        return False

    def soltar() -> None:
        db.execute(
            "update lista_notas set hubspot_at = null where id = %s and hubspot_note_id is null",
            (nota["id"],),
        )

    note_id = _mandar_nota(cliente, texto, contact_id, nota.get("created_at"), soltar)
    try:
        db.execute(
            "update lista_notas set hubspot_note_id = %s where id = %s", (note_id, nota["id"])
        )
    except Exception:
        # Ya está en HubSpot: se queda reservada y sin id, que es `sin_confirmar`.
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

    def soltar() -> None:
        db.execute(
            "update lista_asistentes set hubspot_encuentro_at = null "
            "where lista_id = %s and slack_user_id = %s and hubspot_encuentro_note_id is null",
            clave,
        )

    note_id = _mandar_nota(
        cliente, texto_encuentro(asistente, zona), contact_id, asistente.get("hablado_at"), soltar
    )
    try:
        _apuntar(asistente, hubspot_encuentro_note_id=note_id)
    except Exception:
        logger.exception("hubspot evento: nota de encuentro escrita (%s) pero sin apuntar", note_id)
    return True


def _hay_sin_confirmar(asistente: dict) -> bool:
    """Si a esta persona le queda alguna nota reservada y sin id: se mandó (o se
    estaba mandando cuando murió el worker) y no se sabe si llegó."""
    clave = (asistente["lista_id"], asistente["slack_user_id"])
    return (
        db.fetch_one(
            "select 1 as hay from lista_notas where lista_id = %s and slack_user_id = %s "
            "and hubspot_at is not null and hubspot_note_id is null "
            "union all "
            "select 1 from lista_asistentes where lista_id = %s and slack_user_id = %s "
            "and hubspot_encuentro_at is not null and hubspot_encuentro_note_id is null "
            "limit 1",
            (*clave, *clave),
        )
        is not None
    )


# --- la escritura de una persona ---------------------------------------------


def _escribir_todo(
    cliente, asistente: dict, persona: dict, email: str | None, paso: list[str]
) -> dict:
    contact_id = asistente["hubspot_contact_id"]
    if not contact_id:
        paso[0] = "create the contact"
        contact_id = _resolver_contacto(cliente, asistente, persona, email)

    if not asistente["hubspot_company_id"]:
        paso[0] = "link the company"
        _asociar_empresa(cliente, asistente, persona, contact_id)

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
    return {
        "contact_id": contact_id,
        "company_id": asistente["hubspot_company_id"],
        "notas": escritas,
    }


def _escribir(cliente, asistente: dict, persona: dict, email: str | None, paso: list[str]) -> dict:
    """Contacto, empresa y notas de una persona. Cada cosa que sale bien se apunta
    en el momento, así que un fallo a medias no repite lo ya hecho.

    `paso` lleva lo que se estaba haciendo, para decirlo si falla."""
    de_antes = bool(asistente["hubspot_contact_id"])
    try:
        return _escribir_todo(cliente, asistente, persona, email, paso)
    except Exception as exc:
        if not (de_antes and email and _status(exc) == 404):
            raise
        # El contacto que teníamos apuntado ya no existe en HubSpot (lo borraron):
        # se vuelve a resolver por correo, una sola vez. Un 404 es seguro que no
        # escribió nada, así que la nota que falló ya está libre otra vez.
        logger.warning(
            "hubspot evento: el contacto %s de %s ya no existe; se resuelve de nuevo",
            asistente["hubspot_contact_id"],
            asistente["slack_user_id"],
        )
        _apuntar(
            asistente,
            hubspot_contact_id=None,
            hubspot_company_id=None,
            hubspot_company_dominio=None,
        )
        return _escribir_todo(cliente, asistente, persona, email, paso)


def _sincronizar_una(cliente, asistente: dict) -> bool | None:
    """Una persona ya cogida. True si se escribió todo lo que había, None si no se
    puede escribir todavía (sin correo: no costó ninguna llamada) y False si
    HubSpot falló o está parado, que corta la pasada."""
    persona = _persona(asistente["slack_user_id"])
    prospect_id = str(persona["id"]) if persona else None
    clave = (asistente["lista_id"], asistente["slack_user_id"])
    email = _correo(persona)
    if not asistente["hubspot_contact_id"] and email is None:
        _apuntar(asistente, hubspot_estado=ESTADO_SIN_EMAIL, hubspot_error=None)
        return None

    paso = ["reach HubSpot"]
    try:
        hecho = _escribir(cliente, asistente, persona, email, paso)
    except Exception as exc:  # noqa: BLE001 - se apunta en la fila y se reintenta
        logger.warning(
            "hubspot evento: %s no se pudo sincronizar (%s: %s)",
            asistente["slack_user_id"],
            type(exc).__name__,
            exc,
        )
        registrar = True
        try:
            if isinstance(exc, NotaSinConfirmar):
                # No se reintenta ni gasta intento: la nota se queda reservada. La hora
                # del intento es la que enfría la pasada (`_enfriando`).
                db.execute(
                    "update lista_asistentes set hubspot_estado = 'sin_confirmar', "
                    "hubspot_intento_at = now(), "
                    "hubspot_error = %s where lista_id = %s and slack_user_id = %s",
                    (
                        (
                            f"Couldn't confirm a note reached HubSpot ({_detalle(exc.causa)}); "
                            "check this contact there"
                        ),
                        *clave,
                    ),
                )
            elif _es_parada(exc):
                # No es culpa de esta persona: no gasta intento, y quien aún no
                # tenía estado vuelve a estar libre para la pasada siguiente.
                registrar = False
                db.execute(
                    "update lista_asistentes set hubspot_error = %s, "
                    "hubspot_intento_at = case when hubspot_estado is null then null "
                    "else hubspot_intento_at end where lista_id = %s and slack_user_id = %s",
                    (_texto_error(paso[0], exc), *clave),
                )
            else:
                db.execute(
                    "update lista_asistentes set hubspot_estado = 'error', hubspot_error = %s, "
                    "hubspot_intentos = hubspot_intentos + 1, hubspot_intento_at = now() "
                    "where lista_id = %s and slack_user_id = %s",
                    (_texto_error(paso[0], exc), *clave),
                )
        except Exception:
            logger.exception("hubspot evento: no se pudo apuntar el fallo")
        if registrar:
            hubspot_sync._registrar(
                ACCION_FALLIDA,
                {"lista_id": str(asistente["lista_id"]), "motivo": f"{type(exc).__name__}: {exc}"},
                prospect_id,
            )
        return False

    # Con una nota reservada y sin id no se puede decir "al día": se enseña.
    dudosa = _hay_sin_confirmar(asistente)
    db.execute(
        "update lista_asistentes set hubspot_estado = %s, hubspot_at = now(), "
        "hubspot_error = %s, hubspot_intentos = 0 where lista_id = %s and slack_user_id = %s",
        (
            ESTADO_SIN_CONFIRMAR if dudosa else ESTADO_SINCRONIZADA,
            TEXTO_SIN_CONFIRMAR if dudosa else None,
            *clave,
        ),
    )
    hubspot_sync._registrar(
        ACCION_SINCRONIZADA, {"lista_id": str(asistente["lista_id"]), **hecho}, prospect_id
    )
    return True


# --- la pasada ---------------------------------------------------------------

# Tras una nota que no se pudo confirmar (HubSpot contestó con un 5xx o no contestó) no
# se manda nada más durante este rato. Sin esto, una caída de diez minutos dejaría una
# nota aparcada en cada vuelta, y una nota aparcada no se reenvía nunca.
MINUTOS_ENFRIAR = 10


def _enfriando() -> bool:
    return (
        db.fetch_one(
            "select 1 as hay from lista_asistentes where hubspot_estado = 'sin_confirmar' "
            "and hubspot_intento_at > now() - make_interval(mins => %s) limit 1",
            (MINUTOS_ENFRIAR,),
        )
        is not None
    )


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

    # Crear el cliente no llama a nadie. Con el cupo del día gastado la pasada se
    # salta entera aquí, sin coger a nadie ni apuntar nada en cada vuelta.
    cliente = _cliente()
    if cliente.llamadas_restantes() <= 0 or _enfriando():
        return 0

    fin = _reloj() + SEGUNDOS_POR_PASADA
    hechas = 0
    con_llamadas = 0
    for _ in range(FILAS_POR_PASADA):
        if con_llamadas >= PERSONAS_POR_PASADA or _reloj() >= fin:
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
    """Una pasada: devuelve cuántas personas quedaron escritas en HubSpot. Nunca lanza."""
    try:
        return _sincronizar()
    except Exception:
        logger.exception("hubspot evento: fallo inesperado; se reintenta en la vuelta siguiente")
        return 0
