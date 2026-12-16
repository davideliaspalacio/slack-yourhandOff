"""Del dossier guardado a la tarjeta en el Slack de Handoff.

Corre justo después del research, con el dossier fresco. Nunca tumba el
research: si Slack falla, la investigación ya está pagada y guardada, y la
entrega se anota como fallida para reintentarla a mano o desde el panel.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from .. import db, db_config, guards, ledger
from . import bands, card, linkedin, prioridad, rojos, slack_writer

logger = logging.getLogger(__name__)
# "descartado" es definitivo: nunca más avisa. "contactado" ya cumplió su
# propósito -- alguien de Handoff ya vio a esta persona -- así que una nueva
# tarjeta o un SMS sería ruido; el research sigue corriendo (research/worker.py
# solo salta "descartado"), pero deliver_for, sms.maybe_send y el digest
# comparten esta lista para no volver a interrumpir.
NO_ALERT_STATES = ("descartado", "contactado")
# Etiqueta en inglés del texto de notificación push (fallback de la tarjeta):
# la banda interna sigue siendo alta/media/baja en el resto del sistema.
BAND_NOTIFICATION_LABELS = {"alta": "High", "media": "Medium", "baja": "Low"}

# Una tarjeta por persona y plazo (0040). El índice `deliveries_one_card` solo impide
# repetir la misma VERSIÓN del dossier, y un dossier rehecho es una versión nueva: una
# persona investigada doce veces recibió doce tarjetas. Dentro de este plazo (los
# mismos 7 días que `alertas_dias_misma_persona` da a las alertas de señal) solo sale
# otra con un motivo real: la banda subió, o alguien pidió el research a mano.
DIAS_MISMA_PERSONA = 7
CLAVE_DIAS_MISMA_PERSONA = "tarjeta_dias_misma_persona"
MOTIVO_MANUAL = "manual"
MOTIVO_EVENTO = "evento"
ORDEN_BANDAS = {"media": 1, "alta": 2}
ACCION_REPETIDA = "tarjeta_repetida_omitida"
ACCION_AL_REPORTE = "tarjeta_al_reporte_semanal"


def _last_message(slack_user_id: str) -> dict | None:
    """El mensaje más reciente de la persona que aún sirve de cita.

    Para cuando esto corre, ingest/resolver.py ya movió el mensaje de
    'nuevo' a 'pendiente_scoring' (o 'archivado'): filtrar por 'nuevo', como
    hacía una versión anterior de este módulo, nunca encontraría nada que
    citar. Solo se descarta 'ignorado' (mensajes sin user_id válido, que
    nunca representaron a esta persona).
    """
    return db.fetch_one(
        "select channel_id, ts, text from slack_messages "
        "where user_id = %s and status <> 'ignorado' order by ts::numeric desc limit 1",
        (slack_user_id,),
    )


def _perfil_linkedin(person: dict, dossier: dict) -> str | None:
    """El perfil de LinkedIn de la persona, para enlazarlo en la tarjeta, o None.

    Tres sitios donde puede estar, del más fiable al menos: los enlaces que el equipo
    puso a mano en el panel, el perfil con el que el radar encontró a un decisor
    (`decision_candidates.profile_url`, que viene de LinkedIn vía Unipile) y la fuente
    que el modelo citó para el cargo. `linkedin.perfil` valida cada uno: solo sale un
    `https://…linkedin.com/in/…`."""
    enlaces = list(person.get("research_links") or [])
    if str(person.get("slack_user_id") or "").startswith("li:"):
        candidato = db.fetch_one(
            "select profile_url from decision_candidates "
            "where prospect_id = %s and profile_url is not null "
            "order by chosen desc, updated_at desc limit 1",
            (person["id"],),
        )
        if candidato:
            enlaces.append(candidato["profile_url"])
    return linkedin.perfil(dossier, enlaces)


def dias_misma_persona() -> int:
    """El plazo, de Settings. Cero lo apaga: cada versión vuelve a ser una tarjeta."""
    return max(0, db_config.value(CLAVE_DIAS_MISMA_PERSONA, DIAS_MISMA_PERSONA))


def _tarjeta_reciente(prospect_id: str) -> dict | None:
    """La tarjeta de más banda que esta persona recibió dentro del plazo, o None.

    Solo cuentan las que de verdad salieron: con `message_ts` (una reserva sin él es
    una tarjeta que se está publicando o que no llegó a salir) y que no sean el apunte
    de una versión ya cubierta por otra tarjeta (`detail.repite_de`)."""
    dias = dias_misma_persona()
    if dias <= 0:
        return None
    return db.fetch_one(
        """
        select id, band, channel_id, message_ts, created_at
          from deliveries
         where prospect_id = %s and kind = 'slack'
           and message_ts is not null
           and not (detail ? 'repite_de')
           and created_at >= %s
         order by case band when 'alta' then 2 when 'media' then 1 else 0 end desc,
                  created_at desc
         limit 1
        """,
        (prospect_id, datetime.now(UTC) - timedelta(days=dias)),
    )


def _cubrir_con(previa: dict, prospect_id: str, band: str, version: int, reason: str | None):
    """Esta versión del dossier no publica: la persona ya tiene una tarjeta reciente.

    Se deja en `deliveries` una fila para la versión nueva que apunta a la tarjeta que
    ya salió (mismo canal, mismo `ts`, misma fecha) y lo dice en `detail.repite_de`. No
    es una tarjeta nueva, es la respuesta a "¿qué tarjeta tiene el último dossier de
    esta persona?", que es lo que preguntan el resumen del día y la pantalla Today: sin
    ella, reinvestigar a alguien lo borraría de lo pendiente. Ocupa además el hueco del
    índice único, así que un reintento con esta misma versión tampoco publica."""
    db.execute(
        "insert into deliveries (prospect_id, kind, band, dossier_version, channel_id, "
        "message_ts, detail, created_at) values (%s, 'slack', %s, %s, %s, %s, %s, %s) "
        "on conflict (prospect_id, dossier_version) where kind = 'slack' do nothing",
        (
            prospect_id,
            band,
            version,
            previa["channel_id"],
            previa["message_ts"],
            json.dumps({"repite_de": str(previa["id"])}),
            previa["created_at"],
        ),
    )
    ledger.record_action(
        ACCION_REPETIDA,
        {
            "dossier_version": version,
            "banda": band,
            "banda_anterior": previa["band"],
            "motivo_research": reason,
            "tarjeta": str(previa["id"]),
        },
        prospect_id=prospect_id,
    )


def deliver_for(prospect_id: str, reader, reason: str | None = None) -> str | None:
    """Publica la tarjeta del último dossier de la persona, si su banda lo merece.

    `reason` es el motivo de la tarea de research que acaba de terminar (`mensaje`,
    `miembro_nuevo`, `manual`, `radar`): la tarjeta lo dice para que se distinga a quien
    acaba de entrar de quien pidió algo. Sin él, la tarjeta sale sin esa línea."""
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        # Las paradas del sistema cortan la entrega igual que el research,
        # pero el research ya corrió, está pagado y guardado: la parada no
        # puede propagarse desde aquí, solo impedir que salga la tarjeta.
        logger.warning("entrega detenida: %s", exc)
        ledger.record_action(
            "entrega_detenida",
            {"motivo": f"{type(exc).__name__}: {exc}"},
            prospect_id=prospect_id,
        )
        return None

    if reason == MOTIVO_EVENTO:
        # A esta persona se la investigó por estar en una lista de evento (0042), no
        # por algo que hiciera hoy: su dossier se lee en la lista del panel. Publicar
        # aquí serían cientos de tarjetas de golpe. Tampoco hay SMS: el runner solo lo
        # manda cuando esto devuelve "alta".
        return None

    person = db.fetch_one("select * from prospects where id = %s", (prospect_id,))
    if person is None or person["state"] in NO_ALERT_STATES:
        return None

    if person["sin_tarjeta"]:
        # Modo de pruebas (0011): investigar sin publicar. El research y el
        # dossier ya se guardaron (esto corre después); solo la tarjeta -- y,
        # por tanto, el SMS que ingest/research_runner.py solo manda cuando
        # esta función devuelve "alta" -- se queda sin salir. Se corta antes
        # de la reserva en `deliveries`: no hay tarjeta que reservar.
        logger.info("entrega omitida (modo de pruebas sin tarjeta): %s", prospect_id)
        ledger.record_action(
            "entrega_omitida_prueba",
            {"motivo": "prospects.sin_tarjeta"},
            prospect_id=prospect_id,
        )
        return None

    dossier = db.fetch_one(
        "select version, content from dossiers where prospect_id = %s "
        "order by version desc limit 1",
        (prospect_id,),
    )
    if dossier is None:
        return None

    band = bands.band_for(dossier["content"], person["slack_user_id"])
    if band is None:
        return None
    if band == "baja":
        # Banda baja no interrumpe: la recoge el email diario leyendo dossiers.
        if bands.banda_por_nota(dossier["content"]) in ORDEN_BANDAS:
            # La nota daba para tarjeta y lo que la frena es que su única prueba son
            # vacantes publicadas (`bands.va_al_reporte`). Se apunta, para que quede
            # dicho por qué alguien con un 3/3 no tuvo tarjeta: va al reporte semanal.
            ledger.record_action(
                ACCION_AL_REPORTE,
                {"dossier_version": dossier["version"]},
                prospect_id=prospect_id,
            )
        return band

    # Una tarjeta por persona y plazo. Va antes de la reserva y devuelve None, no la
    # banda: el runner solo manda el SMS cuando aquí sale "alta", y un dossier rehecho
    # tampoco es motivo para otro SMS.
    if reason != MOTIVO_MANUAL:
        previa = _tarjeta_reciente(prospect_id)
        if previa is not None and ORDEN_BANDAS[band] <= ORDEN_BANDAS.get(previa["band"], 0):
            logger.info(
                "tarjeta omitida: %s ya tuvo una (%s) hace menos de %d días",
                prospect_id,
                previa["band"],
                dias_misma_persona(),
            )
            _cubrir_con(previa, prospect_id, band, dossier["version"], reason)
            return None

    # Reserva atómica antes de publicar: el índice único deliveries_one_card
    # (prospect_id, dossier_version where kind = 'slack') decide quién entrega.
    # El conflict target repite el predicado del índice parcial para que
    # Postgres pueda inferirlo. Si no se insertó nada, alguien ya entregó esta
    # versión o está entregándola ahora mismo: no hay nada que hacer aquí.
    reservation = db.fetch_one(
        "insert into deliveries (prospect_id, kind, band, dossier_version, channel_id, "
        "message_ts) values (%s, 'slack', %s, %s, null, null) "
        "on conflict (prospect_id, dossier_version) where kind = 'slack' do nothing "
        "returning id",
        (prospect_id, band, dossier["version"]),
    )
    if reservation is None:
        return None

    message = _last_message(person["slack_user_id"])
    permalink = reader.permalink(message["channel_id"], message["ts"]) if message else None
    # Cuánto corre (0039): la banda alta es "act now", la media "today". Lo decide
    # `prioridad.py`; aquí solo se pinta, en la cabecera y en la notificación.
    nivel = prioridad.visible(prioridad.nivel(prioridad.RESEARCH, banda=band))
    blocks = card.build(
        person,
        dossier["content"],
        band,
        message,
        permalink,
        reason=reason,
        linkedin_url=_perfil_linkedin(person, dossier["content"]),
        prioridad=nivel,
    )
    band_label = BAND_NOTIFICATION_LABELS.get(band, band.capitalize())
    summary = prioridad.resumen(
        f"{band_label} signal: {card.nombre_visible(person['full_name'])}", nivel
    )

    try:
        channel, ts = slack_writer.post_card(blocks, summary)
    except Exception as exc:
        # logger.exception ya evita que ruff lo marque como "except" ciego, y
        # el research ya está pagado y guardado: un fallo de Slack no puede
        # tumbarlo. Se libera la reserva para que un intento posterior sí
        # pueda entregar esta versión.
        logger.exception("no se pudo publicar la tarjeta")

        # Intenta liberar la reserva. Si el delete también falla (blip de
        # base de datos), eso nunca puede propagarse: la entrega ya falló,
        # y la reserva se queda atascada. Se registra para limpiar a mano.
        try:
            db.execute("delete from deliveries where id = %s", (reservation["id"],))
        except Exception as delete_exc:
            logger.exception("no se pudo liberar la reserva de entrega %s", reservation["id"])
            ledger.record_action(
                "entrega_reserva_atascada",
                {
                    "motivo": f"{type(delete_exc).__name__}: {delete_exc}",
                    "delivery_id": str(reservation["id"]),
                    "dossier_version": dossier["version"],
                },
                prospect_id=prospect_id,
            )

        # Siempre registra el fallo de publicación, haya o no fallado el delete.
        ledger.record_action(
            "entrega_fallida",
            {"motivo": f"{type(exc).__name__}: {exc}"},
            prospect_id=prospect_id,
        )
        return None

    try:
        db.execute(
            "update deliveries set channel_id = %s, message_ts = %s where id = %s",
            (channel, ts, reservation["id"]),
        )
    except Exception:
        # La tarjeta ya salió a Slack: no hay forma de deshacerla ni de
        # reintentar sin arriesgar un duplicado. La reserva se queda sin
        # channel_id/message_ts, pero sigue viva y sigue bloqueando una
        # segunda tarjeta para esta misma versión -- por eso esto se registra
        # y no se traga en silencio.
        logger.exception(
            "la tarjeta se publicó (canal=%s, ts=%s) pero no se pudo anotar la entrega %s",
            channel,
            ts,
            reservation["id"],
        )

    # Lo rojo queda apuntado para su seguimiento (0055). No lanza y no decide nada: solo
    # apunta si `nivel` es ACT NOW.
    rojos.registrar(channel, ts, prioridad.RESEARCH, prospect_id, nivel=nivel)
    return band
