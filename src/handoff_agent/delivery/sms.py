"""SMS solo para lo más caliente, con tope duro y horario.

Tres alertas malas seguidas y Anthony deja de abrirlas. El SMS lleva una línea
y el permalink real de la tarjeta de Slack (nunca el dossier): el contexto ya
está ahí. Las paradas del sistema (kill switch, tope mensual) cortan el envío
igual que cortan el research y la publicación de la tarjeta -- ver
delivery/deliver.py, que sigue el mismo patrón.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db, db_config, guards, ledger
from ..config import load_settings
from . import slack_writer
from .deliver import NO_ALERT_STATES, dias_misma_persona

logger = logging.getLogger(__name__)

# Un SMS de 160 caracteres GSM es un segmento; con tildes (UCS-2) son 70. El
# precio del ledger es por segmento, así que nombre y empresa -- texto de un
# perfil ajeno -- se recortan para no partir el mensaje ni el coste.
NAME_CHARS = 40
COMPANY_CHARS = 30


def _configured(settings) -> bool:
    return all(
        (
            settings.twilio_account_sid,
            settings.twilio_auth_token,
            settings.twilio_from,
            settings.twilio_to,
        )
    )


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _send(to: str, body: str) -> str:
    # Import perezoso: nada carga el paquete de Twilio solo por importar este
    # módulo, igual que openai/slack_sdk se cargan en sus propios puntos de uso.
    from twilio.rest import Client

    settings = load_settings()
    client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
    return client.messages.create(to=to, from_=settings.twilio_from, body=body).sid


def _within_hours(now: datetime) -> bool:
    zone = ZoneInfo(db_config.value("zona_horaria", "America/New_York"))
    hour = now.astimezone(zone).hour
    return db_config.value("sms_hora_inicio", 7) <= hour < db_config.value("sms_hora_fin", 21)


def _sent_today(now: datetime) -> int:
    zone = ZoneInfo(db_config.value("zona_horaria", "America/New_York"))
    start_of_day = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return db.fetch_one(
        "select count(*) as n from deliveries where kind = 'sms' and created_at >= %s",
        (start_of_day,),
    )["n"]


def _card_link(prospect_id: str) -> str | None:
    """El permalink de la última tarjeta de Slack de esta persona, si hay una."""
    card = db.fetch_one(
        "select channel_id, message_ts from deliveries "
        "where prospect_id = %s and kind = 'slack' order by created_at desc limit 1",
        (prospect_id,),
    )
    if card is None or not card["channel_id"] or not card["message_ts"]:
        return None
    try:
        return slack_writer.card_permalink(card["channel_id"], card["message_ts"])
    except slack_writer.SlackWriteRefused:
        # Sin token de bot no hay permalink que pedir, pero eso no puede
        # impedir que salga el SMS: sale sin enlace.
        logger.warning("no se pudo pedir el permalink: falta el token del bot de Handoff")
        return None


def _reciente(prospect_id: str, now: datetime) -> bool:
    """Si a esta persona ya se le mandó un SMS dentro del plazo de una tarjeta por
    persona (`tarjeta_dias_misma_persona`, el mismo que usa `deliver_for`)."""
    dias = dias_misma_persona()
    if dias <= 0:
        return False
    return (
        db.fetch_one(
            "select 1 as hay from deliveries where prospect_id = %s and kind = 'sms' "
            "and created_at >= %s limit 1",
            (prospect_id, now - timedelta(days=dias)),
        )
        is not None
    )


def maybe_send(
    prospect_id: str, band: str, now: datetime | None = None, forzar: bool = False
) -> bool:
    """Manda el SMS de una señal alta, si procede. `forzar` es el research pedido a
    mano: lo único que se salta es el plazo de un SMS por persona; el horario, el tope
    diario y los estados que no reciben avisos siguen valiendo."""
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        # Igual que deliver_for: las paradas del sistema cortan el envío sin
        # perder nada que ya se pagó, y sin propagarse hacia el runner.
        logger.warning("sms detenido: %s", exc)
        ledger.record_action(
            "sms_detenido",
            {"motivo": f"{type(exc).__name__}: {exc}"},
            prospect_id=prospect_id,
        )
        return False

    if band != "alta":
        return False

    settings = load_settings()
    if not _configured(settings):
        # Mientras no haya número de Twilio, el SMS simplemente no existe: ni
        # intento, ni fallo registrado por cada señal alta.
        logger.info("sms sin configurar (faltan variables TWILIO_*), se omite")
        return False

    person = db.fetch_one("select * from prospects where id = %s", (prospect_id,))
    if person is None or person["state"] in NO_ALERT_STATES:
        # deliver_for ya filtra, pero la regla vive también aquí: una persona
        # descartada o ya contactada no recibe SMS venga de donde venga la
        # llamada.
        return False

    now = now or datetime.now(tz=ZoneInfo("UTC"))
    if not _within_hours(now):
        logger.info("sms fuera de horario, se omite")
        return False
    if not forzar and _reciente(prospect_id, now):
        # `deliver_for` ya no publica otra tarjeta de la misma persona dentro del
        # plazo, y sin tarjeta alta no se llega aquí. La regla vive también aquí por
        # lo mismo que la de los estados: no depender de quién llame.
        logger.info("sms: esta persona ya tuvo uno hace poco, se omite")
        return False
    if _sent_today(now) >= db_config.value("sms_por_dia", 3):
        logger.info("sms: tope diario alcanzado")
        return False

    link = _card_link(prospect_id)

    # En inglés, como todo lo que lee el equipo, y diciendo qué tipo de aviso es: el SMS
    # solo existe para la señal alta, y así se reconoce sin abrirlo.
    body = f"High signal: {_short(person['full_name'] or person['slack_user_id'], NAME_CHARS)}"
    if person["company_name"]:
        body += f" ({_short(person['company_name'], COMPANY_CHARS)})"
    if link:
        body += f" {link}"

    try:
        sid = _send(settings.twilio_to, body)
    except Exception as exc:  # noqa: BLE001 - un SMS caído no tumba el pipeline
        # Nunca se registra str(exc) ni la petición: un error de Twilio puede
        # traer de vuelta el número de destino o el cuerpo enviado, y no hay
        # forma de garantizar que nunca lleve el token de autenticación. Solo
        # se guarda el tipo de excepción, tanto en el log como en el ledger.
        logger.error("no se pudo enviar el SMS (%s)", type(exc).__name__)
        ledger.record_action(
            "sms_fallido",
            {"motivo": type(exc).__name__},
            prospect_id=prospect_id,
        )
        return False

    db.execute(
        "insert into deliveries (prospect_id, kind, band, external_id) values (%s, 'sms', %s, %s)",
        (prospect_id, band, sid),
    )
    ledger.record_cost_event(
        "twilio_sms", settings.price_twilio_per_sms, "SMS de señal alta", prospect_id
    )
    return True


# ---------------------------------------------------------------------------------
# El SMS de un aviso rojo que nadie ha tocado (0055, `recordatorios_rojos.py`)
# ---------------------------------------------------------------------------------


def escalado_disponible(now: datetime | None = None) -> bool:
    """Si ahora mismo podría salir un SMS de escalado: Twilio configurado, dentro del
    horario del SMS y con sitio en el tope diario. Quien escala lo pregunta ANTES de
    gastar el escalado de un aviso, para no gastarlo en un SMS que no iba a salir.
    Nunca lanza: ante la duda, no."""
    try:
        now = now or datetime.now(tz=ZoneInfo("UTC"))
        return (
            _configured(load_settings())
            and _within_hours(now)
            and _sent_today(now) < db_config.value("sms_por_dia", 3)
        )
    except Exception:
        logger.exception("sms: no se pudo saber si cabe un SMS de escalado; no se manda")
        return False


def enviar_escalado(aviso: dict, lleva: str, now: datetime | None = None) -> bool:
    """El SMS a AG de un aviso rojo que sigue abierto pasado el plazo de escalado.

    `aviso` es una fila de `rojos.abiertos` con ficha; `lleva`, cuánto lleva abierto
    ("4 hours"). Los mismos frenos que `maybe_send`: kill switch, tope mensual, horario
    del SMS y tope diario (cuenta en el mismo `sms_por_dia`: queda apuntado en
    `deliveries`). Lo que NO aplica es el plazo de un SMS por persona: este SMS existe
    precisamente para insistir sobre alguien de quien ya se avisó, y quien llama ya
    garantiza uno solo por aviso (`rojos.reservar_escalado`).

    Un aviso que sale de los mensajes directos de AG NO tiene SMS: lo suyo solo puede
    verse en su canal privado, y un SMS no lo es. Devuelve si salió."""
    if aviso.get("de_dms") or not aviso.get("prospect_id"):
        return False
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        logger.warning("sms de escalado detenido: %s", exc)
        return False

    prospect_id = aviso["prospect_id"]
    settings = load_settings()
    if not _configured(settings):
        return False
    person = db.fetch_one("select * from prospects where id = %s", (prospect_id,))
    if person is None or person["state"] == "descartado":
        # Contactado sí: un lead caliente ya lo está cuando su aviso sale rojo.
        return False
    now = now or datetime.now(tz=ZoneInfo("UTC"))
    if not _within_hours(now):
        logger.info("sms de escalado fuera de horario, se omite")
        return False
    if _sent_today(now) >= db_config.value("sms_por_dia", 3):
        logger.info("sms de escalado: tope diario alcanzado")
        return False

    body = (
        f"Still open after {_short(str(lleva), 20)}: "
        f"{_short(person['full_name'] or person['slack_user_id'], NAME_CHARS)}"
    )
    if person["company_name"]:
        body += f" ({_short(person['company_name'], COMPANY_CHARS)})"
    link = None
    if aviso.get("channel_id") and aviso.get("message_ts"):
        try:
            link = slack_writer.card_permalink(aviso["channel_id"], aviso["message_ts"])
        except slack_writer.SlackWriteRefused:
            logger.warning("no se pudo pedir el permalink: falta el token del bot de Handoff")
    if link:
        body += f" {link}"

    try:
        sid = _send(settings.twilio_to, body)
    except Exception as exc:  # noqa: BLE001 - un SMS caído no tumba el pipeline
        # Solo el tipo de excepción, como en `maybe_send`: el error de Twilio puede
        # traer el número de destino o el cuerpo.
        logger.error("no se pudo enviar el SMS de escalado (%s)", type(exc).__name__)
        ledger.record_action(
            "sms_fallido",
            {"motivo": type(exc).__name__, "origen": "rojo_escalado"},
            prospect_id=prospect_id,
        )
        return False

    db.execute(
        "insert into deliveries (prospect_id, kind, band, external_id, detail) "
        "values (%s, 'sms', 'alta', %s, %s::jsonb)",
        (prospect_id, sid, '{"origen": "rojo_escalado"}'),
    )
    ledger.record_cost_event(
        "twilio_sms", settings.price_twilio_per_sms, "SMS de aviso rojo sin atender", prospect_id
    )
    return True
