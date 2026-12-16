"""The long-running worker: read Slack once per poll interval, drain the
research queue in between. Once per cycle it also runs the target-account
radar (accounts/radar.py), which only does work when an account is due, and
the decisor (accounts/decisor.py), which finds who decides each pursued
opening and queues their research, and the message signals (signals/alertas.py),
which detect what people ask for in Slack and post a light alert. On a slower
cadence of its own it takes the people already contacted to Handoff's own
HubSpot (crm/hubspot_sync.py), which does nothing until someone turns that
switch on. Every few minutes it also goes over the owner's one-to-one DMs
(ingest/dms.py) to know which conversations are waiting -- the timing only --
and posts one summary a day: the prioritised daily brief
(delivery/resumen_prioridad.py), or the follow-up summary it absorbs
(delivery/seguimiento.py) when the brief is switched off; and, once a week, the
report of companies that are only hiring (delivery/reporte_contratando.py). Right after,
and only if Anthony's switch is on, it reads the text of his DMs with leads
(ingest/dm_texto.py) so replies can be suggested; with the switch off that same
step wipes the text.

A dead token or a system stop raises an operational alert and the loop keeps
running: the token may be renewed and the cap may be raised without anyone
restarting the process.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence

from .. import canales, estado_lector, guards, ops_alerts
from ..accounts import decisor, radar
from ..crm import hubspot_evento, hubspot_resultado, hubspot_sync
from ..delivery import (
    aviso_lector,
    cierre_dia_rojos,
    enlace_app,
    novedades,
    recordatorios_rojos,
    reporte_contratando,
    resultado_contacto,
    resumen_evento,
    resumen_prioridad,
    resumen_saludos,
    rojos,
    seguimiento,
)
from ..research.worker import SYSTEM_STOPS
from ..signals import alertas, eventos, miembros
from ..slack_client import SlackAuthFailed
from . import descubrimiento, dm_texto, dms, lista_evento, queue
from .research_runner import run_next_job
from .resolver import resolve_pending
from .watcher import watch_tick

logger = logging.getLogger(__name__)
IDLE_SECONDS = 30
SYSTEM_STOP_PAUSE_SECONDS = 600
# Cada cuánto le toca una pasada al CRM. No va en cada vuelta: un lead ya
# contactado no tiene prisa por estar en HubSpot, y cada persona cuesta varias
# llamadas a su API.
MINUTOS_ENTRE_PASADAS_HUBSPOT = 10


def _reclaim_stale() -> None:
    """Recover jobs abandoned by a worker killed mid-research (every Railway
    redeploy). Left en_curso, the one-open-job-per-person index would block
    that person forever."""
    reclaimed = queue.reclaim_stale()
    if reclaimed:
        # Aviso, no log: recuperar una tarea significa que alguien murió a
        # media investigación y, si en realidad seguía vivo, que puede haberse
        # pagado el research dos veces. Tiene que poder verse después.
        ops_alerts.alert(
            "tareas_recuperadas",
            f"{reclaimed} research job(s) put back in the queue",
        )


def _radar() -> None:
    """Una pasada del radar de cuentas objetivo, si a alguna cuenta le toca.

    Nunca tumba el ciclo: un fallo de JobSpy o de una cuenta ya queda en su
    last_scan_error (ver accounts/radar.py), y cualquier otra cosa se registra
    y se reintenta en la vuelta siguiente sin parar la cola de research. El
    kill switch no es un fallo: la cola ya avisa de la parada del sistema.
    """
    try:
        resultados = radar.escanear_pendientes()
    except guards.KillSwitchActive:
        logger.info("radar: kill switch activo, no se escanea")
        return
    except Exception:
        logger.exception("radar fallido; se reintenta en el siguiente ciclo")
        return
    for resultado in resultados:
        logger.info(
            "radar %s: %d vistas, %d nuevas, %d cerradas, %d auto-pursued%s",
            resultado.nombre,
            resultado.vistas,
            resultado.nuevas,
            resultado.cerradas,
            resultado.auto_pursued,
            f" (error: {resultado.error})" if resultado.error else "",
        )


def _decisor() -> None:
    """Una pasada del decisor sobre las vacantes pursued, protegida igual que
    el radar: un fallo se registra y el ciclo sigue con la cola de research.
    Las paradas del sistema no son un fallo; la cola ya avisa de ellas."""
    try:
        resultados = decisor.procesar_pendientes()
    except SYSTEM_STOPS as exc:
        logger.info("decisor: parada del sistema, no se busca: %s", exc)
        return
    except Exception:
        logger.exception("decisor fallido; se reintenta en el siguiente ciclo")
        return
    for resultado in resultados:
        logger.info(
            "decisor %s: %s%s",
            resultado.signal_id,
            resultado.estado,
            f" ({resultado.detalle})" if resultado.detalle else "",
        )


def _senales(reader) -> None:
    """Una pasada de las señales en mensajes: detecta y publica las alertas.

    Protegida igual que el radar y el decisor: es un extra, y un fallo aquí se
    registra y se reintenta en la vuelta siguiente sin tocar el research.
    `publicar_pendientes` ya gestiona por dentro las paradas del sistema y no
    lanza; esta guarda es la segunda línea por si algo se le escapa."""
    try:
        publicadas = alertas.publicar_pendientes(reader)
    except Exception:
        logger.exception("señales fallidas; se reintenta en el siguiente ciclo")
        return
    if publicadas:
        logger.info("señales: %d alerta(s) publicada(s)", publicadas)


def _eventos_canal(reader) -> None:
    """Menciones a AG y presentaciones en el canal de presentaciones (0030).

    No cuestan una llamada al modelo, así que van en cada vuelta junto a las señales.
    `publicar_pendientes` ya gestiona por dentro los topes y no lanza; esta guarda es la
    segunda línea."""
    try:
        avisos = eventos.publicar_pendientes(reader)
    except Exception:
        logger.exception("eventos de canal fallidos; se reintenta en la vuelta siguiente")
        return
    if avisos:
        logger.info("eventos: %d aviso(s) publicado(s)", avisos)


def _rojos_sugerencias() -> None:
    """La respuesta sugerida de cada aviso rojo (punto 7, 0058): en el hilo del aviso,
    después de publicarlo, para que el aviso nunca espere al modelo. Va detrás de las
    alertas y los eventos de esta misma vuelta, que son quienes publican lo rojo, y
    detrás del resto de pasadas de siempre: llama al modelo y no puede hacerlas esperar.
    Apagada (`rojos_sugerencia_activa`) no hace nada, y `publicar` no lanza; esta guarda
    es la segunda línea."""
    try:
        from ..delivery import sugerencia_rojo

        publicadas = sugerencia_rojo.publicar()
    except Exception:
        logger.exception("sugerencias de avisos rojos fallidas; los avisos siguen igual")
        return
    if publicadas:
        logger.info("avisos rojos: %d respuesta(s) sugerida(s) en su hilo", publicadas)


def _miembros_nuevos(reader) -> None:
    """Los avisos de bienvenida a quien acaba de entrar al club (0037).

    El watcher apunta a cada miembro nuevo al verlo en el padrón; aquí sale su aviso
    cuando su research terminó o cuando ya se esperó bastante (signals/miembros.py).
    `publicar_pendientes` gestiona por dentro los topes y no lanza; esta guarda es la
    segunda línea, igual que en los eventos de canal."""
    try:
        avisos = miembros.publicar_pendientes(reader)
    except Exception:
        logger.exception("miembros nuevos fallidos; se reintenta en la vuelta siguiente")
        return
    if avisos:
        logger.info("miembros nuevos: %d aviso(s) publicado(s)", avisos)


def _hubspot() -> None:
    """Una pasada del CRM: las personas contactadas que aún no están en HubSpot
    (crm/hubspot_sync.py).

    A su propio ritmo (`MINUTOS_ENTRE_PASADAS_HUBSPOT`) y no en cada vuelta: un
    lead ya contactado no tiene prisa por aparecer en el CRM, cada persona son
    varias llamadas a la API de HubSpot, y el tope diario ya lo frena de todas
    formas. Protegida igual que el radar y las señales: es un extra, y un fallo
    aquí se registra y se reintenta sin tocar el research ni la entrega.
    `sincronizar_pendientes` ya gestiona por dentro el interruptor, las paradas
    del sistema y los topes, y no lanza; esta guarda es la segunda línea."""
    try:
        sincronizadas = hubspot_sync.sincronizar_pendientes()
    except Exception:
        logger.exception("hubspot fallido; se reintenta en la pasada siguiente")
        return
    if sincronizadas:
        logger.info("hubspot: %d persona(s) sincronizada(s) con el CRM", sincronizadas)


def _hubspot_evento() -> None:
    """Las notas de los eventos, al HubSpot de Handoff (crm/hubspot_evento.py, 0050).

    En cada vuelta y no al ritmo de `_hubspot`: durante un evento, quien hace el
    seguimiento tiene que ver la nota a los pocos minutos de apuntarla. Se puede
    porque sin nada pendiente la pasada son unas consultas a la base y ninguna
    llamada a HubSpot, y con trabajo toca a tres personas como mucho. Los
    interruptores y el tope diario los gestiona por dentro, y no lanza; esta guarda
    es la segunda línea."""
    try:
        sincronizadas = hubspot_evento.sincronizar_pendientes()
    except Exception:
        logger.exception("hubspot de eventos fallido; se reintenta en la vuelta siguiente")
        return
    if sincronizadas:
        logger.info("hubspot de eventos: %d persona(s) al día en el CRM", sincronizadas)


def _resultados_contacto() -> None:
    """Cómo acabó cada contacto (0055): recuerda los "Waiting on their reply" que no se
    mueven (delivery/resultado_contacto.py) y lleva a HubSpot los resultados que ya se
    dijeron (crm/hubspot_resultado.py). En cada vuelta: sin nada pendiente son dos
    consultas a la base. Las dos gestionan por dentro sus interruptores y frenos y no
    lanzan; esta guarda es la segunda línea, y el fallo de una no se lleva a la otra."""
    try:
        recordados = resultado_contacto.seguir_esperas()
        if recordados:
            logger.info("resultados: %d recordatorio(s) de espera publicado(s)", recordados)
    except Exception:
        logger.exception("resultados: la pasada de esperas falló; se reintenta")
    try:
        escritos = hubspot_resultado.escribir_pendientes()
        if escritos:
            logger.info("resultados: %d resultado(s) escrito(s) en HubSpot", escritos)
    except Exception:
        logger.exception("resultados: la escritura en HubSpot falló; se reintenta")


def _rastro_dms(reader) -> None:
    """Una pasada por los mensajes directos del dueño de la credencial, para
    saber qué conversaciones esperan respuesta (ingest/dms.py).

    Protegida igual que el radar y las señales: es un extra y un fallo aquí se
    registra y se reintenta en la pasada siguiente, sin tocar el research ni la
    entrega. La credencial caducada sí se trata, porque es lo que hay que
    avisar a quien pega el token."""
    try:
        resultado = dms.rastro_tick(reader)
    except SlackAuthFailed as exc:
        _credencial_caducada(exc)
        return
    except Exception:
        logger.exception("rastro de DMs fallido; se reintenta en la pasada siguiente")
        return
    logger.info(
        "DMs: %d vistos, %d en el rastro, %d omitidos, %d caducados",
        resultado.vistos,
        resultado.guardados,
        resultado.omitidos,
        resultado.borrados,
    )
    for error in resultado.errores:
        logger.warning("DMs: %s", error)


def _texto_dms(reader) -> None:
    """El texto de los DMs con leads (ingest/dm_texto.py, 0031), justo después del
    rastro: el rastro acaba de decir qué conversaciones se movieron.

    Corre siempre, también con el interruptor apagado, porque es esa pasada la que
    borra lo guardado al apagarlo. Protegida igual que el rastro: un fallo se
    registra y se reintenta en la pasada siguiente, y la credencial caducada se
    avisa a quien pega el token."""
    try:
        resultado = dm_texto.pasada(reader)
    except SlackAuthFailed as exc:
        _credencial_caducada(exc)
        return
    except Exception:
        logger.exception("texto de DMs fallido; se reintenta en la pasada siguiente")
        return
    logger.info(
        "texto de DMs: %d conversaciones, %d mensajes nuevos, %d omitidos, "
        "%d caducados, %d borrados por el interruptor",
        resultado.conversaciones,
        resultado.guardados,
        resultado.omitidos,
        resultado.purgados,
        resultado.borrados,
    )
    for error in resultado.errores:
        logger.warning("texto de DMs: %s", error)


def _descubrir_canales(reader) -> None:
    """Le pregunta a Slack qué canales hay y en cuáles está la cuenta lectora.

    Solo corre en el modo automático (0028). Es `conversations.list`, de solo lectura y
    ya en la lista blanca del lector. Protegido como el radar y las señales: si falla, se
    sigue con lo que la tabla ya sabe -- los canales descubiertos antes no se olvidan --
    y se reintenta en el próximo descubrimiento. La credencial caducada sí se trata,
    porque es lo que hay que avisarle a quien pega el token."""
    from ..config import load_settings

    try:
        vistos = reader.canales()
    except SlackAuthFailed as exc:
        _credencial_caducada(exc)
        return
    except Exception:
        logger.exception("no se pudieron descubrir los canales; se sigue con los conocidos")
        return
    try:
        conteo = descubrimiento.guardar_descubrimiento(vistos, load_settings().handoff_channel_id)
    except Exception:
        logger.exception("no se pudo guardar el descubrimiento de canales")
        return
    logger.info(
        "canales: %d vistos en el workspace, %d con la cuenta dentro",
        conteo["vistos"],
        conteo["dentro"],
    )


def _novedades() -> None:
    """El "What's new" de un despliegue (delivery/novedades.py). Va con cada sondeo de
    Slack: es una consulta pequeña, y así un anuncio que falló por Slack se reintenta en
    minutos y no en el próximo despliegue. `publicar_pendientes` no lanza; esta guarda es
    la segunda línea."""
    try:
        anunciadas = novedades.publicar_pendientes()
    except Exception:
        logger.exception("novedades fallidas; se reintenta en el siguiente sondeo")
        return
    if anunciadas:
        logger.info("novedades: %d anunciada(s) en el canal", anunciadas)


def _listas_evento(reader) -> None:
    """Las listas de evento (0042): el padrón de su canal, los perfiles y la cola de
    research de quien falta. Solo lee de Slack y no publica nada. Protegido como el
    resto: si falla, se reintenta en la vuelta siguiente."""
    try:
        resultado = lista_evento.sincronizar(reader)
    except SlackAuthFailed as exc:
        _credencial_caducada(exc)
        return
    except Exception:
        logger.exception("listas de evento fallidas; se reintenta en la vuelta siguiente")
        return
    if resultado.nuevos or resultado.perfiles or resultado.encolados:
        logger.info(
            "listas de evento: %d asistente(s) nuevo(s), %d perfil(es) leído(s), "
            "%d research encolado(s)",
            resultado.nuevos,
            resultado.perfiles,
            resultado.encolados,
        )
    for error in resultado.errores:
        logger.warning("listas de evento: %s", error)
    try:
        # Quién es cliente y con quién ya hubo un deal (0044). Solo lee de HubSpot, a
        # su propio ritmo, y con HubSpot apagado no hace nada.
        marcados = lista_evento.cruzar_crm()
    except Exception:
        logger.exception("listas de evento: el cruce con HubSpot falló; se reintenta")
        return
    if marcados:
        logger.info("listas de evento: %d asistente(s) cruzado(s) con HubSpot", marcados)
    try:
        # Que las vacantes que enseña la lista sigan abiertas (0046): una búsqueda nueva
        # en los boards, de a una empresa por vuelta. No usa el modelo.
        lista_evento.comprobar_vacantes()
    except Exception:
        logger.exception("listas de evento: la comprobación de vacantes falló; se reintenta")


def _resumen_evento() -> None:
    """El resumen de cada noche de las listas de evento (0049): con quién se habló hoy,
    qué se apuntó y quién queda del Top 20. `publicar` solo hace algo a partir de su
    hora, una vez por lista y día y solo si hubo movimiento, y no lanza. Esta guarda es
    la segunda línea."""
    try:
        mensajes = resumen_evento.publicar()
    except Exception:
        logger.exception("resumen de evento fallido; se reintenta en la pasada siguiente")
        return
    if mensajes:
        logger.info("resumen de evento: %d mensaje(s) publicado(s)", mensajes)


def _seguimiento(reader=None) -> None:
    """El resumen diario de las conversaciones que se enfrían. `publicar_resumen`
    ya gestiona por dentro los frenos y no lanza; esta guarda es la segunda
    línea, por si algo se le escapa."""
    try:
        lineas = seguimiento.publicar_resumen(reader=reader)
    except Exception:
        logger.exception("seguimiento fallido; se reintenta en la pasada siguiente")
        return
    if lineas:
        logger.info("seguimiento: resumen con %d línea(s)", lineas)


def _resumen_del_dia(reader=None) -> None:
    """El único resumen diario que recibe AG (0039). Con `resumen_prioridad_activo`
    encendido es el resumen por prioridad, que ya lleva dentro los casos del
    seguimiento; apagado, el "FOLLOW-UPS" de siempre. Nunca los dos: se pidió
    organizarse mejor, no un mensaje más al día.

    Se decide en cada pasada, así que el interruptor de Settings hace efecto sin
    redesplegar. Si ni siquiera se puede leer el interruptor, esta pasada no publica
    ninguno y se reintenta en la siguiente."""
    try:
        por_prioridad = resumen_prioridad.activo()
    except Exception:
        logger.exception("resumen del día: no se pudo leer el interruptor; se reintenta")
        return
    if not por_prioridad:
        _seguimiento(reader)
        return
    try:
        lineas = resumen_prioridad.publicar(reader=reader)
    except Exception:
        logger.exception("resumen del día fallido; se reintenta en la pasada siguiente")
        return
    if lineas:
        logger.info("resumen del día: %d línea(s) por prioridad", lineas)


def _resumen_saludos(reader=None) -> None:
    """El resumen diario de a quién falta saludar (0051), en el canal de las
    introducciones. `publicar` solo hace algo a partir de su hora y una vez al día, y no
    lanza; esta guarda es la segunda línea."""
    try:
        personas = resumen_saludos.publicar(reader=reader)
    except Exception:
        logger.exception("resumen de saludos fallido; se reintenta en la pasada siguiente")
        return
    if personas:
        logger.info("resumen de saludos: %d persona(s) sin saludar", personas)


def _reporte_contratando() -> None:
    """El reporte semanal de empresas contratando (0040): las fichas cuya única prueba
    son vacantes publicadas, que ya no salen como tarjeta. Se mira en la misma pasada
    que el resumen del día; `publicar` solo hace algo el día y a la hora configurados,
    una vez por semana, y no lanza. Esta guarda es la segunda línea."""
    try:
        lineas = reporte_contratando.publicar()
    except Exception:
        logger.exception("reporte semanal fallido; se reintenta en la pasada siguiente")
        return
    if lineas:
        logger.info("reporte semanal: %d empresa(s) contratando", lineas)


def _marcador_rojos() -> None:
    """El marcador semanal de lo rojo (0055, punto 9): cuántos avisos ACT NOW salieron la
    semana pasada y qué fue de ellos, solo números. Se mira en la misma pasada que el
    reporte semanal, detrás de todo lo que ya había en ella; `publicar` solo hace algo con su interruptor encendido, el día y a
    la hora configurados, una vez por semana, y no lanza. Esta guarda es la segunda
    línea."""
    try:
        # Importado aquí para que este bloque sea todo lo que el marcador toca del bucle.
        from ..delivery import marcador_rojos

        if marcador_rojos.publicar():
            logger.info("marcador semanal de avisos rojos publicado")
    except Exception:
        logger.exception("marcador semanal fallido; se reintenta en la pasada siguiente")


def _avisos_seguimiento(reader=None) -> None:
    """Los avisos inmediatos de las conversaciones que ya pasaron de su plazo (0029).

    Van en la misma pasada que el rastro de los DMs, justo después: el rastro acaba de
    actualizar quién habló último, así que esto decide sobre datos recién traídos.
    `publicar_avisos` ya gestiona por dentro el cupo diario y los frenos y no lanza;
    esta guarda es la segunda línea."""
    try:
        avisos = seguimiento.publicar_avisos(reader=reader)
    except Exception:
        logger.exception("avisos de seguimiento fallidos; se reintenta en la pasada siguiente")
        return
    if avisos:
        logger.info("seguimiento: %d aviso(s) publicado(s)", avisos)


def _rojos_cierre(reader=None) -> None:
    """El registro de avisos rojos (0055): cierra los que ya no esperan a nadie -- la
    persona fue descartada o contactada por otro camino, él ya le escribió o le contestó
    en el club, o llevan demasiados días. Va justo después del rastro de los DMs, que
    acaba de decir quién habló último. Del lector solo se usa quién es él (su id en el
    club), para reconocer sus respuestas ya guardadas; sin él, esa regla no corre. Solo
    toca la base y `barrer` no lanza; esta guarda es la segunda línea."""
    try:
        dueno = reader.owner_id() if reader is not None else None
    except Exception:
        logger.exception("avisos rojos: no se pudo saber quién es el dueño; se cierra sin eso")
        dueno = None
    try:
        cerrados = rojos.barrer(dueno=dueno)
    except Exception:
        logger.exception("avisos rojos: la pasada de cierre falló; se reintenta")
        return
    if cerrados:
        logger.info("avisos rojos: %d cerrado(s) sin botón", cerrados)


def _rojos_recordatorios(reader=None) -> None:
    """Lo que sale de un aviso rojo que nadie ha tocado (0055): los recordatorios en su
    hilo y el escalado (`recordatorios_rojos.py`), y el cierre del día
    (`cierre_dia_rojos.py`). Va al final de la pasada del rastro: detrás de
    `_rojos_cierre` y de `_avisos_seguimiento`, que acaban de cerrar lo que ya se
    atendió, y detrás de los resúmenes de siempre, para no retrasarlos si Slack falla.
    Cada uno detrás de su interruptor, apagados de fábrica, y ninguno lanza; estas
    guardas son la segunda línea, y una no se lleva a la otra. El lector es solo para
    LEER del club: antes de insistir se mira en vivo si él ya contestó."""
    try:
        mensajes = recordatorios_rojos.pasada(reader=reader)
    except Exception:
        logger.exception("avisos rojos: los recordatorios fallaron; se reintenta")
    else:
        if mensajes:
            logger.info("avisos rojos: %d recordatorio(s) o escalado(s)", mensajes)
    try:
        lineas = cierre_dia_rojos.publicar()
    except Exception:
        logger.exception("avisos rojos: el cierre del día falló; se reintenta")
        return
    if lineas:
        logger.info("avisos rojos: cierre del día con %d línea(s)", lineas)


def _credencial_caducada(exc: SlackAuthFailed) -> None:
    """La alerta operativa de siempre, más un aviso en el Slack de Handoff (con
    el bot, que tiene otro token) para que se entere quien no mira el panel. El
    aviso se frena solo (aviso_token_horas) y nunca lanza; la guarda es por si
    acaso: avisar no puede empeorar un fallo que ya hay."""
    ops_alerts.alert("slack_auth", str(exc))
    try:
        aviso_lector.avisar_credencial_caducada()
    except Exception:
        logger.exception("no se pudo avisar de la credencial caducada")


def run_loop(
    reader,
    *,
    channels: Sequence[str] | Callable[[], Sequence[str]],
    lookback_hours: float,
    poll_seconds: int,
    should_stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_cycles: int | None = None,
) -> int:
    next_watch = clock()
    # El rastro de los DMs va a su propio ritmo (ingest/dms.py): una
    # conversación que se enfría no tiene prisa, y cada pasada habla con Slack
    # una vez por conversación.
    next_rastro = clock()
    # El descubrimiento de canales va a su propio ritmo y solo en modo automático: la
    # lista de canales de un workspace no cambia cada dos minutos.
    next_descubrimiento = clock()
    # El CRM también lleva su propio ritmo (ver _hubspot).
    next_hubspot = clock()
    cycles = 0
    failing = False
    try:
        _reclaim_stale()
    except Exception:
        # Postgres puede no estar listo aún cuando arranca el worker; no
        # arrancar por eso sería peor. El primer ciclo lo reintenta y avisa.
        logger.exception("no se pudieron recuperar las tareas abandonadas al arrancar")
    while not should_stop():
        try:
            if clock() >= next_watch:
                next_watch = clock() + poll_seconds
                _reclaim_stale()
                _novedades()
                try:
                    # Modo automático (0028): los canales salen de la tabla y cada uno
                    # lleva su ritmo, así que la lista de esta vuelta son los que les
                    # tocaba, no todos. Apagado, el camino de siempre: la lista del
                    # panel, resuelta en cada sondeo porque es un callable.
                    rotando = canales.modo_todos()
                    if rotando:
                        if clock() >= next_descubrimiento:
                            next_descubrimiento = (
                                clock() + canales.MINUTOS_ENTRE_DESCUBRIMIENTOS * 60
                            )
                            _descubrir_canales(reader)
                        current = canales.por_sondear()
                    else:
                        current = list(channels() if callable(channels) else channels)
                    try:
                        tick = watch_tick(reader, current, lookback_hours, rotando=rotando)
                    except Exception as exc:
                        # El latido va aparte del aviso: lo lee el panel, no el equipo
                        # de operaciones. Se vuelve a lanzar tal cual.
                        estado_lector.registrar_fallo(exc)
                        raise
                    estado_lector.registrar_ok(tick.user_id, tick.team, tick.channels_read)
                    # El código del workspace, para el enlace "Open in app" de los avisos
                    # (0041). Pregunta a Slack una vez por proceso y luego cada varias
                    # horas, y no lanza.
                    enlace_app.recordar(reader)
                    resolved = resolve_pending()
                    logger.info(
                        "slack: %d mensajes nuevos, %d respuestas nuevas en %d hilos, "
                        "%d miembros nuevos; %d encolados",
                        tick.messages_new,
                        tick.replies_new,
                        tick.threads_read,
                        tick.members_new,
                        resolved.enqueued,
                    )
                    for error in tick.errors:
                        logger.warning("slack: %s", error)
                except SlackAuthFailed as exc:
                    _credencial_caducada(exc)

            if clock() >= next_rastro:
                next_rastro = clock() + dms.MINUTOS_ENTRE_PASADAS * 60
                _rastro_dms(reader)
                _rojos_cierre(reader)
                _texto_dms(reader)
                # Con el lector: los hilos, las menciones y la gente sin ficha (0038)
                # se comprueban contra Slack antes de avisar. Solo lee.
                _avisos_seguimiento(reader)
                _resumen_del_dia(reader)
                _resumen_saludos(reader)
                _reporte_contratando()
                _resumen_evento()
                # Lo nuevo de lo rojo (0055) va DESPUÉS de todo lo que ya había en esta
                # pasada: si Slack o la base fallan, sus reintentos no retrasan ni el
                # resumen del día ni los avisos de seguimiento. Y los recordatorios salen
                # cuando `_avisos_seguimiento` ya cerró lo que vio contestado en vivo.
                _rojos_recordatorios(reader)
                _marcador_rojos()

            _radar()
            _decisor()
            _senales(reader)
            _eventos_canal(reader)
            _miembros_nuevos(reader)
            _listas_evento(reader)
            _hubspot_evento()
            if clock() >= next_hubspot:
                next_hubspot = clock() + MINUTOS_ENTRE_PASADAS_HUBSPOT * 60
                _hubspot()
            # Lo nuevo de lo rojo (0055) que va en cada vuelta, detrás de todo lo que ya
            # había: las sugerencias llaman al modelo y las dos publican en Slack, y
            # ninguna puede hacer esperar a un aviso de los de siempre. Las sugerencias
            # siguen yendo después de las alertas y los eventos, que publican lo rojo.
            _rojos_sugerencias()
            _resultados_contacto()

            try:
                result = run_next_job(reader)
            except SYSTEM_STOPS as exc:
                ops_alerts.alert("parada_del_sistema", str(exc))
                sleep(SYSTEM_STOP_PAUSE_SECONDS)
            except SlackAuthFailed as exc:
                _credencial_caducada(exc)
                sleep(IDLE_SECONDS)
            else:
                if result is None or result.status == "limitado":
                    sleep(IDLE_SECONDS)
                elif result.status != "hecho":
                    logger.info(
                        "research %s: %s %s", result.slack_user_id, result.status, result.detail
                    )
        except Exception as exc:
            # Un parpadeo de Postgres o de la red tumba cualquiera de las
            # llamadas de arriba. Morir aquí deja la tarea en_curso y a esa
            # persona bloqueada hasta el siguiente reclaim: mejor avisar una vez
            # por racha y reintentar despacio.
            # El precio de que la guarda sea tan ancha: un error de programación
            # (un TypeError tras un refactor) también se queda reintentando en
            # silencio. Por eso cada vuelta fallida escribe la traza entera.
            if not failing:
                ops_alerts.alert("ciclo_fallido", f"{type(exc).__name__}: {exc}")
                failing = True
            logger.exception("ciclo del worker fallido; se reintenta")
            sleep(IDLE_SECONDS)
        else:
            failing = False

        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            break
    return cycles
