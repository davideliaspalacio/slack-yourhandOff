"""El resultado de cada contacto, como nota en el HubSpot de Handoff (0055).

`delivery/resultado_contacto.py` guarda lo que alguien dijo en el hilo tras "Contacted"
("Call booked", "Waiting on their reply", "Not a fit", y su nota) y deja la fila en
`hubspot_estado = 'pendiente'`. Esta pasada la lleva al CRM como UNA nota colgada del
contacto y de la empresa que `hubspot_sync` ya creó para esa persona.

Qué decide, y por qué:

- **Aquí no se crea a nadie.** Quién entra en el CRM, con qué correo y con qué empresa
  lo decide `hubspot_sync`, con sus reglas (dominio confirmado, correo de trabajo). Esta
  pasada solo escribe si la persona ya tiene allí contacto o empresa. Si `hubspot_sync`
  decidió dejarla fuera, el resultado queda `omitido`; si aún no le tocó, espera, y a los
  `DIAS_PENDIENTE` se da por `omitido` (y queda dicho en el ledger). Esos días solo
  cuentan con HubSpot encendido: lo que se dijo mientras estaba apagado, o mientras su
  token no valía, sigue pendiente y se escribe cuando vuelve.
- **Un rato de gracia.** Elegir un resultado y añadir una nota es lo normal: no se escribe
  hasta que la fila lleva `MINUTOS_GRACIA` sin cambios, para que salga una nota y no dos.
  Un cambio posterior (de "Waiting on their reply" a "Call booked") es otra nota: en el
  CRM se lee como la historia de ese contacto.
- **Gastar antes de llamar.** La fila pasa a `hecho` ANTES de llamar a HubSpot, con un
  UPDATE condicionado a que siguiera `pendiente` y sin tocar desde que se leyó: dos
  workers no escriben la misma nota. Solo vuelve a `pendiente` cuando es seguro que la
  nota NO se creó (un freno de antes de llamar, no se pudo conectar, un 4xx), hasta
  `MAX_INTENTOS`. Si no se sabe (timeout de lectura, 5xx) queda `fallido` y no se
  reintenta: en HubSpot no hay deshacer, mejor una nota de menos que dos iguales.
- **Qué sale.** El resultado (una etiqueta nuestra de una lista cerrada), cuándo se marcó
  el contacto y la nota que escribió alguien de Handoff. Nunca nada de un mensaje, ni ids
  ni enlaces de Slack (`hubspot_sync._tiene_rastro_de_slack` corta la nota si los trae).
  Y de un contacto que sale de los mensajes directos de AG (`de_dms`) no va NADA, ni el
  resultado ni la nota: lo que sale de una conversación privada solo puede verse en el
  canal privado, y el CRM lo lee todo el equipo. Esa fila queda `omitido`.

Los frenos son los de siempre: `resultado_activo`, `hubspot_activo`, el kill switch, el
tope del mes y, dentro del cliente (`tools/hubspot.py`), la llave, la pausa y el cupo
diario `hubspot_por_dia`. `escribir_pendientes` nunca lanza.
"""

from __future__ import annotations

import html
import logging
from datetime import UTC, datetime

from .. import db, db_config, guards, ledger
from ..delivery import rojos
from . import hubspot_sync

logger = logging.getLogger(__name__)

MINUTOS_GRACIA = 5
# Cuánto se espera antes de volver a intentar una fila que falló.
MINUTOS_REINTENTO = 10
MAX_INTENTOS = 3
FILAS_POR_PASADA = 5
# Cuántos días puede quedarse una fila pendiente (HubSpot apagado, o la persona aún no
# está allí) antes de darla por omitida.
DIAS_PENDIENTE = 7
ACCION_CADUCADO = "hubspot_resultado_omitido"

# Lo que no es culpa de la fila: no gasta intento y corta la pasada.
PARADAS = (
    "HubSpotNoConfigurado",
    "HubSpotPausado",
    "HubSpotTopeDiario",
    "HubSpotRateLimit",
    "KillSwitchActive",
)


def _cliente():
    """El cliente de la API, importado tarde como en `hubspot_sync`. Con el cupo general
    (`hubspot_por_dia`): es una llamada por resultado."""
    from ..tools import hubspot

    return hubspot.HubSpot()


def _status(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _es_parada(exc: BaseException) -> bool:
    return type(exc).__name__ in PARADAS or _status(exc) in (401, 403, 429)


def _no_se_creo(exc: BaseException) -> bool:
    """Si es seguro que la llamada que falló no escribió nada en HubSpot."""
    if getattr(exc, "sin_enviar", False) or type(exc).__name__ == "KillSwitchActive":
        return True
    status = _status(exc)
    return status is not None and 400 <= status < 500


def _fecha(momento: datetime | None) -> str | None:
    if momento is None:
        return None
    local = momento.astimezone(rojos.zona())
    return f"{local:%b} {local.day}, {local.year}"


def texto_nota(fila: dict) -> str | None:
    """El cuerpo (HTML) de la nota de HubSpot, o None si no hay nada que escribir. De un
    contacto que sale de los mensajes directos de AG (`de_dms`) no hay nada que
    escribir, nunca: ni su resultado ni su fecha salen del canal privado."""
    if fila["de_dms"]:
        return None
    lineas = []
    if fila["resultado"]:
        lineas.append(f"Outcome: {rojos.ETIQUETAS_RESULTADO[fila['resultado']]}")
    nota = (fila["nota"] or "").strip()
    if nota and not hubspot_sync._tiene_rastro_de_slack(nota):
        lineas.append(f"Note: {nota}")
    if not lineas:
        return None
    contactado = _fecha(fila["contactado_at"])
    if contactado:
        lineas.append(f"Marked as contacted on {contactado}")
    cabecera = f"Handoff agent · outcome after contacting a {hubspot_sync.ORIGEN} lead"
    return "<br>".join(html.escape(linea, quote=False) for linea in (cabecera, *lineas))


def _caducar(ahora: datetime) -> None:
    """Da por omitido lo que lleva `DIAS_PENDIENTE` esperando a que la persona entre en
    HubSpot. Solo eso: quien ya tiene allí contacto o empresa se puede escribir y no
    caduca nunca (si no se escribió fue por un freno o un token caducado), y los días
    cuentan desde que HubSpot está encendido (`config.updated_at` del interruptor), no
    desde antes. Lo omitido queda en el ledger: solo cuántos."""
    omitidos = db.execute(
        """
        update resultados_contacto r
           set hubspot_estado = 'omitido', actualizado_at = now()
          from prospects p
         where p.id = r.prospect_id
           and r.hubspot_estado = 'pendiente'
           and r.actualizado_at < %(ahora)s - make_interval(days => %(dias)s)
           and p.hubspot_contact_id is null and p.hubspot_company_id is null
           and exists (select 1 from config c
                        where c.key = %(clave)s
                          and c.updated_at < %(ahora)s - make_interval(days => %(dias)s))
        """,
        {"ahora": ahora, "dias": DIAS_PENDIENTE, "clave": hubspot_sync.CLAVE_ACTIVO},
    )
    if omitidos:
        try:
            ledger.record_action(ACCION_CADUCADO, {"filas": omitidos, "dias": DIAS_PENDIENTE})
        except Exception:
            logger.exception("hubspot resultado: no se pudo apuntar lo omitido en el ledger")


def _pendientes(ahora: datetime) -> list[dict]:
    """Lo que ya se puede decidir: pasó la gracia, no está esperando un reintento, y la
    persona ya está en HubSpot o `hubspot_sync` decidió que no entra."""
    return db.fetch_all(
        """
        select r.id::text as id, r.resultado, r.resultado_at, r.nota, r.nota_at, r.de_dms,
               r.contactado_at, r.actualizado_at, r.hubspot_intentos,
               p.hubspot_estado as persona_estado, p.hubspot_contact_id, p.hubspot_company_id
          from resultados_contacto r
          join prospects p on p.id = r.prospect_id
         where r.hubspot_estado = 'pendiente'
           and r.actualizado_at <= %(ahora)s - make_interval(mins => %(gracia)s)
           and (r.hubspot_at is null
                or r.hubspot_at <= %(ahora)s - make_interval(mins => %(reintento)s))
           and (p.hubspot_contact_id is not null or p.hubspot_company_id is not null
                or p.hubspot_estado = 'omitida')
         order by r.actualizado_at, r.id
         limit %(limite)s
        """,
        {
            "ahora": ahora,
            "gracia": MINUTOS_GRACIA,
            "reintento": MINUTOS_REINTENTO,
            "limite": FILAS_POR_PASADA,
        },
    )


def _decidir(fila: dict, estado: str, ahora: datetime, intento: bool = False) -> bool:
    """Pasa una fila `pendiente` a `estado`, solo si nadie la tocó desde que se leyó (un
    clic posterior la deja pendiente otra vez, con su gracia nueva). No toca
    `actualizado_at`: es lo que dice cuándo cambió lo que hay que escribir."""
    return (
        db.fetch_one(
            "update resultados_contacto set hubspot_estado = %s, hubspot_at = %s, "
            "hubspot_intentos = hubspot_intentos + %s "
            "where id = %s and hubspot_estado = 'pendiente' and actualizado_at = %s "
            "returning id",
            (estado, ahora, 1 if intento else 0, fila["id"], fila["actualizado_at"]),
        )
        is not None
    )


def _devolver(fila: dict, gastar: bool) -> None:
    """La nota NO se creó: de vuelta a `pendiente` (o `fallido` si ya van `MAX_INTENTOS`).
    Con `gastar=False` el intento no cuenta: fue un freno, no un fallo de esta fila."""
    if gastar and fila["hubspot_intentos"] + 1 >= MAX_INTENTOS:
        estado, menos = "fallido", 0
    else:
        estado, menos = "pendiente", 0 if gastar else 1
    db.execute(
        "update resultados_contacto set hubspot_estado = %s, "
        "hubspot_intentos = greatest(hubspot_intentos - %s, 0) "
        "where id = %s and hubspot_estado = 'hecho'",
        (estado, menos, fila["id"]),
    )


def _escribir_una(cliente, fila: dict, ahora: datetime) -> bool | None:
    """True si la nota quedó en HubSpot, None si se decidió no escribirla o falló solo
    esta fila, False si HubSpot no está disponible y la pasada no debe insistir."""
    texto = texto_nota(fila)
    sin_destino = not (fila["hubspot_contact_id"] or fila["hubspot_company_id"])
    if texto is None or sin_destino:
        _decidir(fila, "omitido", ahora)
        return None
    if not _decidir(fila, "hecho", ahora, intento=True):
        return None  # otro worker la tiene, o cambió mientras tanto
    try:
        nota_id = cliente.crear_nota(
            texto,
            contact_id=fila["hubspot_contact_id"],
            company_id=fila["hubspot_company_id"],
            momento=fila["resultado_at"] or fila["nota_at"],
            reintentar=False,
        )
    except Exception as exc:  # noqa: BLE001 - qué pasó decide si se reintenta
        parada = _es_parada(exc)
        logger.warning("hubspot resultado: no se escribió %s: %s", fila["id"], type(exc).__name__)
        try:
            if _no_se_creo(exc) or parada:
                _devolver(fila, gastar=not parada)
            else:
                # No se sabe si se creó: no se reintenta.
                db.execute(
                    "update resultados_contacto set hubspot_estado = 'fallido' "
                    "where id = %s and hubspot_estado = 'hecho'",
                    (fila["id"],),
                )
        except Exception:
            # La fila se queda `hecho`: se pierde esta nota antes que escribirla dos veces.
            logger.exception("hubspot resultado: no se pudo soltar la reserva de %s", fila["id"])
        return False if parada else None
    try:
        db.execute(
            "update resultados_contacto set hubspot_id = %s where id = %s", (nota_id, fila["id"])
        )
    except Exception:
        logger.exception("hubspot resultado: %s escrita (%s) pero sin apuntar", fila["id"], nota_id)
    return True


def _escribir(ahora: datetime) -> int:
    if not rojos.activo("resultado_activo"):
        return 0
    if db_config.value(hubspot_sync.CLAVE_ACTIVO, False) is not True:
        return 0
    _caducar(ahora)
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        logger.info("hubspot resultado: detenido: %s", exc)
        return 0
    filas = _pendientes(ahora)
    if not filas:
        return 0
    try:
        cliente = _cliente()
    except Exception as exc:  # noqa: BLE001 - sin cliente no se escribe nada y ya está
        logger.info("hubspot resultado: cliente no disponible: %s", exc)
        return 0
    hechas = 0
    for fila in filas:
        resultado = _escribir_una(cliente, fila, ahora)
        if resultado is False:
            break
        hechas += 1 if resultado else 0
    return hechas


def escribir_pendientes(ahora: datetime | None = None) -> int:
    """Una pasada: devuelve cuántos resultados quedaron escritos en HubSpot. Nunca lanza."""
    try:
        return _escribir(ahora or datetime.now(UTC))
    except Exception:
        logger.exception("hubspot resultado: fallo inesperado; se reintenta en la siguiente")
        return 0
