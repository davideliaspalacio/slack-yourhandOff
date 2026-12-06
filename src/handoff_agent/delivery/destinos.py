"""A qué canal del Slack de Handoff va cada aviso (migración 0051).

Todo lo que el agente publica caía en un solo canal, y AG lo encontraba demasiado
ruidoso. Dos destinos más, los dos del Slack de Handoff y los dos vacíos por omisión:

- `canal_introducciones`: las presentaciones y los miembros nuevos, y el resumen diario
  de a quién falta saludar (`resumen_saludos.py`). Lo que trae señal de posible cliente
  se queda en el canal principal (`alta_senal`). Si este canal falla, sus avisos caen
  al principal: mejor allí que perdidos.
- `canal_dms`: todo lo que sale de los mensajes directos de AG -- los avisos y
  recordatorios de conversaciones, las respuestas sugeridas y la parte del resumen del
  día que habla de ellas. Es un canal privado: solo están él y quien mantiene esto. Si
  este canal falla, lo suyo NO cae al principal (`hacia(..., privado=True)`): no se
  publica, los casos quedan sin marcar y vuelven cuando el canal se arregle.

Con una clave vacía, lo suyo va al canal principal exactamente como antes: `hacia`
no añade nada y `slack_writer.post_card` recibe los dos argumentos de siempre.

Este módulo solo decide el destino. Que el destino valga (parece un id de canal, no es
un canal vigilado del Founders Club) y qué pasa si Slack lo rechaza lo resuelve el
escritor (`slack_writer.post_card`), que es el único sitio que publica: ahí un destino
malo cae al canal principal y nunca cuesta un mensaje.
"""

from __future__ import annotations

import logging
from datetime import datetime

from .. import db, db_config
from ..config import load_settings
from . import bands, prioridad, slack_writer

logger = logging.getLogger(__name__)

CLAVE_INTRODUCCIONES = "canal_introducciones"
CLAVE_DMS = "canal_dms"
# Cuánto se espera, como mucho, a que el detector de señales lea una presentación antes
# de decidir a qué canal va (`esperar_senal`).
ESPERA_SENAL_MIN = 10


def _configurado(clave: str) -> str | None:
    """El id guardado en `config`, en mayúsculas, o None si está vacío. Si la base no
    contesta, None: el aviso sale en el canal principal, que es mejor que no salir."""
    try:
        valor = db_config.value(clave, "")
    except Exception:
        logger.exception("destinos: no se pudo leer %s; se usa el canal principal", clave)
        return None
    return valor.strip().upper() or None


def introducciones() -> str | None:
    """El canal de las presentaciones y los miembros nuevos. None = el principal."""
    return _configurado(CLAVE_INTRODUCCIONES)


def dms() -> str | None:
    """El canal privado de lo que sale de los mensajes directos, tal como está en
    Settings (valga o no: lo comprueba el escritor, que ahí no cae al principal). None =
    sin configurar, todo va al principal como siempre. Poner aquí el propio canal
    principal es no haber configurado nada: no hay canal privado que proteger."""
    canal = _configurado(CLAVE_DMS)
    principal = (load_settings().handoff_channel_id or "").strip().upper()
    return None if canal == principal else canal


def aceptados() -> set[str]:
    """Los destinos alternativos de los que el receptor de los botones (`web/app.py`)
    acepta clics: los configurados que el escritor daría por buenos. El canal principal
    no está aquí: ese lo comprueba el receptor por su cuenta, sin tocar la base."""
    validos = (slack_writer.destino_valido(canal) for canal in (introducciones(), dms()))
    return {canal for canal in validos if canal}


def hacia(canal: str | None, privado: bool = False) -> dict:
    """Los argumentos de más para `slack_writer.post_card(bloques, texto, **hacia(c))`.
    Sin destino no hay ninguno y la llamada es la de siempre, con dos argumentos: con
    las claves vacías nada cambia. `privado` es lo que sale de los mensajes directos:
    ese destino es obligatorio, y si no se puede usar no se publica en ningún otro."""
    if canal is None:
        return {}
    return {"canal": canal, "obligatorio": True} if privado else {"canal": canal}


# ---------------------------------------------------------------------------------
# Qué presentación se queda en el canal principal
# ---------------------------------------------------------------------------------


def alta_senal(
    prospect_id: str | None = None,
    slack_user_id: str | None = None,
    mensaje: tuple[str, str] | None = None,
) -> bool:
    """Si esta presentación (o este miembro nuevo) trae señal de posible cliente.

    Sin clasificador nuevo: son las dos señales que el sistema ya tenía.

    1. **La presentación misma dice una necesidad**: el detector de señales
       (`signals/detector.py`, vía `signals/procesar.py`) ya leyó ese mensaje y dejó una
       fila en `message_signals` con `detectada`. Es la misma detección que publica el
       aviso "They asked". Solo aplica cuando hay mensaje (`mensaje` = canal y ts del
       original); un miembro nuevo no escribió nada. Si el detector aún no la leyó, el
       aviso espera unos minutos antes de llegar aquí (`esperar_senal`).
    2. **La persona es señal alta**: su último dossier da banda `alta` (`bands.band_for`),
       la que las tarjetas llaman HIGH SIGNAL y `prioridad.nivel` pone en ACT NOW.
    """
    if mensaje is not None:
        canal, ts = mensaje
        fila = db.fetch_one(
            "select 1 as hay from message_signals "
            "where channel_id = %s and ts = %s and detectada limit 1",
            (canal, ts),
        )
        if fila is not None:
            return True
    if not prospect_id:
        return False
    fila = db.fetch_one(
        "select content from dossiers where prospect_id = %s order by version desc limit 1",
        (prospect_id,),
    )
    contenido = fila["content"] if fila else None
    if not isinstance(contenido, dict):
        return False
    banda = bands.band_for(contenido, slack_user_id)
    return prioridad.nivel(prioridad.RESEARCH, banda=banda) == prioridad.AHORA


def esperar_senal(evento_id: str, ahora: datetime) -> bool:
    """Si el aviso de esta presentación debe esperar a la pasada siguiente.

    Que una presentación se quede en el canal principal depende de lo que el detector de
    señales diga de ella (`alta_senal`), y el detector puede no haberla leído todavía:
    va por lotes y tiene sus propias paradas. Sin su fila en `message_signals` no se
    sabe, y mandarla ya al canal de introducciones sería decidir "no trae señal" sin
    haber mirado. Así que se espera, pero poco: `ESPERA_SENAL_MIN` desde que se apuntó
    el evento. Pasado ese plazo sale con lo que haya.

    No se espera nunca si no hay canal de introducciones (todo va al principal, como
    siempre) ni si las señales están apagadas (esa fila no va a llegar). Ante un fallo,
    tampoco: el aviso no puede quedarse atascado por esto."""
    try:
        if introducciones() is None or not db_config.value("senales_activas", True):
            return False
        fila = db.fetch_one(
            """
            select 1 as hay from eventos_canal e
             where e.id = %s
               and e.created_at > %s - make_interval(mins => %s)
               and not exists (select 1 from message_signals ms
                                where ms.channel_id = e.channel_id and ms.ts = e.ts)
            """,
            (evento_id, ahora, ESPERA_SENAL_MIN),
        )
        return fila is not None
    except Exception:
        logger.exception("destinos: no se pudo saber si esperar al detector; no se espera")
        return False


def de_presentacion(
    prospect_id: str | None = None,
    slack_user_id: str | None = None,
    mensaje: tuple[str, str] | None = None,
) -> str | None:
    """Dónde va el aviso de una presentación o de un miembro nuevo: al canal de
    introducciones si está configurado, salvo que traiga señal de posible cliente
    (`alta_senal`), que se queda en el principal. None = el principal.

    Si no se puede saber (la base falla), al principal: es donde nadie se pierde un
    posible cliente."""
    canal = introducciones()
    if canal is None:
        return None
    try:
        if alta_senal(prospect_id, slack_user_id, mensaje):
            return None
    except Exception:
        logger.exception("destinos: no se pudo valorar la presentación; va al canal principal")
        return None
    return canal
