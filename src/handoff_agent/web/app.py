"""Recibe los clics de la tarjeta y sirve el MCP remoto. Es lo único expuesto a internet.

Cuatro puertas, cada una con su llave: `/slack/acciones` verifica la firma de Slack,
`/mcp` (web/mcp_auth.py) exige una credencial personal, `/oauth/*` (web/oauth.py) es
el servidor de autorización que las emite tras un login contra Supabase Auth, y
`/panel/chat/enviar` exige el access token de la sesión del panel y lo cambia por el
correo de su dueño contra ese mismo Supabase Auth. `/salud` y los `/.well-known/*` son
públicos y no llevan nada sensible.

`/panel/chat/enviar` existe porque el panel no tiene ningún otro camino hasta el worker:
todo lo que hace pasa por PostgREST y por las funciones RLS de la base (el modo de
pruebas encola y el worker drena, ver `panel/app/(panel)/pruebas/`), y mandar un mensaje
a Slack necesita la credencial de sesión de Anthony, que vive en el worker y nunca sale
de él. Quién llama se resuelve SIEMPRE del token y nunca del cuerpo de la petición: el
correo que acaba en la fila de auditoría tiene que ser el de quien pulsó el botón, porque
el mensaje sale en Slack con el nombre de Anthony.

Slack corta a los 3 segundos, así que cada acción es una escritura corta en la
base y una actualización de la tarjeta -- ambas síncronas, y por eso corren en
`run_in_threadpool` en vez de bloquear el bucle de eventos. Nada de research
aquí: "Research more" encola y se va.

Desde 0052 por `/slack/acciones` entran también los menús de cada línea del resumen del
día (`delivery/acciones_linea.py`): mismas comprobaciones, mismo apunte en el ledger, y
se repinta solo la línea pulsada (ver `_handle_linea`).

Nada de lo que llega en el cuerpo de la petición se confía: puede venir
falsificado (de ahí la firma), truncado, o simplemente no ser lo que Slack
manda. Ninguna entrada, por rara que sea, puede terminar en un 500 ni en una
escritura a medias -- ver las correcciones del controlador en el brief de esta
tarea. El cuerpo y el payload nunca se registran en los logs: llevan el token
de verificación heredado de Slack, que es tan sensible como un secreto.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import chat_envio, db, ledger
from ..config import Settings, load_settings
from ..delivery import (
    acciones_linea,
    card,
    destinos,
    prioridad,
    recordatorios_rojos,
    resultado_contacto,
    rojos,
    seguimiento_canal,
    slack_writer,
)
from ..delivery.card import _escape_mrkdwn
from ..ingest import queue
from ..mcp_remoto import mcp as mcp_remoto
from . import oauth, slack_signature
from .mcp_auth import GuardiaMCP

logger = logging.getLogger(__name__)

# MCP remoto (mcp_remoto.py) en `/mcp`, detrás de la puerta de credenciales
# (mcp_auth.py): sin token válido, 401 antes de que corra ninguna herramienta. Valen un
# token estático del panel (0023) y un access token OAuth (0026, web/oauth.py).
guardia_mcp = GuardiaMCP()


@asynccontextmanager
async def _ciclo_de_vida(_app: FastAPI) -> AsyncIterator[None]:
    """Arranca el gestor de sesiones del MCP junto con la app web.

    Se crea una app MCP nueva en cada arranque (un gestor de sesiones solo puede
    ejecutarse una vez). Sin estado (`stateless_http`) y con respuestas JSON: cada
    petición es independiente, así que un redeploy de Railway no deja a nadie con una
    sesión muerta, y no hace falta ningún canal SSE abierto. La protección contra DNS
    rebinding del SDK está pensada para servidores en localhost sin autenticación; este
    va detrás de un token Bearer (que un navegador engañado no puede adjuntar) y con
    otro dominio, así que se apaga: dejada en su valor por defecto rechazaría con 421 el
    dominio de Railway.
    """
    interna = mcp_remoto.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with interna.router.lifespan_context(interna):
        guardia_mcp.destino = interna
        try:
            yield
        finally:
            guardia_mcp.destino = None


app = FastAPI(title="handoff-acciones", lifespan=_ciclo_de_vida)
app.router.routes.append(Route("/mcp", endpoint=guardia_mcp))
# Servidor de autorización OAuth del MCP (web/oauth.py): metadatos, registro de cliente,
# login y tokens. Es la tercera puerta expuesta a internet, y la única con un formulario
# de contraseña: sus propias defensas están documentadas allí.
app.include_router(oauth.router)

# El cliente de Claude canjea el código desde el navegador, así que sin CORS el
# preflight de /oauth/token muere con 405 y el canje nunca llega (visto en
# producción el 2026-10-13: login correcto, redirección correcta y ni una sola
# petición al endpoint de token). Se abre solo a los dominios de Claude, solo
# para lo que necesita, y sin credenciales de navegador: la autorización viaja
# en la cabecera Authorization, no en cookies. `WWW-Authenticate` se expone
# porque es lo que le dice al cliente dónde está el servidor de autorización.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https://(.*\.)?(claude\.ai|claude\.com|anthropic\.com)",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["authorization", "content-type", "mcp-protocol-version", "mcp-session-id"],
    expose_headers=["WWW-Authenticate", "Mcp-Session-Id", "MCP-Protocol-Version"],
    allow_credentials=False,
    max_age=600,
)

# "ver_original" es un botón de tipo URL: Slack manda igualmente un
# block_actions para él, pero no representa una acción nuestra -- no está en
# este conjunto, así que cae en el mismo camino que cualquier action_id
# desconocido: 200, sin tocar la base ni repintar la tarjeta.
NEW_STATE = {"contactado": "contactado", "descartar": "descartado"}
NOTES = {
    "contactado": "✅ Marked as contacted",
    "descartar": "🚫 Discarded: won't show up again",
}
# Un ID de usuario o de bot de Slack real: solo entonces se usa la mención viva
# <@ID>. Cualquier otra cosa (falta el id, viene vacío, viene manipulado) cae
# al nombre de usuario, ya escapado.
SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]+$")


@app.get("/salud")
def salud() -> dict:
    return {"ok": True}


def _parse_payload(body: bytes) -> dict | None:
    """None si el cuerpo no es lo que Slack manda: ni bien formado como
    `application/x-www-form-urlencoded` con un campo `payload`, ni JSON válido
    dentro de ese campo. Cualquier otra cosa (verbose pero deliberado: nunca
    dejar pasar una excepción sin nombrar) responde 400 sin tocar la base."""
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return None
    try:
        raw = parse_qs(text)["payload"][0]
    except (KeyError, IndexError):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _channel_allowed(channel_id: str | None, settings: Settings) -> bool:
    """Comparación normalizada, igual que `slack_writer._guard_target_channel`:
    solo el canal de Handoff configurado y, desde 0051, los dos destinos de Settings
    (`canal_introducciones`, `canal_dms`) que el escritor daría por buenos. Ningún otro.

    Los destinos se leen de la base solo si el clic no viene del canal principal, y si
    la base no contesta se rechaza: ante la duda, no se acepta un canal."""
    if not channel_id or not settings.handoff_channel_id:
        return False
    canal = channel_id.strip().upper()
    if canal == settings.handoff_channel_id.strip().upper():
        return True
    try:
        return canal in destinos.aceptados()
    except Exception:
        logger.exception("acciones: no se pudieron leer los canales de destino")
        return False


def _mention(user: dict) -> str:
    user_id = user.get("id") or ""
    if SLACK_ID_RE.match(user_id):
        return f"<@{user_id}>"
    return _escape_mrkdwn(user.get("username") or "unknown")


def _investigar_mas_note(person: dict) -> str:
    """`delivery/card.py` ya no dibuja el botón "Research more" (Task 2: ese
    trabajo se mudó al panel, "Help the research" / `panel_ayudar_research`,
    migración 0008) -- pero las tarjetas publicadas antes de ese cambio siguen
    vivas en Slack con el botón puesto, y sus clics tienen que seguir
    funcionando. Por eso este manejador y sus tests se quedan tal cual.

    No encola nunca a una persona descartada: la regla global es que una
    persona descartada no vuelve a generar nada, y el worker de research la
    saltaría igualmente -- pero es mejor no gastar ni la fila de la cola.

    Una persona contactada sí se reencola (el research sigue corriendo para
    ella, ver research/worker.py y delivery/deliver.py NO_ALERT_STATES): solo
    deja de avisar, así que la nota lo dice para que nadie espere una tarjeta
    nueva.
    """
    if person["state"] == "descartado":
        return "🚫 Discarded: won't be researched again"
    queued = queue.enqueue(person["slack_user_id"], "manual")
    if person["state"] == "contactado":
        suffix = " (contacted: no new card will be posted)"
        return (
            f"🔁 Queued for new research{suffix}"
            if queued
            else f"⏳ Already queued for research{suffix}"
        )
    return "🔁 Queued for new research" if queued else "⏳ Already queued for research"


def _apply_action(action_id: str, person: dict) -> str:
    """Aplica el efecto en la base y devuelve la nota para la tarjeta.

    "descartar" es idempotente por construcción: el UPDATE dos veces sobre el
    mismo estado no es un error, solo un no-op observable.
    """
    if action_id == "investigar_mas":
        return _investigar_mas_note(person)
    db.execute(
        "update prospects set state = %s, updated_at = now() where id = %s",
        (NEW_STATE[action_id], person["id"]),
    )
    return NOTES[action_id]


def _cerrar_rojos(prospect_id: object, accion: object, user: dict) -> None:
    """Un botón acaba de cambiar a una persona: sus avisos rojos dejan de estar abiertos
    (0055, `delivery/rojos.py`), estén en la tarjeta que estén -- se le deja de recordar
    lo que ya atendió. Vale para los dos botones de una tarjeta y para las cuatro
    acciones de una línea del resumen; cualquier otra acción no cierra nada.

    Va después del cambio de estado y del apunte en el ledger, y no puede estropearlos:
    `rojos.cerrar_de_persona` no lanza, y esta guarda es la segunda línea."""
    try:
        if accion in rojos.MOTIVOS_DE_BOTON:
            por = user.get("id") if isinstance(user.get("id"), str) else None
            rojos.cerrar_de_persona(prospect_id, accion, por)
    except Exception as exc:  # noqa: BLE001 - el estado ya cambió, no se pierde por esto
        logger.warning("acciones: no se pudieron cerrar los avisos rojos: %s", type(exc).__name__)


def _en_canal_privado(channel: object) -> bool:
    """Si el clic viene del canal privado de los mensajes directos (`canal_dms`). Ante
    un fallo, sí: lo que no se sabe si es privado se trata como privado."""
    try:
        privado = destinos.dms()
    except Exception:
        logger.exception("acciones: no se pudo leer el canal privado; el clic se da por privado")
        return True
    return privado is not None and isinstance(channel, str) and channel.strip().upper() == privado


def _quitar_prioridad(blocks: list) -> None:
    """Quita la marca de prioridad de la cabecera (0039): una tarjeta que ya dice
    "Contacted" o "Discarded" no puede seguir diciendo "ACT NOW". Solo toca el primer
    bloque y solo si empieza por una marca de las de `prioridad.py`; con cualquier otra
    forma -- es entrada de Slack, nunca se confía en ella -- no hace nada."""
    primero = blocks[0] if blocks else None
    texto = primero.get("text") if isinstance(primero, dict) else None
    if isinstance(texto, dict) and isinstance(texto.get("text"), str):
        blocks[0] = {**primero, "text": {**texto, "text": prioridad.sin_marca(texto["text"])}}


def _es_acciones(block: dict) -> bool:
    return block.get("type") == "actions"


def _con_botones_de_estado(block: dict) -> bool:
    """Si a esta fila le queda algún botón de los que cambian a una persona. Una fila
    solo de enlaces ("Open in panel", "View original message") no cuenta."""
    elementos = block.get("elements")
    return _es_acciones(block) and any(
        isinstance(e, dict) and (e.get("action_id") in NEW_STATE) for e in elementos or []
    )


def _texto_de(block: dict) -> str | None:
    texto = block.get("text")
    cuerpo = texto.get("text") if isinstance(texto, dict) else None
    return cuerpo if isinstance(cuerpo, str) else None


def _poner_nombre(blocks: list, pulsada: int | None, person: dict | None) -> None:
    """Si la tarjeta salió sin nombre (`card.SIN_NOMBRE`: Slack no contestó por el perfil
    al publicarla) y ya se sabe, lo pone. Es el momento en que la tarjeta se reescribe,
    así que es cuando puede corregirse.

    Solo mira DOS bloques, los únicos donde puede estar el nombre de quien se pulsó:

    - el bloque con su nombre en una tarjeta de varias personas (la alerta de un hilo):
      el primero por encima de su fila de botones que no sea su cita. Ahí se para, lleve
      la marca o no: lo que hay más arriba es de otra persona, y buscar más lejos le
      pondría este nombre a quien no es (alguien del mismo hilo que salió sin nombre y
      sin fila propia);
    - la cabecera (el primer bloque), que es donde va el nombre en todas las tarjetas de
      una sola persona. En la de un hilo la cabecera no lleva ningún nombre.

    Solo toca la marca exacta en negrita que pinta `card.nombre_visible`, y el nombre
    entra escapado y recortado por la misma función."""
    nombre = (person or {}).get("full_name")
    if not isinstance(nombre, str) or not nombre.strip():
        return
    marca = f"*{card.SIN_NOMBRE}*"
    candidatos = [0]
    if pulsada is not None:
        for i in range(min(pulsada, len(blocks)) - 1, -1, -1):
            cuerpo = _texto_de(blocks[i])
            if blocks[i].get("type") == "section" and (cuerpo or "").startswith(">"):
                continue  # su cita
            candidatos.insert(0, i)
            break
    for i in candidatos:
        cuerpo = _texto_de(blocks[i]) if i < len(blocks) else None
        if blocks and blocks[i].get("type") == "section" and cuerpo and marca in cuerpo:
            nuevo = cuerpo.replace(marca, f"*{card.nombre_visible(nombre)}*", 1)
            blocks[i] = {**blocks[i], "text": {**blocks[i]["text"], "text": nuevo}}
            return


def _repaint(
    channel: str,
    message: dict | None,
    note_text: str,
    block_id: object = None,
    person: dict | None = None,
) -> None:
    """Reconstruye la tarjeta a partir de los bloques que Slack ya tenía,
    quita los botones y añade la nota. Si Slack no mandó `message` (no
    debería pasar en un `block_actions` de verdad, pero nunca se confía en la
    entrada), no hay nada que repintar.

    No depende de la forma de la tarjeta: vale igual para la de research, la alerta de
    señal, la presentación, la mención o el miembro nuevo, tengan la prioridad que tengan.
    Lo único que mira es dónde están las filas de botones.

    Una tarjeta con varias personas (la alerta de un hilo) lleva una fila por persona.
    Ahí solo se cambia por la nota la fila pulsada (`block_id` es el que Slack manda con
    el clic), en su sitio, y las demás siguen como estaban -- también la de alguien que
    solo tiene enlaces; la marca de prioridad no se quita hasta que no queda ninguna
    persona por atender. Si no se reconoce la fila -- tarjetas antiguas, o una entrada
    rara -- se hace lo de siempre: fuera todos los botones y la nota al final."""
    if message is None:
        return
    blocks = [b for b in (message.get("blocks") or []) if isinstance(b, dict)]
    nota: dict = {"type": "context", "elements": [{"type": "mrkdwn", "text": note_text}]}

    pulsada = None
    if isinstance(block_id, str) and block_id.startswith(card.BLOQUE_PERSONA):
        pulsada = next(
            (i for i, b in enumerate(blocks) if _es_acciones(b) and b.get("block_id") == block_id),
            None,
        )
    # ¿Es una tarjeta de varias personas? Lo es si hay otra fila además de la pulsada:
    # con botones (aunque sean solo enlaces) o ya cambiada por su nota.
    varias = pulsada is not None and any(
        i != pulsada
        and (_es_acciones(b) or str(b.get("block_id") or "").startswith(card.BLOQUE_HECHO))
        for i, b in enumerate(blocks)
    )
    _poner_nombre(blocks, pulsada, person)
    if varias:
        nota["block_id"] = card.BLOQUE_HECHO + block_id[len(card.BLOQUE_PERSONA) :]
        blocks[pulsada] = nota
        if not any(_con_botones_de_estado(b) for b in blocks):
            _quitar_prioridad(blocks)
    else:
        blocks = [b for b in blocks if not _es_acciones(b)]
        _quitar_prioridad(blocks)
        blocks.append(nota)
    try:
        slack_writer.update_card(channel, message.get("ts"), blocks, note_text)
    except Exception as exc:  # noqa: BLE001 - el estado ya cambió, no se pierde por el repintado
        logger.warning("acciones: no se pudo repintar la tarjeta: %s", type(exc).__name__)


# ---------------------------------------------------------------------------------
# El menú de cada línea del resumen del día (0052).
#
# Las mismas reglas que los botones de una tarjeta, con una diferencia: el mensaje es
# una lista de personas y el clic es sobre UNA. Se repinta solo su bloque -- pierde el
# menú y gana una nota debajo -- y los demás se devuelven a Slack tal cual estaban, con
# sus menús.
# ---------------------------------------------------------------------------------

# No es una acción del menú sino lo que se apunta cuando un "Contacted" llega tarde:
# la persona ya estaba descartada y el clic no cambia nada (ver `_handle_linea`).
YA_DESCARTADO = "ya_descartado"
NOTAS_LINEA = {
    acciones_linea.CONTACTADO: "✅ Marked as contacted",
    acciones_linea.RESPONDIDO: "💬 Marked as already replied: quiet until they write again",
    acciones_linea.NO_CALIFICA: "🚫 Not qualified: won't show up again",
    acciones_linea.DESCARTAR: "🚫 Discarded: won't show up again",
    YA_DESCARTADO: "🚫 Already discarded: nothing changed",
}
# El `text` de `chat.update` es solo el texto de reserva de un mensaje que ya existe (un
# repintado no notifica a nadie). Fijo: el del mensaje original viene en la petición.
TEXTO_REPINTADO = "Daily brief"
# El tope de Slack para el texto de un bloque `section`.
SECCION_CHARS = 3000


def _valor_de_linea(action: dict) -> object:
    """El valor elegido: el de la opción si el accesorio es el menú, el suyo si es el
    botón de las líneas con una sola acción."""
    elegida = action.get("selected_option")
    if isinstance(elegida, dict):
        return elegida.get("value")
    return action.get("value")


_TS_RE = re.compile(r"^\d{1,12}\.\d{1,9}$")


def _corte(message: object) -> str:
    """Hasta dónde llega un "ya contesté", con la forma de un `ts` de Slack: el momento
    en que se publicó el mensaje donde está la línea, que es lo que él tenía delante al
    pulsar. Lo que le escribieran DESPUÉS de publicarse el resumen no lo vio en esa
    línea -- o ni siquiera ha llegado aún a la base --, así que el clic no lo cubre y
    sigue contando. El `ts` viene en la petición firmada; si falta, no tiene forma de
    `ts` o dice un momento que aún no ha llegado, vale el instante del clic."""
    ahora = time.time()
    ts = message.get("ts") if isinstance(message, dict) else None
    if isinstance(ts, str) and _TS_RE.match(ts) and float(ts) <= ahora:
        return ts
    return f"{ahora:.6f}"


def _marcar_respondido(linea: acciones_linea.Linea, por: str | None, corte: str) -> bool:
    """ "Already replied": la conversación deja de estar pendiente hasta que la otra
    persona vuelva a escribir. False si esa conversación no existe para nosotros, y
    entonces no se hace nada: el valor de un clic nunca crea una fila de la nada.

    Se guarda quién lo dijo y cuándo, no un mensaje fingido, y aparte hasta dónde cubre
    (`corte`, ver `_corte`). Esa marca nunca retrocede: pulsarlo dos veces, o en un
    resumen más viejo que otro ya marcado, deja lo mismo."""
    tipo, _, resto = (linea.conversacion or "").partition(":")
    if tipo == "dm":
        # Si la línea era de una ficha, el DM tiene que ser el suyo.
        return bool(
            db.execute(
                "update dm_rastro set respondido_a_mano_at = now(), respondido_a_mano_por = %s, "
                "respondido_a_mano_hasta = "
                "greatest(respondido_a_mano_hasta, to_timestamp(%s::numeric)) "
                "where dm_id = %s and (%s::uuid is null or prospect_id = %s::uuid)",
                (por, corte, resto, linea.prospect_id, linea.prospect_id),
            )
        )
    channel_id, _, clave_ts = resto.partition(":")
    # Un hilo o una mención de los que el watcher ha visto: su principal, o algo dentro.
    visto = db.fetch_one(
        "select 1 as hay from slack_messages "
        "where channel_id = %s and (ts = %s or thread_ts = %s) limit 1",
        (channel_id, clave_ts, clave_ts),
    )
    if visto is None:
        return False
    seguimiento_canal.resolver_a_mano(tipo, channel_id, clave_ts, corte, por)
    return True


def _aplicar_linea(
    accion: str, linea: acciones_linea.Linea, person: dict | None, por: str | None, corte: str
) -> str | None:
    """El efecto en la base de una acción del menú. Devuelve la conversación que quedó
    marcada como contestada (o "" si ninguna), y None si no se hizo nada."""
    if accion == acciones_linea.RESPONDIDO:
        return linea.conversacion if _marcar_respondido(linea, por, corte) else None
    if person is None:
        return None
    if accion == acciones_linea.CONTACTADO:
        # Lo que hace el botón de una tarjeta. Y si la línea es de una conversación,
        # además se da por contestada: las fuentes del seguimiento no miran si la
        # persona está contactada, solo si la conversación sigue esperando, y sin esto
        # la línea volvería mañana después de decir "ya está".
        _apply_action(accion, person)
        if acciones_linea.es_respondible(linea.conversacion) and _marcar_respondido(
            linea, por, corte
        ):
            return linea.conversacion
        return ""
    if accion == acciones_linea.NO_CALIFICA:
        # Un descarte con motivo (0052): para todo lo que mira el estado es un descartado
        # más, y aparte queda dicho por qué, para poder contarlo.
        db.execute(
            "update prospects set state = 'descartado', descarte_motivo = 'no_califica', "
            "updated_at = now() where id = %s",
            (person["id"],),
        )
        return ""
    # "Discard": exactamente lo que hace el botón de una tarjeta.
    _apply_action(accion, person)
    return ""


def _cerrar_linea(channel: str, ts: str, block_id: str, accion: str, user: dict) -> None:
    """Apunta que esa línea de ese mensaje ya está atendida. La primera vez gana: un
    clic posterior, con la misma acción o con otra (alguien con el mensaje sin
    refrescar), no cambia la nota ni a quién se le atribuye. Lo que hizo ese segundo
    clic queda en el ledger, como todos."""
    user_id = user.get("id") if isinstance(user.get("id"), str) else None
    usuario = user.get("username") if isinstance(user.get("username"), str) else None
    db.execute(
        """
        insert into resumen_lineas_cerradas
               (channel_id, message_ts, block_id, accion, usuario_id, usuario)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (channel_id, message_ts, block_id) do nothing
        """,
        (channel, ts, block_id, accion, user_id, usuario),
    )


def _linea_cerrada(bloque: dict, cierre: dict) -> dict:
    """El bloque de una línea ya atendida: sin menú, con la nota debajo. El texto de la
    línea es el que ya estaba publicado; la nota se escribe aquí, con la acción y el
    usuario que hay apuntados en la base, nunca con algo que venga en la petición."""
    texto = bloque.get("text") if isinstance(bloque.get("text"), dict) else {}
    # Una línea es una sola línea: lo que haya detrás es una nota anterior.
    original = str(texto.get("text") or "").split("\n", 1)[0]
    quien = _mention({"id": cierre["usuario_id"], "username": cierre["usuario"]})
    nota = f"↳ _{NOTAS_LINEA[cierre['accion']]} · by {quien}_"
    return {
        "type": "section",
        "block_id": bloque["block_id"],
        "text": {
            "type": "mrkdwn",
            "text": original[: SECCION_CHARS - len(nota) - 1] + "\n" + nota,
        },
    }


def _repintar_lineas(channel: str, message: dict) -> None:
    """Repinta el mensaje con TODAS sus líneas atendidas hasta ahora, y nada más: los
    bloques que no son una línea cerrada vuelven a Slack como estaban.

    Bajo un candado por mensaje: dos clics casi a la vez en líneas distintas llegan cada
    uno con su foto del mensaje, y sin esto el último en escribir le devolvería el menú a
    la línea del otro. Con él, quien repinta segundo ya ve las dos cerradas."""
    ts = message.get("ts")
    bloques = message.get("blocks")
    if not isinstance(ts, str) or not isinstance(bloques, list):
        return
    try:
        with db.transaction() as cur:
            cur.execute(
                "select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{channel}:{ts}",)
            )
            cur.execute(
                "select block_id, accion, usuario_id, usuario from resumen_lineas_cerradas "
                "where channel_id = %s and message_ts = %s",
                (channel, ts),
            )
            cierres = {fila["block_id"]: fila for fila in cur.fetchall()}
            nuevos = [
                _linea_cerrada(b, cierres[b["block_id"]])
                if isinstance(b, dict) and b.get("block_id") in cierres
                else b
                for b in bloques
            ]
            slack_writer.update_card(channel, ts, nuevos, TEXTO_REPINTADO)
    except Exception as exc:  # noqa: BLE001 - el estado ya cambió, no se pierde por el repintado
        logger.warning("acciones: no se pudo repintar la línea: %s", type(exc).__name__)


def _handle_linea(payload: dict, action: dict, channel: str) -> None:
    """Un clic en el menú de una línea del resumen.

    Antes de tocar nada: el valor y el `block_id` tienen que tener la forma de los
    nuestros y decir lo mismo (la acción sobre una persona, sobre la ficha de esa línea;
    "Already replied", sobre la conversación de esa línea), y la ficha y la conversación
    tienen que existir. Cualquier otra cosa es un 200 sin efectos, como un `action_id`
    desconocido.

    Un menú viejo no resucita a nadie: "Contacted" sobre alguien que ya está descartado
    (desde el panel, desde su tarjeta, desde otro resumen) no cambia nada, y la línea se
    repinta diciéndolo."""
    leido = acciones_linea.leer_valor(_valor_de_linea(action))
    linea = acciones_linea.leer_block_id(action.get("block_id"))
    if leido is None or linea is None:
        return
    accion, objetivo = leido
    esperado = linea.conversacion if accion == acciones_linea.RESPONDIDO else linea.prospect_id
    if objetivo != esperado:
        return

    person = None
    if linea.prospect_id:
        person = db.fetch_one("select * from prospects where id = %s", (linea.prospect_id,))
        if person is None:
            return

    user = payload.get("user") or {}
    if not isinstance(user, dict):
        user = {}
    user_id = user.get("id") if isinstance(user.get("id"), str) else None
    message = payload.get("message")
    repintable = isinstance(message, dict) and isinstance(message.get("ts"), str)

    if (
        accion == acciones_linea.CONTACTADO
        and person is not None
        and person["state"] == "descartado"
    ):
        logger.info("acciones: contactado ignorado, %s ya está descartado", linea.prospect_id)
        # Descartado por otro camino: si le quedaba algún aviso rojo abierto, ya no.
        rojos.cerrar_de_persona(linea.prospect_id, rojos.DESCARTADO)
        if repintable:
            _cerrar_linea(channel, message["ts"], action["block_id"], YA_DESCARTADO, user)
            _repintar_lineas(channel, message)
        return

    marcada = _aplicar_linea(accion, linea, person, user_id, _corte(message))
    if marcada is None:
        return

    registro = {
        "accion": accion,
        "usuario": user.get("username") or "desconocido",
        "usuario_id": user.get("id"),
        "origen": "resumen",
    }
    if marcada:
        registro["conversacion"] = marcada
    if (linea.conversacion or "").startswith("dm:") or _en_canal_privado(channel):
        # Sale de sus mensajes directos, o se pulsó dentro del canal privado: lo que
        # se cuente de este clic fuera de ahí (`rojos.historial`) no lo incluye.
        registro["privado"] = True
    ledger.record_action("boton_pulsado", registro, prospect_id=linea.prospect_id)
    logger.info("acciones: %s desde el resumen sobre %s", accion, action.get("block_id"))
    _cerrar_rojos(linea.prospect_id, accion, user)

    if not repintable:
        # Sin el mensaje no hay nada que repintar; lo hecho, hecho está.
        return
    cerradas = [action["block_id"]]
    if accion in (acciones_linea.NO_CALIFICA, acciones_linea.DESCARTAR):
        # Descartada, sobran todas sus líneas de este mensaje: una persona puede salir
        # dos veces (por su tarjeta y por una conversación que espera).
        bloques = message.get("blocks")
        for bloque in bloques if isinstance(bloques, list) else []:
            otra = acciones_linea.leer_block_id(
                bloque.get("block_id") if isinstance(bloque, dict) else None
            )
            if otra is not None and otra.prospect_id == linea.prospect_id:
                cerradas.append(bloque["block_id"])
    for cerrada in dict.fromkeys(cerradas):
        _cerrar_linea(channel, message["ts"], cerrada, accion, user)
    _repintar_lineas(channel, message)
    # -- resultado del contacto (0055, `delivery/resultado_contacto.py`) --
    if accion == acciones_linea.CONTACTADO:
        # El hilo que pregunta cómo fue, bajo este mismo mensaje. No lanza.
        resultado_contacto.tras_contactado(
            linea.prospect_id,
            channel,
            message,
            user,
            de_dms=(linea.conversacion or "").startswith("dm:"),
        )


def _handle(payload: dict, settings: Settings) -> None:
    # -- resultado del contacto (0055): el envío de la ventana de "Add a note". No trae
    # ni botón ni canal: el canal es el de la fila que nombra, y se comprueba igual.
    if resultado_contacto.es_nota_enviada(payload):
        resultado_contacto.guardar_nota(payload, lambda canal: _channel_allowed(canal, settings))
        return

    actions = payload.get("actions") or []
    if not actions:
        return
    action = actions[0]
    if not isinstance(action, dict):
        return
    action_id = action.get("action_id")

    channel = (payload.get("channel") or {}).get("id")
    if not _channel_allowed(channel, settings):
        logger.warning("acciones: canal no reconocido: %r", channel)
        return

    # -- resultado del contacto (0055): los botones del hilo que pregunta cómo fue.
    if isinstance(action_id, str) and action_id.startswith(resultado_contacto.PREFIJO):
        resultado_contacto.manejar_clic(payload, action, channel)
        return

    if action_id == acciones_linea.ACTION_ID:
        _handle_linea(payload, action, channel)
        return

    if action_id == recordatorios_rojos.ACTION_ID:
        # "Remind me later" en el recordatorio de un aviso rojo (0055): pospone sin
        # cerrar. Valida el aviso por su cuenta y no lanza.
        recordatorios_rojos.atender_boton(payload, action, channel)
        return

    if action_id not in NEW_STATE and action_id != "investigar_mas":
        # "ver_original" (botón de URL), "abrir_panel" (idem, Task 2) y
        # cualquier action_id desconocido. "investigar_mas" ya no se dibuja en
        # tarjetas nuevas (ver delivery/card.py y _investigar_mas_note más
        # arriba), pero se sigue aceptando: tarjetas viejas ya publicadas
        # todavía lo llevan.
        return

    try:
        prospect_id = str(uuid.UUID(str(action.get("value"))))
    except (TypeError, ValueError, AttributeError):
        return

    person = db.fetch_one("select * from prospects where id = %s", (prospect_id,))
    if person is None:
        return

    user = payload.get("user") or {}
    if not isinstance(user, dict):
        user = {}
    username = user.get("username") or "desconocido"

    note = _apply_action(action_id, person)

    registro = {"accion": action_id, "usuario": username, "usuario_id": user.get("id")}
    if _en_canal_privado(channel):
        # Pulsado dentro del canal privado de los mensajes directos: como en una línea.
        registro["privado"] = True
    ledger.record_action("boton_pulsado", registro, prospect_id=prospect_id)
    logger.info("acciones: %s sobre %s", action_id, prospect_id)
    _cerrar_rojos(prospect_id, action_id, user)

    note_text = f"{note} · by {_mention(user)}"
    message = payload.get("message")
    _repaint(
        channel,
        message if isinstance(message, dict) else None,
        note_text,
        block_id=action.get("block_id"),
        person=person,
    )
    # -- resultado del contacto (0055, `delivery/resultado_contacto.py`) --
    if action_id == "contactado":
        # El hilo que pregunta cómo fue, bajo esta misma tarjeta. No lanza.
        resultado_contacto.tras_contactado(prospect_id, channel, message, user)


@app.post("/slack/acciones")
async def acciones(request: Request) -> Response:
    settings = load_settings()
    body = await request.body()
    if not settings.slack_signing_secret or not slack_signature.verify(
        settings.slack_signing_secret,
        request.headers.get("X-Slack-Request-Timestamp", ""),
        request.headers.get("X-Slack-Signature", ""),
        body,
    ):
        return Response(status_code=401)

    payload = _parse_payload(body)
    if payload is None:
        return Response(status_code=400)

    await run_in_threadpool(_handle, payload, settings)
    return Response(status_code=200)


# ---------------------------------------------------------------------------------
# Contestar en el Founders Club desde el panel (0034).
#
# La cuarta puerta. La llave es el access token de la sesión de Supabase que el panel ya
# tiene en la cookie de quien mira: se cambia por su correo contra Supabase Auth, igual
# que `web/oauth_login.py` cambia correo y contraseña por una identidad. De ahí en
# adelante decide `chat_envio` (el permiso `puede_responder`) y `tools/respondedor`
# (interruptor, kill switch, tope, destino, texto).
#
# Por qué un token de sesión y no un secreto compartido entre panel y worker: con un
# secreto, el correo del autor tendría que venir en el cuerpo de la petición, y entonces
# la fila de auditoría diría lo que el llamante quisiera. Los mensajes salen con el
# nombre de Anthony; quién los escribió no puede ser un campo de formulario.
# ---------------------------------------------------------------------------------

# Un access token de Supabase es un JWT. No se valida su firma aquí (haría falta el
# secreto del proyecto, que el worker no tiene): se le pregunta a Supabase, que además
# así ve las sesiones ya cerradas. Esta forma solo descarta basura antes de salir a la red.
JWT_RE = re.compile(r"^[A-Za-z0-9._-]{20,4096}$")
# Una persona delante de una caja de texto esperando: más que esto, mejor "try again".
SUPABASE_TIMEOUT = 10.0


def _token_de_sesion(valor: str | None) -> str | None:
    """El token de `Authorization: Bearer <jwt>`, o None si no tiene esa forma."""
    if not valor:
        return None
    esquema, _, resto = valor.partition(" ")
    token = resto.strip()
    if esquema.lower() != "bearer" or not JWT_RE.match(token):
        return None
    return token


def _correo_de_sesion(settings: Settings, token: str) -> str | None:
    """El correo que Supabase Auth confirma para ese access token, o None.

    Es la misma comprobación que hace el panel con `supabase.auth.getUser()`, hecha aquí
    porque la de allí no prueba nada: lo que llega es una petición HTTP. Un token
    caducado, revocado o inventado devuelve None y la petición muere con 401.

    Nunca se registra el token, ni entero ni en trozos: es la sesión de una persona.
    """
    if not settings.supabase_url or not settings.supabase_publishable_key:
        logger.error("chat: falta SUPABASE_URL o SUPABASE_PUBLISHABLE_KEY")
        return None
    try:
        respuesta = httpx.get(
            f"{settings.supabase_url}/auth/v1/user",
            headers={
                "apikey": settings.supabase_publishable_key,
                "Authorization": f"Bearer {token}",
            },
            timeout=SUPABASE_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        logger.error("chat: Supabase Auth no responde: %s", type(exc).__name__)
        return None
    if respuesta.status_code != 200:
        # 401/403 es un token que no vale; cualquier otra cosa, un problema de Supabase.
        # Para quien llama son lo mismo (no se le deja pasar) y el cuerpo no se registra.
        if respuesta.status_code not in (400, 401, 403):
            logger.error("chat: Supabase Auth devolvió %s", respuesta.status_code)
        return None
    try:
        datos = respuesta.json()
    except ValueError:
        logger.error("chat: Supabase Auth devolvió algo que no es JSON")
        return None
    correo = datos.get("email") if isinstance(datos, dict) else None
    if not isinstance(correo, str) or "@" not in correo:
        return None
    return correo.strip().lower()


def _texto_o_none(valor: object) -> str | None:
    return valor.strip() or None if isinstance(valor, str) else None


@app.post("/panel/chat/enviar")
async def panel_chat_enviar(request: Request) -> Response:
    """Manda un mensaje al Founders Club como Anthony, de parte de quien trae la sesión.

    Un rechazo del envío (interruptor apagado, sin permiso, destino no vigilado, tope)
    NO es un error de la petición: devuelve 200 con `ok: false` y un texto en inglés que
    el panel enseña tal cual. El 401 y el 400 se reservan para lo que no se pudo ni
    evaluar, para que el panel no confunda "no se pudo mandar" con "se cayó algo".
    """
    settings = load_settings()
    token = _token_de_sesion(request.headers.get("Authorization"))
    if token is None:
        return JSONResponse(
            {"ok": False, "error": "Sign in again to send messages."}, status_code=401
        )
    correo = await run_in_threadpool(_correo_de_sesion, settings, token)
    if correo is None:
        return JSONResponse(
            {"ok": False, "error": "Your session expired. Sign in again."}, status_code=401
        )

    try:
        cuerpo = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return JSONResponse({"ok": False, "error": "Malformed request."}, status_code=400)
    if not isinstance(cuerpo, dict):
        return JSONResponse({"ok": False, "error": "Malformed request."}, status_code=400)

    destino = cuerpo.get("destino")
    texto = cuerpo.get("texto")
    if not isinstance(destino, str) or not isinstance(texto, str):
        return JSONResponse({"ok": False, "error": "Malformed request."}, status_code=400)

    # El correo va del token, no del cuerpo: un `autor_email` en la petición se ignora.
    resultado = await run_in_threadpool(
        chat_envio.enviar_desde_panel,
        correo,
        destino,
        texto,
        _texto_o_none(cuerpo.get("thread_ts")),
    )
    return JSONResponse(resultado, status_code=200)
