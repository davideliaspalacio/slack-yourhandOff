"""El único sitio del código que escribe en Slack, y solo en el de Handoff.

El lector del Founders Club y este escritor son clases/módulos distintos con
tokens distintos a propósito: así "el agente nunca escribe en el Founders
Club" es algo que impone el código, no una intención. Antes de publicar o
actualizar una tarjeta se comprueba que el canal de destino no sea uno de los
vigilados (los del panel y los de `SLACK_CHANNEL_IDS`) y que exista un token de bot propio
de Handoff — nunca se reutiliza ni se cae de vuelta al token de lectura.

Desde 0051 una tarjeta puede ir a otro canal del Slack de Handoff (`post_card(...,
canal=...)`): el de las presentaciones o el privado de los mensajes directos, que
resuelve `delivery/destinos.py`. Ese destino pasa por las mismas comprobaciones que el
canal de siempre y además tiene que parecer un id de canal. Nunca cuesta un mensaje: un
destino mal escrito, vigilado, o en el que el bot no está, cae al canal principal.

Salvo que el destino sea `obligatorio`: lo que sale de los mensajes directos de AG va a
su canal privado o no va a ningún sitio. Ahí un destino que no vale no cae al principal:
se avisa y se lanza `DestinoNoDisponible`, y quien publica deja el caso sin marcar.

Qué es "un canal vigilado" (`_guard_target_channel`), sea cual sea el modo de vigilancia:
la lista del panel, la del entorno, cualquier canal que el lector haya visto en el
Founders Club (la tabla `canales`, de la que salen los del modo automático) y el canal de
presentaciones del club (`canal_presentaciones`).
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .. import db, ops_alerts, secretos
from ..config import Settings, load_settings

logger = logging.getLogger(__name__)


# Cómo tiene que ser un destino alternativo (0051): un id de canal público (C…) o
# privado (G…, o C… en los workspaces nuevos). La misma expresión que valida la base.
CANAL_DESTINO = re.compile(r"^[CG][A-Z0-9]{8,}$")
# Lo que Slack contesta cuando el bot no puede publicar en el canal configurado: no lo
# han invitado, el id no existe en este workspace, o el canal está archivado. Cualquier
# otro fallo (Slack caído, límite de peticiones) no es culpa del destino y se propaga
# como siempre, para que quien publica reintente.
ERRORES_DE_DESTINO = frozenset({"not_in_channel", "channel_not_found", "is_archived"})
TIPO_ALERTA_DESTINO = "canal_destino"
# Cada cuánto se repite el aviso de un destino inalcanzable mientras siga así.
HORAS_ENTRE_ALERTAS_DESTINO = 24
# Lo que ya se dijo en este proceso: un destino inválido se anota una vez, no en cada
# mensaje.
_ya_anotado: set[tuple[str, str]] = set()


class SlackWriteRefused(RuntimeError):
    """Falta el token del bot, falta el canal, o el destino es un canal vigilado."""


class DestinoNoDisponible(SlackWriteRefused):
    """Un destino obligatorio (el canal privado de los mensajes directos) no admite el
    mensaje. No se publicó en ningún sitio."""


def _require_bot_token(settings: Settings) -> str:
    if not settings.handoff_bot_token:
        raise SlackWriteRefused("falta HANDOFF_SLACK_BOT_TOKEN")
    return settings.handoff_bot_token


@lru_cache(maxsize=1)
def _client() -> WebClient:
    settings = load_settings()
    token = _require_bot_token(settings)
    return WebClient(token=token, timeout=settings.http_timeout_seconds)


def _del_club(canal: str) -> bool:
    """Si el lector conoce ese canal del Founders Club, se vigile o no ahora mismo: está
    en la tabla `canales` (lo que el watcher y el descubrimiento del modo automático
    guardan) o es el canal de presentaciones del club (`canal_presentaciones`)."""
    fila = db.fetch_one(
        """
        select 1 as hay from canales where upper(btrim(channel_id)) = %(canal)s
        union all
        select 1 from config
         where key = 'canal_presentaciones' and jsonb_typeof(value) = 'string'
           and upper(btrim(value #>> '{}')) = %(canal)s
        limit 1
        """,
        {"canal": canal},
    )
    return fila is not None


def _guard_target_channel(channel: str | None, settings: Settings) -> str:
    if not channel:
        raise SlackWriteRefused("falta el canal de destino")
    # Normalizar: espacios en blanco y comparación insensible a mayúsculas
    channel_normalized = channel.strip().upper()
    # La unión de las dos fuentes: un canal añadido desde el panel queda
    # prohibido como destino, y uno que solo esté en el entorno también.
    watched = (*secretos.slack_channel_ids(), *settings.slack_channel_ids)
    for watched_id in watched:
        if channel_normalized == watched_id.upper():
            raise SlackWriteRefused(
                f"{channel} es un canal vigilado del Founders Club: no se escribe allí"
            )
    # Y lo que no está en ninguna lista a mano (0051): los canales del modo automático y
    # el de presentaciones del club. Si no se puede comprobar, no se escribe.
    try:
        del_club = _del_club(channel_normalized)
    except Exception as exc:
        raise SlackWriteRefused(
            f"no se pudo comprobar si {channel} es un canal del Founders Club"
        ) from exc
    if del_club:
        raise SlackWriteRefused(f"{channel} es un canal del Founders Club: no se escribe allí")
    return channel


def _anotar_una_vez(canal: str, motivo: str) -> None:
    if (canal, motivo) in _ya_anotado:
        return
    _ya_anotado.add((canal, motivo))
    logger.warning("destino %r descartado (%s): se publica en el canal principal", canal, motivo)


def _revisar_destino(canal: object, settings: Settings) -> tuple[str | None, str | None]:
    """(el destino tal como se puede usar, por qué no vale). Los dos None = no hay
    destino configurado. Vale si parece un id de canal y no es un canal del Founders
    Club."""
    limpio = canal.strip().upper() if isinstance(canal, str) else ""
    if not limpio:
        return None, None
    if not CANAL_DESTINO.match(limpio):
        return None, "not a Slack channel ID"
    try:
        _guard_target_channel(limpio, settings)
    except SlackWriteRefused:
        return None, "a Founders Club channel"
    return limpio, None


def destino_valido(canal: str | None, settings: Settings | None = None) -> str | None:
    """El destino alternativo tal como se puede usar, o None si no hay o no vale.

    Lo que no vale se anota una vez y devuelve None. Lo usan `post_card` y el receptor
    de los botones (`web/app.py`), para que los dos acepten exactamente los mismos
    canales."""
    destino, motivo = _revisar_destino(canal, settings or load_settings())
    if motivo:
        _anotar_una_vez(str(canal).strip().upper(), motivo)
    return destino


def _alertar_destino(canal: str, error: str, obligatorio: bool = False) -> None:
    """Avisa de que el canal configurado no admite mensajes, sin repetirse.

    Va por `ops_alerts` como cualquier fallo que necesita a una persona (log, ledger y
    el webhook de Handoff). Una vez por canal y error cada `HORAS_ENTRE_ALERTAS_DESTINO`:
    lo cuenta el ledger, así que tampoco se repite entre el worker y el servicio web ni
    tras un reinicio. El texto solo lleva el id del canal y el motivo: nunca nada del
    mensaje que se iba a publicar. Nada de esto puede lanzar."""
    # Lo que haya en Settings puede no ser un id: recortado, por si es un texto largo.
    visible = canal[:30]
    consecuencia = (
        "Messages meant for it contain direct messages, so they are being held back, not "
        "posted anywhere else"
        if obligatorio
        else "Messages meant for it are going to the main channel instead"
    )
    mensaje = (
        f"Channel {visible} cannot be used ({error}). {consecuencia}. Use a channel in the "
        "Handoff workspace, invite the Handoff Agent app to it, and check the channel ID "
        "in Settings."
    )
    clave = (visible, f"alerta:{error}:{obligatorio}")
    try:
        reciente = db.fetch_one(
            "select 1 as hay from agent_actions where action = 'alerta_operativa' "
            "and payload->>'tipo' = %s and payload->>'mensaje' = %s "
            "and created_at >= now() - make_interval(hours => %s) limit 1",
            (TIPO_ALERTA_DESTINO, mensaje, HORAS_ENTRE_ALERTAS_DESTINO),
        )
    except Exception:
        # Sin poder mirar el ledger, al menos una vez por proceso.
        logger.exception("no se pudo comprobar si ya se avisó del destino %s", visible)
        reciente = clave in _ya_anotado
    _ya_anotado.add(clave)
    if reciente:
        logger.warning("destino %s sigue sin admitir mensajes (%s)", visible, error)
        return
    try:
        ops_alerts.alert(TIPO_ALERTA_DESTINO, mensaje)
    except Exception:
        logger.exception("no se pudo avisar del destino %s", visible)


def _error_de_destino(exc: Exception) -> str | None:
    """El código de error de Slack si el fallo es del canal de destino; None si no."""
    if not isinstance(exc, SlackApiError):
        return None
    respuesta = exc.response
    error = respuesta.get("error") if hasattr(respuesta, "get") else None
    return error if error in ERRORES_DE_DESTINO else None


def post_card(
    blocks: list[dict], text: str, canal: str | None = None, obligatorio: bool = False
) -> tuple[str, str]:
    """Publica una tarjeta nueva en el Slack de Handoff y devuelve dónde quedó.

    Sin `canal` va al canal de Handoff configurado, como siempre. Con `canal` (0051) va
    a ese otro canal del mismo workspace, si vale (`destino_valido`) y si Slack lo
    admite. Si no:

    - por omisión cae al principal (las presentaciones: mejor allí que perdidas);
    - con `obligatorio` no se publica en ningún sitio: se avisa y se lanza
      `DestinoNoDisponible` (lo que sale de los mensajes directos solo puede verse en
      su canal privado).

    Lo que se devuelve es el canal en el que de verdad quedó el mensaje: es lo que hay
    que guardar para poder actualizarlo después.

    Las comprobaciones de token y canal se hacen aquí, no solo dentro de
    `_client()`: en los tests `_client` se sustituye por un doble que no las
    aplicaría, y un token o un canal mal configurados tienen que impedir la
    publicación pase lo que pase con el cliente real.
    """
    settings = load_settings()
    _require_bot_token(settings)
    # El principal se comprueba siempre, también cuando hay otro destino: es la red de
    # todos los demás y, si está mal, no se publica nada en ningún sitio.
    channel = _guard_target_channel(settings.handoff_channel_id, settings)
    destino, motivo = _revisar_destino(canal, settings)
    if motivo:
        pedido = str(canal).strip().upper()
        if obligatorio:
            _alertar_destino(pedido, motivo, obligatorio=True)
            raise DestinoNoDisponible(f"el destino obligatorio no vale: {motivo}")
        _anotar_una_vez(pedido, motivo)
    if obligatorio and destino is None:
        # Sin destino no hay "obligatorio" que valga: quien llama se equivocó, y lo
        # privado no puede acabar en el principal por eso.
        raise DestinoNoDisponible("falta el destino obligatorio")
    if destino and destino != channel.strip().upper():
        try:
            response = _client().chat_postMessage(channel=destino, blocks=blocks, text=text)
            return response["channel"], response["ts"]
        except Exception as exc:
            error = _error_de_destino(exc)
            if error is None:
                raise
            _alertar_destino(destino, error, obligatorio)
            if obligatorio:
                raise DestinoNoDisponible(f"{destino}: {error}") from exc
    response = _client().chat_postMessage(channel=channel, blocks=blocks, text=text)
    return response["channel"], response["ts"]


# La forma de un `ts` de Slack: lo único que se acepta como hilo.
TS_MENSAJE = re.compile(r"^\d{1,12}\.\d{1,9}$")


def post_hilo(channel: str, thread_ts: str, blocks: list[dict], text: str) -> str:
    """Publica una respuesta en el hilo de un mensaje ya publicado en el Slack de
    Handoff y devuelve su `ts` (0055: los recordatorios de un aviso rojo y la pregunta
    de cómo fue un contacto).

    `channel` y `thread_ts` son los que devolvió `post_card` al publicar ese mensaje (o
    los del mensaje donde se pulsó un botón, ya comprobados por `web/app.py`). Pasa por
    las mismas comprobaciones que `post_card` y `update_card` -- token propio del bot,
    y nunca un canal del Founders Club -- y dos más: el canal tiene que parecer un id de
    canal, salvo que sea el principal, y el hilo un `ts`.

    A diferencia de `post_card`, aquí no hay canal de reserva, nunca: una respuesta
    solo tiene sentido en el hilo de su mensaje, y lo que cuelga de un mensaje del canal
    privado de los mensajes directos no puede acabar en otro sitio. Si el canal no
    admite el mensaje se avisa y se lanza `DestinoNoDisponible`; cualquier otro fallo
    de Slack se propaga tal cual. Nunca se difunde al canal (`reply_broadcast`): queda
    dentro del hilo.
    """
    settings = load_settings()
    _require_bot_token(settings)
    _guard_target_channel(channel, settings)
    canal = channel.strip().upper()
    principal = (settings.handoff_channel_id or "").strip().upper()
    if canal != principal and not CANAL_DESTINO.match(canal):
        raise SlackWriteRefused("el canal del hilo no parece un id de canal de Slack")
    if not isinstance(thread_ts, str) or not TS_MENSAJE.match(thread_ts):
        raise SlackWriteRefused("falta el mensaje del que cuelga el hilo")
    try:
        # El canal, tal como vino: es el que Slack devolvió al publicar el mensaje.
        response = _client().chat_postMessage(
            channel=channel.strip(), thread_ts=thread_ts, blocks=blocks, text=text
        )
    except Exception as exc:
        error = _error_de_destino(exc)
        if error is None:
            raise
        _alertar_destino(canal, error, obligatorio=True)
        raise DestinoNoDisponible(f"{canal}: {error}") from exc
    return response["ts"]


def open_modal(trigger_id: str, view: dict) -> None:
    """Abre una ventana (modal) a quien acaba de pulsar un botón en el Slack de Handoff
    (0055: "Add a note").

    No publica en ningún canal: Slack solo la enseña a la persona cuyo clic generó ese
    `trigger_id`, y el clic ya pasó la firma y la comprobación de canal de
    `web/app.py`. Aun así exige el token propio del bot, como todo este módulo. Un
    `trigger_id` caduca a los 3 segundos: si Slack lo rechaza, se propaga y quien llama
    decide (lo normal es no hacer nada)."""
    settings = load_settings()
    _require_bot_token(settings)
    if not isinstance(trigger_id, str) or not trigger_id.strip():
        raise SlackWriteRefused("falta el trigger_id del clic")
    _client().views_open(trigger_id=trigger_id, view=view)


def card_permalink(channel: str, ts: str) -> str | None:
    """El enlace real de una tarjeta ya publicada -- lo que de verdad la abre.

    A diferencia de `post_card`/`update_card`, esto es una lectura: no puede
    escribir en el Founders Club, así que no pasa por `_guard_target_channel`.
    Sigue exigiendo el token de bot propio de Handoff, igual que el resto del
    módulo -- nunca se cae al token de lectura del Founders Club. Cualquier
    fallo de la llamada (canal borrado, ts inválido, Slack caído) se traga y
    devuelve None: quien la use (el SMS de la Task 7) tiene que poder salir
    sin enlace antes que no salir en absoluto.
    """
    settings = load_settings()
    _require_bot_token(settings)
    try:
        response = _client().chat_getPermalink(channel=channel, message_ts=ts)
        return response["permalink"]
    except Exception:
        logger.exception("no se pudo obtener el permalink de %s/%s", channel, ts)
        return None


def update_card(channel: str, ts: str, blocks: list[dict], text: str) -> None:
    """Actualiza en el sitio una tarjeta ya publicada.

    Sujeta a las mismas comprobaciones que `post_card`: un `channel` que
    apunte al Founders Club, o que llegue vacío, se rechaza igual.
    """
    settings = load_settings()
    _require_bot_token(settings)
    _guard_target_channel(channel, settings)
    _client().chat_update(channel=channel, ts=ts, blocks=blocks, text=text)
