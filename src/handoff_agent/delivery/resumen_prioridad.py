"""El resumen del día: lo que sigue pendiente, lo más urgente arriba (migración 0039).

Un solo mensaje al día en el canal de tarjetas de Handoff, con el bot de Handoff (nunca
en el Founders Club), a partir de `resumen_prioridad_hora` en `zona_horaria`. Los avisos
inmediatos dicen "acaba de pasar esto"; este dice "esto es lo que tienes abierto ahora
mismo, y por dónde empezar". Va agrupado por los tres niveles de `prioridad.py`, con un
tope de líneas por nivel (`resumen_prioridad_max_por_nivel`) y un enlace en cada línea.

Qué entra, y por qué eso es "pendiente de verdad"
-------------------------------------------------

- **Personas con tarjeta de research o con un "they asked"** de los últimos
  `resumen_prioridad_dias` que nadie ha marcado todavía: en cuanto alguien pulsa
  "Contacted" o "Discard" (en la tarjeta o en el panel) la persona deja de salir. Una
  persona es una línea aunque tenga las dos cosas, y solo cuenta la tarjeta de su
  último dossier: si se la volvió a investigar y ya no da para tarjeta, no sale. (Si
  se la volvió a investigar y sigue dando, su versión nueva queda cubierta por la
  tarjeta que ya tenía: ver `deliver._cubrir_con`.) Tampoco sale quien solo tiene
  vacantes publicadas (`bands.va_al_reporte`): eso va al reporte semanal.
- **Lo que espera respuesta suya**: los casos del seguimiento (`seguimiento.casos`),
  que ya comprueba en vivo contra Slack que no contestó.
- **Presentaciones sin saludar** de las últimas 48 horas, comprobadas también en vivo:
  si ya escribió en ese hilo o reaccionó a la presentación, no sale.
- **La credencial del lector caducada**, mientras siga caducada.

Cada línea lleva su menú (0052)
-------------------------------

Cada persona va en su propio bloque con un menú a la derecha (`acciones_linea.py`):
"Contacted", "Already replied" (solo si la línea es una conversación que espera respuesta
suya), "Not qualified" y "Discard". El clic lo atiende `web/app.py`, que repinta solo esa
línea. Lo que cada acción quita de aquí mañana:

- "Not qualified" y "Discard" dejan a la persona `descartado`, y eso la saca de todas las
  fuentes de arriba.
- "Contacted" la saca de las personas con tarjeta o "they asked" y de las presentaciones.
  A los casos del seguimiento les da igual que esté contactada (una conversación que
  espera sigue esperando), así que en la línea de una conversación "Contacted" la marca
  además como contestada, igual que "Already replied".
- "Already replied" marca la conversación (`seguimiento.py` deja de traerla) hasta que la
  otra persona vuelva a escribir. La marca cubre hasta el momento en que se publicó el
  resumen, no hasta el clic: lo que llegara entre medias sigue contando.

Sin menú se quedan la credencial, las presentaciones y lo que no quepa en los 50 bloques
de Slack.

Qué no entra: los miembros nuevos (no hay forma de saber si ya les dio la bienvenida, y
ante la duda no se recuerda; el correo diario ya los lista) y el "What's new".

Por qué absorbe el resumen de seguimiento ("FOLLOW-UPS")
-------------------------------------------------------

Ya había un resumen diario, el de las conversaciones que se enfrían. Dos resúmenes al
día serían un mensaje más, y lo que AG pidió es organizarse mejor, no leer más. Así que
mientras este esté encendido (`resumen_prioridad_activo`), el otro no se publica
(`ingest/loop.py` elige uno de los dos) y sus casos salen aquí, cada uno en su nivel,
con las mismas líneas y marcados como avisados con la misma función (`seguimiento._marcar`).
Apagado, vuelve el de siempre, sin tocar nada más. El día del cambio no hay dos: si
"FOLLOW-UPS" ya salió hoy, este espera a mañana.

Dos cosas que pueden salir de aquí (0051)
----------------------------------------

- Con `canal_introducciones` configurado, las presentaciones sin saludar no van en este
  mensaje: tienen su propio resumen (`resumen_saludos.py`) en ese canal. Con la clave
  vacía siguen aquí, como siempre.
- Con `canal_dms` configurado, las líneas que salen de sus mensajes directos (los casos
  del seguimiento que no son de canal) van en un segundo mensaje, con la misma forma, en
  ese canal privado y solo ahí: si no se puede publicar en él, no salen en ningún otro
  sitio y vuelven mañana. El tope por nivel sigue contando las dos partes juntas, y la
  reserva del día es una sola.

Sin duplicar y sin insistir
---------------------------

- **Se reserva antes de publicar** (`resumenes_prioridad`, una fila por día): dos
  workers, o un reintento, chocan con la clave primaria y solo uno publica.
- **Sin nada pendiente no se publica**, y el día queda cerrado (`vacio`): si a las diez
  llega una tarjeta, ya tuvo su aviso inmediato; un resumen de una línea diez minutos
  después sería decir lo mismo dos veces. Sale mañana si sigue sin tocar.
- **Si Slack falla** se reintenta en la pasada siguiente, hasta `MAX_INTENTOS`; si el
  worker muere a medias, ese día no hay resumen, que es mejor que dos.
- Respeta el kill switch y el tope mensual, como el resto de la entrega.

Nada de esto lanza: el bucle no puede caerse por un resumen. Y nada de esto escribe ni
lee nada nuevo en el Founders Club: las comprobaciones en vivo usan los métodos de
lectura que el seguimiento ya usaba.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db, db_config, guards, ledger
from ..config import load_settings
from . import (
    acciones_linea,
    alerta_card,
    aviso_lector,
    bands,
    cierre_dia_rojos,
    destinos,
    enlace_app,
    prioridad,
    recordatorios_rojos,
    seguimiento,
    seguimiento_canal,
    slack_writer,
)
from .card import (
    BAND_LABELS,
    COMPANY_CHARS,
    NAME_CHARS,
    NUM_CHARS,
    _escape_and_cap,
    _is_safe_link,
    _safe_number,
)

logger = logging.getLogger(__name__)

ACCION_PUBLICADO = "resumen_prioridad_publicado"
ACCION_FALLIDO = "resumen_prioridad_fallido"
ACCION_PARADA = "resumen_prioridad_parada"

CABECERA = "🧭 *DAILY BRIEF · what to handle first*"
PIE = acciones_linea.PIE
# La parte de los mensajes directos, cuando va aparte en su canal privado (0051).
CABECERA_DMS = "🧭 *DAILY BRIEF · your direct messages*"
PIE_DMS = "Only in this private channel. A conversation drops off once you answer it."

# Valores por omisión, los mismos que la migración 0039 deja en config.
HORA = 8
MAX_POR_NIVEL = 5
DIAS = 7
# Cuántas veces se intenta publicar el resumen de un día si Slack falla.
MAX_INTENTOS = 3
# Una presentación se saluda en caliente: pasados dos días ya no se recuerda.
PRESENTACION_HORAS = 48
# El tope de Slack es de 3000 caracteres por bloque `section`: un nivel con muchas
# líneas largas se reparte en varios bloques.
BLOQUE_CHARS = 2900
# Un enlace más largo que esto no es un enlace de Slack ni del panel: no se pinta.
ENLACE_CHARS = 500

# Con quién no hay nada pendiente: ya se habló con ella, o se decidió que no.
ESTADOS_ATENDIDOS = ("contactado", "cliente", "descartado")

# El orden dentro de un mismo nivel: primero quien espera una respuesta suya, luego
# quien pidió algo, luego lo demás. Un tipo que no esté aquí va al final.
PESOS = {
    prioridad.CREDENCIAL: 0,
    prioridad.RESPONDER: 1,
    prioridad.PIDIERON: 2,
    prioridad.MENCION: 3,
    prioridad.HILO: 4,
    prioridad.SIN_FICHA: 5,
    prioridad.RESEARCH: 6,
    prioridad.PRESENTACION: 7,
    prioridad.SIN_RESPUESTA: 8,
    prioridad.SIN_CONVERSACION: 9,
}


@dataclass(frozen=True)
class Item:
    """Una línea candidata del resumen. `pintar` la escribe: se llama solo para las que
    caben, porque algunas le piden su enlace a Slack."""

    nivel: str
    tipo: str
    # Desempate dentro del mismo nivel y tipo: el menor va primero.
    desempate: float
    pintar: Callable[[], str] = field(compare=False)
    # Solo los casos del seguimiento: hay que marcarlos como avisados al publicar.
    caso: seguimiento.Caso | None = field(default=None, compare=False)
    # Lo que se puede hacer con esta línea desde Slack (0052). None = solo texto.
    menu: acciones_linea.Menu | None = field(default=None, compare=False)
    # La línea sale de sus mensajes directos sin ser un caso del seguimiento (un aviso
    # rojo `de_dms` que agotó sus recordatorios): solo puede ir al canal privado.
    privado: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class Grupo:
    nivel: str
    lineas: tuple[str, ...]
    # Cuántos había en total en este nivel; los que no caben se cuentan, no se pintan.
    total: int
    items: tuple[Item, ...] = ()


def _zona() -> ZoneInfo:
    return ZoneInfo(db_config.value("zona_horaria", "America/New_York"))


def activo() -> bool:
    """El interruptor de Settings. Encendido, este resumen sustituye al de seguimiento."""
    return db_config.value("resumen_prioridad_activo", True) is True


def _enlace(url: str | None, texto: str) -> str | None:
    if not url or len(url) > ENLACE_CHARS or not _is_safe_link(url):
        return None
    return f"<{url}|{texto}>"


def _enlace_panel(ruta: str, texto: str) -> str | None:
    panel_url = load_settings().panel_url
    return _enlace(f"{panel_url}{ruta}", texto) if panel_url else None


# ---------------------------------------------------------------------------------
# Personas con tarjeta o con un "they asked" que nadie ha marcado
# ---------------------------------------------------------------------------------

_SQL_TARJETAS = """
select distinct on (d.prospect_id)
       d.prospect_id::text as prospect_id, d.band, d.channel_id, d.message_ts, d.created_at,
       p.full_name, p.slack_user_id, p.company_name, p.company_name_override,
       dz.content -> 'encaje_handoff' -> 'puntuacion' as puntuacion,
       dz.content -> 'encaje_handoff' as encaje
  from deliveries d
  join prospects p on p.id = d.prospect_id
  join dossiers dz on dz.prospect_id = d.prospect_id and dz.version = d.dossier_version
 where d.kind = 'slack'
   and d.band in ('alta', 'media')
   -- Una reserva sin `message_ts` es una tarjeta que no llegó a salir (o que no se
   -- pudo anotar): no hay nada que enlazar.
   and d.message_ts is not null
   and d.created_at >= %(desde)s
   and p.state::text <> all(%(atendidos)s::text[])
   and not coalesce(p.sin_tarjeta, false)
   -- Solo la tarjeta del último dossier: si se la volvió a investigar y ahora no da
   -- para tarjeta, la vieja ya no dice la verdad.
   and d.dossier_version = (select max(x.version) from dossiers x
                             where x.prospect_id = d.prospect_id)
 order by d.prospect_id, d.created_at desc
"""

_SQL_PIDIERON = """
select distinct on (p.id)
       p.id::text as prospect_id, ms.tipo, ms.confianza, ms.alerta_channel_id, ms.alerta_ts,
       ms.alerta_at,
       p.full_name, p.slack_user_id, p.company_name, p.company_name_override
  from message_signals ms
  join slack_messages sm on sm.channel_id = ms.channel_id and sm.ts = ms.ts
  -- Con ficha: sin ella no hay botón con el que decir "ya está", y una línea que no se
  -- puede quitar no es un pendiente, es ruido. El research de quien escribe se encola
  -- solo, así que la ficha llega enseguida.
  join prospects p on p.slack_user_id = sm.user_id
 where ms.detectada
   and ms.alerta_estado = 'publicada'
   and ms.alerta_at >= %(desde)s
   and p.state::text <> all(%(atendidos)s::text[])
   and not coalesce(p.sin_tarjeta, false)
 order by p.id,
          case ms.confianza when 'alta' then 0 when 'media' then 1 else 2 end,
          ms.alerta_at desc
"""


def _linea_persona(fila: dict, ahora: datetime) -> str:
    """`• *Nombre* — Empresa · they asked: support · high signal, fit 3/3 · 2 days ago ·
    Open card · Open in panel`. El nombre y la empresa salen de un perfil ajeno: se
    escapan y se recortan como en las tarjetas."""
    nombre = _escape_and_cap(fila.get("full_name") or fila.get("slack_user_id"), NAME_CHARS)
    empresa = _escape_and_cap(
        fila.get("company_name_override") or fila.get("company_name"), COMPANY_CHARS
    )
    partes = [f"*{nombre}*" + (f" — {empresa}" if empresa else "")]
    if fila.get("pidio"):
        partes.append(f"they asked: {alerta_card.tipo_label(fila['pidio'])}")
    if fila.get("band"):
        nota = _safe_number(fila.get("puntuacion"), NUM_CHARS)
        etiqueta = BAND_LABELS.get(fila["band"], "").lower()
        partes.append(f"{etiqueta} signal" + (f", fit {nota}/3" if nota else ""))
    partes.append(seguimiento._plural(max(0, (ahora - fila["cuando"]).days)))
    canal, ts = fila.get("aviso") or (None, None)
    if canal and ts:
        # El enlace real al aviso en el Slack de Handoff: lo pide el bot, es una lectura.
        try:
            tarjeta = _enlace(slack_writer.card_permalink(canal, ts), "Open card")
        except Exception:
            logger.exception("resumen: sin enlace a la tarjeta de %s", fila["prospect_id"])
            tarjeta = None
        if tarjeta:
            partes.append(tarjeta)
    panel = _enlace_panel(f"/personas/{fila['prospect_id']}", "Open in panel")
    if panel:
        partes.append(panel)
    return "• " + " · ".join(partes)


def _personas(ahora: datetime) -> list[Item]:
    parametros = {
        "desde": ahora - timedelta(days=db_config.value("resumen_prioridad_dias", DIAS)),
        "atendidos": list(ESTADOS_ATENDIDOS),
    }
    por_persona: dict[str, dict] = {}
    for fila in db.fetch_all(_SQL_TARJETAS, parametros):
        if bands.va_al_reporte({"encaje_handoff": fila["encaje"]}, fila["slack_user_id"]):
            # Su única prueba son vacantes publicadas: desde 0040 eso no es una tarjeta
            # sino una línea del reporte semanal (`reporte_contratando.py`). Las que ya
            # tenían tarjeta de antes tampoco siguen aquí como pendientes: no se puede
            # salir en el reporte y además como "act now".
            continue
        por_persona[fila["prospect_id"]] = {
            **fila,
            "cuando": fila["created_at"],
            "aviso": (fila["channel_id"], fila["message_ts"]),
            "niveles": [prioridad.nivel(prioridad.RESEARCH, banda=fila["band"])],
            "tipo": prioridad.RESEARCH,
        }
    for fila in db.fetch_all(_SQL_PIDIERON, parametros):
        nivel = prioridad.nivel(prioridad.PIDIERON, confianza=fila["confianza"])
        previa = por_persona.get(fila["prospect_id"])
        if previa is None:
            por_persona[fila["prospect_id"]] = {
                **fila,
                "cuando": fila["alerta_at"],
                "aviso": (fila["alerta_channel_id"], fila["alerta_ts"]),
                "niveles": [nivel],
                "tipo": prioridad.PIDIERON,
                "pidio": fila["tipo"],
            }
        else:
            # Una persona, una línea: con tarjeta y además pidió algo. Manda lo que más
            # corre, y el enlace sigue siendo el de su tarjeta, que es la que trae los
            # botones.
            previa["niveles"].append(nivel)
            previa["tipo"] = prioridad.PIDIERON
            previa["pidio"] = fila["tipo"]
            previa["cuando"] = max(previa["cuando"], fila["alerta_at"])
    return [
        Item(
            nivel=prioridad.mas_urgente(fila["niveles"]) or prioridad.FYI,
            tipo=fila["tipo"],
            # Lo más reciente primero: es lo que todavía está caliente.
            desempate=-fila["cuando"].timestamp(),
            pintar=lambda fila=fila: _linea_persona(fila, ahora),
            # Nadie la ha marcado todavía: caben las tres acciones sobre la persona.
            menu=acciones_linea.menu(fila["prospect_id"]),
        )
        for fila in por_persona.values()
    ]


# ---------------------------------------------------------------------------------
# Lo que espera respuesta suya: los casos del seguimiento
# ---------------------------------------------------------------------------------


def _seguimientos(ahora: datetime, reader) -> list[Item]:
    """Los mismos casos que traería "FOLLOW-UPS", cada uno con su nivel. Con el
    seguimiento apagado en Settings no hay ninguno, igual que no habría resumen."""
    if not db_config.value("seguimiento_activo", True):
        return []
    return [
        Item(
            nivel=seguimiento.nivel_de(caso),
            tipo=caso.tipo,
            # `casos` ya los trae en su orden: los que más llevan esperando, primero.
            desempate=float(posicion),
            pintar=lambda caso=caso: seguimiento.linea(caso),
            caso=caso,
            menu=seguimiento.menu_de(caso),
        )
        for posicion, caso in enumerate(seguimiento.casos(ahora, reader=reader))
    ]


# ---------------------------------------------------------------------------------
# Presentaciones sin saludar
# ---------------------------------------------------------------------------------

_SQL_PRESENTACIONES = """
select e.channel_id, e.ts, e.slack_user_id, p.id::text as prospect_id,
       p.full_name, p.company_name, p.company_name_override
  from eventos_canal e
  left join prospects p on p.slack_user_id = e.slack_user_id
 where e.tipo = 'presentacion'
   -- Solo de las que ya se avisó: el resumen recuerda, no anuncia.
   and e.estado = 'publicada'
   and e.aviso_ts is not null
   and e.slack_user_id is not null
   and e.ts::numeric >= %(desde)s
   and (p.id is null or (p.state::text <> all(%(atendidos)s::text[])
                         and not coalesce(p.sin_tarjeta, false)))
 order by e.ts::numeric desc
 limit %(limite)s
"""


def _linea_presentacion(fila: dict, nombre: str, enlace: str | None, ahora: datetime) -> str:
    empresa = _escape_and_cap(
        fila.get("company_name_override") or fila.get("company_name"), COMPANY_CHARS
    )
    horas = seguimiento._horas_desde_ts(fila["ts"], ahora)
    partes = [
        f"*{_escape_and_cap(nombre, NAME_CHARS)}*" + (f" — {empresa}" if empresa else ""),
        f"introduced themselves {seguimiento._hace_horas(horas)}, no hello from you yet",
    ]
    decir_hola = _enlace(enlace, "Say hi in Slack")
    if decir_hola:
        # Con el enlace de la app detrás, para el teléfono (0041).
        partes.append(enlace_app.con_app(decir_hola, enlace_app.de_mensaje(enlace)))
    return "• " + " · ".join(partes)


def _presentaciones(ahora: datetime, reader, tope: int) -> list[Item]:
    """Quien se presentó hace poco y todavía no tiene un saludo suyo.

    Lo que sale de la base son candidatos, como en `seguimiento_canal.py`: la base va
    por detrás de Slack y las reacciones no se guardan. Cada uno se comprueba en vivo
    con `seguimiento_canal.contestado` -- escribió en el hilo de la presentación, o
    reaccionó a ella -- y solo sale si Slack dice claramente que no. Sin lector, o ante
    cualquier duda, no sale ninguno."""
    if reader is None or tope <= 0:
        return []
    filas = db.fetch_all(
        _SQL_PRESENTACIONES,
        {
            "desde": ahora.timestamp() - PRESENTACION_HORAS * 3600,
            "atendidos": list(ESTADOS_ATENDIDOS),
            # Algunos ya estarán saludados: se mira el doble de lo que cabe, no todo.
            "limite": tope * 2,
        },
    )
    if not filas:
        return []
    owner_id = reader.owner_id()
    items: list[Item] = []
    for fila in filas:
        if len(items) >= tope:
            break
        pendiente = seguimiento_canal.Pendiente(
            tipo=seguimiento_canal.HILO,
            channel_id=fila["channel_id"],
            clave_ts=fila["ts"],
            ts=fila["ts"],
            en_hilo=False,
            slack_user_id=fila["slack_user_id"],
        )
        try:
            if seguimiento_canal.contestado(reader, owner_id, pendiente) is not False:
                continue
            nombre = (fila.get("full_name") or "").strip() or seguimiento_canal.nombre_de(
                reader, fila["slack_user_id"]
            )
            if not nombre:
                # Un recordatorio con un código de usuario por nombre es ruido.
                continue
            linea = _linea_presentacion(
                fila, nombre, seguimiento_canal.enlace(reader, pendiente), ahora
            )
        except Exception:
            # Ante la duda, no recordar; y que una falle no se lleva a las demás.
            logger.exception("resumen: no se pudo comprobar una presentación")
            continue
        items.append(
            Item(
                nivel=prioridad.nivel(prioridad.PRESENTACION),
                tipo=prioridad.PRESENTACION,
                desempate=-float(fila["ts"]),
                pintar=lambda linea=linea: linea,
            )
        )
    return items


# ---------------------------------------------------------------------------------
# La credencial del lector
# ---------------------------------------------------------------------------------


def _credencial() -> list[Item]:
    """Si el último sondeo falló porque Slack rechazó la credencial, eso va lo primero:
    mientras siga así el agente no ve nada. Se lee el latido que el worker ya deja en
    cada sondeo (`estado_lector.py`); un fallo pasajero de Slack no cuenta."""
    estado = db_config.value("lector_estado", {})
    if estado.get("ok") is not False or estado.get("error") != "SlackAuthFailed":
        return []
    return [
        Item(
            nivel=prioridad.nivel(prioridad.CREDENCIAL),
            tipo=prioridad.CREDENCIAL,
            desempate=0.0,
            pintar=lambda: "• " + aviso_lector._texto(),
        )
    ]


# ---------------------------------------------------------------------------------
# Juntarlo, ordenarlo y pintarlo
# ---------------------------------------------------------------------------------


def pendientes(now: datetime | None = None, reader=None) -> list[Item]:
    """Todo lo pendiente, de lo más urgente a lo menos. Cada fuente va por separado: si
    una falla (Slack no contesta, una consulta rota), el resumen sale con las demás."""
    ahora = now or datetime.now(UTC)
    tope = max(0, int(db_config.value("resumen_prioridad_max_por_nivel", MAX_POR_NIVEL)))
    fuentes: tuple[tuple[str, Callable[[], list[Item]]], ...] = (
        ("credencial", _credencial),
        ("personas", lambda: _personas(ahora)),
        ("seguimiento", lambda: _seguimientos(ahora, reader)),
        # Con canal de introducciones (0051) tienen su resumen aparte, en ese canal.
        (
            "presentaciones",
            lambda: [] if destinos.introducciones() else _presentaciones(ahora, reader, tope),
        ),
    )
    items: list[Item] = []
    for nombre, fuente in fuentes:
        try:
            items += fuente()
        except Exception:
            logger.exception("resumen: la fuente %s falló; sale sin ella", nombre)
    items = _marcar_rojos(items, ahora)
    return sorted(
        items,
        key=lambda i: (prioridad.orden(i.nivel), PESOS.get(i.tipo, len(PESOS)), i.desempate),
    )


# Lo que lleva delante la línea de alguien con un aviso rojo al que ya no le queda
# ningún recordatorio (0055): el agente dejó de insistir, y aquí sigue a la vista.
MARCA_ROJO_ABIERTO = "🔴 _red, still open_"


def _persona_de(item: Item) -> str | None:
    """La ficha de una línea: la de su caso, o la que lleva su menú."""
    if item.caso is not None and item.caso.prospect_id:
        return str(item.caso.prospect_id)
    leida = acciones_linea.leer_block_id(item.menu.block_id) if item.menu else None
    return leida.prospect_id if leida else None


def _con_marca_roja(linea: str) -> str:
    if not linea.startswith("• "):
        return linea
    return f"• {MARCA_ROJO_ABIERTO} · {linea[2:]}"


def _linea_roja(aviso: dict, ahora: datetime) -> str:
    """La línea de un aviso rojo abierto que el resumen no traía por ninguna otra
    fuente, con la misma forma que en el cierre del día (nombre, tipo, cuánto lleva y el
    enlace al aviso; nada del texto de ningún mensaje)."""
    return _con_marca_roja(
        cierre_dia_rojos.linea({**aviso, "clase": cierre_dia_rojos.ABIERTO}, ahora)
    )


def _marcar_rojos(items: list[Item], ahora: datetime | None = None) -> list[Item]:
    """Marca "red, still open" las líneas de quien tiene un aviso rojo abierto que ya
    agotó sus recordatorios (`recordatorios_rojos.filas_sin_atender`; con los
    recordatorios apagados no hay ninguno y esto no cambia nada), y AÑADE una línea por
    cada persona así que el resumen no traía: las fuentes de siempre dejan fuera a quien
    ya está `contactado` o es `cliente`, que es justo quien vuelve en un reaviso, y el
    último recordatorio promete que el aviso sigue aquí.

    Un aviso de canal marca (o añade) líneas que no salen de sus mensajes directos; uno
    de sus mensajes directos, solo las que sí (`es_de_dms`), que con canal privado van
    aparte: que alguien le escribió por privado no se insinúa en el canal principal. Y
    sin canal privado un aviso así no llega aquí (`filas_sin_atender` solo trae los que
    viven en él). A lo que ya había solo le añade texto fijo: ni cambia su nivel, ni su
    orden, ni puede costar el resumen."""
    try:
        momento = ahora or datetime.now(UTC)
        avisos = recordatorios_rojos.filas_sin_atender(momento)
        if not avisos:
            return items
        publicas = {a["prospect_id"] for a in avisos if not a["de_dms"]}
        privadas = {a["prospect_id"] for a in avisos if a["de_dms"]}
        marcados = []
        vistas: set[tuple[str, bool]] = set()
        for item in items:
            persona = _persona_de(item)
            privado = es_de_dms(item)
            if persona and persona in (privadas if privado else publicas):
                item = replace(item, pintar=lambda pintar=item.pintar: _con_marca_roja(pintar()))
                vistas.add((persona, privado))
            marcados.append(item)
        for aviso in avisos:
            clave = (aviso["prospect_id"], bool(aviso["de_dms"]))
            if clave in vistas:
                continue
            vistas.add(clave)
            marcados.append(
                Item(
                    nivel=prioridad.AHORA,
                    tipo=aviso["tipo"],
                    # Lo que más lleva abierto, primero.
                    desempate=aviso["publicado_at"].timestamp(),
                    pintar=lambda aviso=aviso: _linea_roja(aviso, momento),
                    menu=acciones_linea.menu(aviso["prospect_id"]),
                    privado=bool(aviso["de_dms"]),
                )
            )
        return marcados
    except Exception:
        logger.exception("resumen: no se pudo marcar lo rojo sin atender; sale sin marca")
        return items


def agrupar(items: list[Item], tope: int) -> list[Grupo]:
    """Los grupos del resumen, uno por nivel con algo dentro, en orden de urgencia. Solo
    se pintan las `tope` primeras líneas de cada uno; una línea que no se puede pintar
    (o que no cabría en un bloque) se cae sola y no arrastra a las demás."""
    grupos: list[Grupo] = []
    for nivel in prioridad.NIVELES:
        del_nivel = [i for i in items if i.nivel == nivel]
        lineas: list[str] = []
        mostrados: list[Item] = []
        for item in del_nivel[: max(0, tope)]:
            try:
                linea = item.pintar()
            except Exception:
                logger.exception("resumen: no se pudo pintar una línea de %s", item.tipo)
                continue
            if not linea or len(linea) > BLOQUE_CHARS:
                continue
            lineas.append(linea)
            mostrados.append(item)
        if lineas:
            grupos.append(Grupo(nivel, tuple(lineas), len(del_nivel), tuple(mostrados)))
    return grupos


def _secciones(titulo: str, lineas: list[str]) -> list[dict]:
    """Un nivel en uno o más bloques `section`, sin pasar del tope de Slack en ninguno."""
    bloques: list[dict] = []
    actual = titulo
    for linea in lineas:
        if len(actual) + 1 + len(linea) > BLOQUE_CHARS:
            bloques.append({"type": "section", "text": {"type": "mrkdwn", "text": actual}})
            actual = linea
        else:
            actual += "\n" + linea
    bloques.append({"type": "section", "text": {"type": "mrkdwn", "text": actual}})
    return bloques


def bloques(grupos: list[Grupo]) -> list[dict]:
    """Los bloques de Slack: la cabecera, un nivel detrás de otro y un pie que dice cómo
    se vacía la lista. Cada línea con menú va en su propio bloque (0052); el reparto, y
    que nunca se pase de los topes de Slack, es cosa de `acciones_linea.repartir`."""
    por_nivel: list[acciones_linea.Grupo] = []
    for grupo in grupos:
        titulo = (
            f"{prioridad.marca(grupo.nivel)} — {prioridad.EXPLICACION[grupo.nivel]} ({grupo.total})"
        )
        # `items` va en paralelo con `lineas`; un grupo montado sin ellos sale sin menús.
        menus = [item.menu for item in grupo.items] + [None] * len(grupo.lineas)
        lineas: list[tuple[str, acciones_linea.Menu | None]] = list(
            zip(grupo.lineas, menus, strict=False)
        )
        resto = grupo.total - len(lineas)
        if resto > 0:
            lineas.append((f"_+{resto} more not shown_", None))
        por_nivel.append((titulo, lineas))
    salida = [{"type": "section", "text": {"type": "mrkdwn", "text": CABECERA}}]
    # La cabecera y el pie son los dos bloques que no entran en el reparto.
    salida += acciones_linea.repartir(por_nivel, fijos=2)
    pie = PIE
    panel = _enlace_panel("/", "Open the panel")
    if panel:
        pie += f" {panel} to see everything."
    salida.append({"type": "context", "elements": [{"type": "mrkdwn", "text": pie}]})
    return salida


def resumen_texto(grupos: list[Grupo]) -> str:
    """El texto de la notificación del móvil: cuántos de cada nivel, nunca quién."""
    nombres = {prioridad.AHORA: "act now", prioridad.HOY: "today", prioridad.FYI: "FYI"}
    return "Daily brief: " + " · ".join(f"{g.total} {nombres[g.nivel]}" for g in grupos)


# ---------------------------------------------------------------------------------
# Publicarlo: una vez al día, reservando antes
# ---------------------------------------------------------------------------------


def _registrar(action: str, payload: dict) -> None:
    try:
        ledger.record_action(action, payload)
    except Exception:
        logger.exception("resumen: no se pudo registrar %s en el ledger", action)


def _parada(exc: Exception, ahora: datetime) -> None:
    """Una parada del sistema se anota una vez al día, no en cada pasada del bucle."""
    logger.warning("resumen del día detenido: %s", exc)
    inicio = ahora.astimezone(_zona()).replace(hour=0, minute=0, second=0, microsecond=0)
    ya = db.fetch_one(
        "select 1 as hay from agent_actions where action = %s and created_at >= %s limit 1",
        (ACCION_PARADA, inicio),
    )
    if ya is None:
        _registrar(ACCION_PARADA, {"motivo": f"{type(exc).__name__}: {exc}"})


def _decidido(dia: date) -> bool:
    """Si el día ya no admite otro intento: salió, se cerró vacío, está saliendo ahora
    mismo, o falló demasiadas veces."""
    fila = db.fetch_one("select estado, intentos from resumenes_prioridad where dia = %s", (dia,))
    if fila is None:
        return False
    return fila["estado"] != "fallido" or fila["intentos"] >= MAX_INTENTOS


def _cerrar_vacio(dia: date) -> None:
    db.execute(
        "insert into resumenes_prioridad (dia, estado, intentos) values (%s, 'vacio', 0) "
        "on conflict (dia) do nothing",
        (dia,),
    )


def _reservar(dia: date) -> bool:
    """Se queda el día ANTES de publicar. Una sola sentencia: si otro worker ya lo
    tiene, o ya salió, no devuelve fila y aquí no se publica nada. Solo un día
    `fallido` con intentos de sobra se puede volver a reservar."""
    return (
        db.fetch_one(
            """
            insert into resumenes_prioridad (dia, estado, intentos) values (%(dia)s, 'reservado', 1)
            on conflict (dia) do update
                set estado = 'reservado',
                    intentos = resumenes_prioridad.intentos + 1,
                    actualizado_at = now()
              where resumenes_prioridad.estado = 'fallido'
                and resumenes_prioridad.intentos < %(tope)s
            returning dia
            """,
            {"dia": dia, "tope": MAX_INTENTOS},
        )
        is not None
    )


# ---------------------------------------------------------------------------------
# La parte de los mensajes directos, en su canal privado (0051)
# ---------------------------------------------------------------------------------


def es_de_dms(item: Item) -> bool:
    """Si la línea sale de sus mensajes directos: un caso del seguimiento que no es de
    canal (le contestaron, no le contestan, alguien sin ficha le escribió, o marcó
    contactado y no hay conversación). Las menciones y los hilos son de canales."""
    return item.privado or (item.caso is not None and item.caso.canal is None)


def _repartir(grupos: list[Grupo], items: list[Item]) -> tuple[list[Grupo], list[Grupo]]:
    """(lo que va al canal principal, lo que va al canal privado). Sin `canal_dms` todo
    es del principal. Se reparte lo que `agrupar` ya eligió, así que el tope por nivel
    cuenta las dos partes juntas; el total de cada parte es el suyo, para su "+N more"."""
    if destinos.dms() is None:
        return grupos, []

    def parte(privada: bool) -> list[Grupo]:
        salida = []
        for grupo in grupos:
            pares = [
                (linea, item)
                for linea, item in zip(grupo.lineas, grupo.items, strict=True)
                if es_de_dms(item) == privada
            ]
            if pares:
                total = sum(1 for i in items if i.nivel == grupo.nivel and es_de_dms(i) == privada)
                lineas, suyos = zip(*pares, strict=True)
                salida.append(replace(grupo, lineas=lineas, total=total, items=suyos))
        return salida

    return parte(False), parte(True)


def bloques_dms(grupos: list[Grupo]) -> list[dict]:
    """Los bloques de la parte privada: los mismos que pinta `bloques`, con su propia
    cabecera (el primer bloque) y su propio pie (lo que `bloques` deje de contexto al
    final se quita, tenga la forma que tenga)."""
    cuerpo = bloques(grupos)[1:]
    while cuerpo and cuerpo[-1].get("type") == "context":
        cuerpo.pop()
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": CABECERA_DMS}},
        *cuerpo,
        {"type": "context", "elements": [{"type": "mrkdwn", "text": PIE_DMS}]},
    ]


def _publicar_dms(dia: date, privados: list[Grupo]) -> int:
    """Publica la parte privada en `canal_dms` y solo ahí: si ese canal no admite el
    mensaje, el escritor no lo manda a ningún otro sitio. Devuelve cuántas líneas
    salieron; 0 si no había o si no se pudo. Nunca lanza: los casos que no salieron
    quedan sin marcar y vuelven mañana."""
    if not privados:
        return 0
    cuentas = _cuentas(privados)
    try:
        canal, ts = slack_writer.post_card(
            bloques_dms(privados),
            resumen_texto(privados).replace("Daily brief:", "Daily brief, direct messages:", 1),
            **destinos.hacia(destinos.dms(), privado=True),
        )
    except Exception as exc:
        logger.exception("resumen del día: no se pudo publicar la parte de mensajes directos")
        _registrar(
            ACCION_FALLIDO,
            {"dia": str(dia), "parte": "dms", "motivo": f"{type(exc).__name__}: {exc}"},
        )
        return 0
    try:
        db.execute(
            "update resumenes_prioridad set ahora = ahora + %s, hoy = hoy + %s, fyi = fyi + %s, "
            "dms_channel_id = %s, dms_message_ts = %s, actualizado_at = now() where dia = %s",
            (
                cuentas[prioridad.AHORA],
                cuentas[prioridad.HOY],
                cuentas[prioridad.FYI],
                canal,
                ts,
                dia,
            ),
        )
    except Exception:
        logger.exception("resumen del día: parte de DMs publicada (ts=%s) pero sin anotar", ts)
    _registrar(
        ACCION_PUBLICADO, {"dia": str(dia), "parte": "dms", **cuentas, "canal": canal, "ts": ts}
    )
    seguimiento._marcar([i.caso for g in privados for i in g.items if i.caso is not None])
    return sum(cuentas.values())


def _solo_dms(dia: date, privados: list[Grupo]) -> int:
    """Un día en que lo único pendiente son mensajes directos: la misma reserva, y el
    día queda `publicado` o `fallido` (para reintentar) según saliera o no."""
    if not _reservar(dia):
        return 0
    lineas = _publicar_dms(dia, privados)
    try:
        db.execute(
            "update resumenes_prioridad set estado = %s, actualizado_at = now() "
            "where dia = %s and estado = 'reservado'",
            ("publicado" if lineas else "fallido", dia),
        )
    except Exception:
        # Se queda `reservado`: hoy ya no sale. Peor sería arriesgar un duplicado.
        logger.exception("resumen del día: no se pudo cerrar la reserva de %s", dia)
    return lineas


def _cuentas(grupos: list[Grupo]) -> dict[str, int]:
    return {
        nivel: sum(len(g.lineas) for g in grupos if g.nivel == nivel) for nivel in prioridad.NIVELES
    }


def _publicar(now: datetime | None, reader) -> int:
    ahora = now or datetime.now(UTC)
    if not activo():
        return 0
    local = ahora.astimezone(_zona())
    if local.hour < db_config.value("resumen_prioridad_hora", HORA):
        return 0
    dia = local.date()
    if _decidido(dia):
        return 0
    if seguimiento._ya_hoy(ahora):
        # El día en que se enciende: si "FOLLOW-UPS" ya salió hoy, este sería el segundo
        # resumen del día. Empieza mañana.
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        _parada(exc, ahora)
        return 0

    settings = load_settings()
    if not (settings.handoff_bot_token and settings.handoff_channel_id):
        # Sin bot o sin canal no hay dónde publicar; el día no se gasta.
        logger.info("resumen del día sin configurar (faltan HANDOFF_SLACK_*), se omite")
        return 0

    tope = max(0, int(db_config.value("resumen_prioridad_max_por_nivel", MAX_POR_NIVEL)))
    items = pendientes(ahora, reader)
    # Con `canal_dms` (0051), lo que sale de sus mensajes directos va aparte.
    grupos, privados = _repartir(agrupar(items, tope), items)
    if privados and not grupos:
        return _solo_dms(dia, privados)
    if not grupos:
        _cerrar_vacio(dia)
        return 0
    if not _reservar(dia):
        return 0

    cuentas = _cuentas(grupos)
    try:
        canal, ts = slack_writer.post_card(bloques(grupos), resumen_texto(grupos))
    except Exception as exc:
        logger.exception("resumen del día: no se pudo publicar")
        try:
            db.execute(
                "update resumenes_prioridad set estado = 'fallido', actualizado_at = now() "
                "where dia = %s and estado = 'reservado'",
                (dia,),
            )
        except Exception:
            # Se queda `reservado`: hoy ya no sale. Peor sería arriesgar un duplicado.
            logger.exception("resumen del día: no se pudo liberar la reserva de %s", dia)
        _registrar(ACCION_FALLIDO, {"dia": str(dia), "motivo": f"{type(exc).__name__}: {exc}"})
        return 0

    try:
        db.execute(
            "update resumenes_prioridad set estado = 'publicado', ahora = %s, hoy = %s, "
            "fyi = %s, channel_id = %s, message_ts = %s, actualizado_at = now() where dia = %s",
            (
                cuentas[prioridad.AHORA],
                cuentas[prioridad.HOY],
                cuentas[prioridad.FYI],
                canal,
                ts,
                dia,
            ),
        )
    except Exception:
        # Ya salió a Slack: la fila se queda `reservado` y sigue bloqueando un segundo
        # resumen, que es lo que importa.
        logger.exception("resumen del día: publicado (ts=%s) pero no se pudo anotar", ts)
    _registrar(ACCION_PUBLICADO, {"dia": str(dia), **cuentas, "canal": canal, "ts": ts})
    # Los casos del seguimiento que salieron quedan avisados exactamente igual que si
    # hubieran salido en "FOLLOW-UPS": la misma función, las mismas marcas.
    seguimiento._marcar([i.caso for g in grupos for i in g.items if i.caso is not None])
    return sum(cuentas.values()) + _publicar_dms(dia, privados)


def publicar(now: datetime | None = None, reader=None) -> int:
    """Publica el resumen de hoy si toca. Devuelve cuántas líneas salieron. `reader` (el
    lector del Founders Club) solo se usa para leer: sin él salen las personas y los
    mensajes directos, pero no los hilos, las menciones ni las presentaciones. Nunca
    lanza: un resumen no puede tumbar el bucle."""
    try:
        return _publicar(now, reader)
    except Exception:
        logger.exception("resumen del día: fallo inesperado; se reintenta en la pasada siguiente")
        return 0
