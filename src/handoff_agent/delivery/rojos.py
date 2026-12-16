"""El registro de los avisos rojos (ACT NOW) y lo común a su seguimiento (0055).

Un aviso rojo salía, etiquetaba a AG y ahí se acababa. Desde 0055 cada aviso rojo SOBRE
UNA PERSONA deja una fila en `avisos_rojos` al publicarse, y esa fila se cierra cuando
alguien pulsa un botón ("Contacted", "Already replied", "Not qualified", "Discard") o
cuando el sistema ve que ya contestó. Sobre ese registro trabajan los recordatorios, el
escalado, el cierre del día, el marcador semanal y el resultado de cada contacto, cada
uno en su módulo y detrás de su interruptor. Aquí vive solo lo que comparten:

- **Registrar** (`registrar`): lo llama quien publica, justo después de publicar, con el
  nivel con el que pintó el aviso. Solo apunta lo rojo, y solo lo que tiene ficha (sin
  ficha no hay botón que lo cierre). Una fila por mensaje y persona: la alerta de un
  hilo y el aviso de conversaciones juntan a varias personas en un mensaje, y cada una
  se atiende por separado. Y una sola fila ABIERTA por persona y tipo: si se vuelve a
  avisar de lo mismo, la fila que ya había se muda al mensaje nuevo.
- **Cerrar** (`cerrar_de_persona`, `cerrar_de_mensaje`, `barrer`): los botones
  (`web/app.py`), la comprobación en vivo de hilos y menciones (`seguimiento.py`,
  `recordatorios_rojos.py`) y una pasada barata del bucle que mira lo que nadie avisa
  -- la persona fue descartada o marcada contactada por otro camino, él le escribió por
  mensaje directo o le contestó en el club, o el aviso lleva demasiados días.
- **Leer** (`abiertos`, `obtener`, `de_mensaje`, `historial`, `origenes`).
- **Los ajustes** (`ajuste`, `activo`, `calendario`), **el horario** (`en_horario`,
  `proxima_apertura`, `apertura_siguiente`, `tras_horas_de_trabajo`) y **el reloj de una
  pasada** (`plazo`).
- **Dónde se publica lo que cuelga de un aviso** (`hilo_de`, `publicar_en_hilo`,
  `repartir`), con la regla de privacidad dentro.
- **Las reservas** de las columnas compartidas (`reservar_recordatorio` y compañía), para
  que dos workers nunca manden el mismo recordatorio.

Dos reglas que este módulo impone y que nadie que lo use puede saltarse:

1. **Nunca se escribe en el Founders Club.** Aquí no hay cliente de Slack: lo único que
   publica es `slack_writer`, con sus comprobaciones.
2. **Lo que sale de los mensajes directos de AG es privado.** Un aviso `de_dms` solo
   admite seguimiento en el hilo de su propio mensaje y solo si ese mensaje vive en el
   canal privado (`destinos.dms()`); y solo puede listarse en un mensaje publicado en
   ese canal (`repartir`). Sin canal privado configurado, lo suyo no se recuerda ni se
   lista en ningún sitio: nunca cae al canal principal. Aquí no se guarda ni se lee
   texto de ningún mensaje.

Nada de lo que ESCRIBE aquí puede costar un aviso ni tumbar el bucle: `registrar`,
`cerrar_*`, `barrer` y las reservas no lanzan nunca (ante un fallo, anotan en el log y
contestan "no se hizo"). Las LECTURAS sí lanzan si la base falla: quien las usa es una
pasada que ya va dentro de su propia guarda.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import db, db_config
from . import destinos, prioridad, slack_writer

logger = logging.getLogger(__name__)

# Los estados de una fila de `avisos_rojos`.
ABIERTO = "abierto"
ATENDIDO = "atendido"
CADUCADO = "caducado"

# Qué cerró un aviso. Los cuatro botones llevan los mismos valores que
# `acciones_linea.py` y que los `action_id` de las tarjetas (un test lo vigila).
CONTACTADO = "contactado"
RESPONDIDO = "respondido"
NO_CALIFICA = "no_califica"
DESCARTAR = "descartar"
# Lo que el sistema ve por su cuenta.
RESPUESTA_DETECTADA = "respuesta_detectada"
DESCARTADO = "descartado"
CADUCO = "caducado"
MOTIVOS_DE_BOTON = (CONTACTADO, RESPONDIDO, NO_CALIFICA, DESCARTAR)
# Con estos el aviso queda `atendido`: alguien hizo algo con él. Con los otros dos
# (`descartado`, `caducado`) queda `caducado`: dejó de importar sin que nadie lo atendiera.
MOTIVOS_ATENDIDO = (*MOTIVOS_DE_BOTON, RESPUESTA_DETECTADA)
MOTIVOS = (*MOTIVOS_ATENDIDO, DESCARTADO, CADUCO)

# Los resultados de un contacto (`resultados_contacto.resultado`) y cómo se leen. En
# inglés, como todo lo que ve el equipo: son los textos de los botones.
LLAMADA_AGENDADA = "llamada_agendada"
ESPERANDO_RESPUESTA = "esperando_respuesta"
NO_ENCAJA = "no_encaja"
RESULTADOS = (LLAMADA_AGENDADA, ESPERANDO_RESPUESTA, NO_ENCAJA)
ETIQUETAS_RESULTADO = {
    LLAMADA_AGENDADA: "Call booked",
    ESPERANDO_RESPUESTA: "Waiting on their reply",
    NO_ENCAJA: "Not a fit",
}
# El tope de `resultados_contacto.nota`, el mismo que su CHECK.
NOTA_CHARS = 500

# Los avisos que salen de los mensajes directos de AG.
TIPOS_DE_DMS = (prioridad.NO_LEIDO, prioridad.RESPONDER)

# Cuánto dura la reserva de un recordatorio que se está publicando. Pasado ese rato el
# worker que la tenía murió a medias, y el recordatorio se da por mandado: mejor uno de
# menos que el mismo dos veces.
RESERVA_MINUTOS = 10
# Cuántos fallos seguidos al publicar un recordatorio antes de darlo por mandado.
MAX_INTENTOS_RECORDATORIO = 3

# Cuánto puede durar, como mucho, una pasada del bucle de las que cuelgan de este
# registro (recordatorios, sugerencias, esperas). Con Slack o el modelo caídos cada
# intento tarda lo que el tiempo de espera de la red (30 segundos), y sin este tope una
# pasada con muchos avisos abiertos tendría parado el bucle entero -- la lectura del club
# y los avisos de siempre -- durante minutos. Lo que no cabe espera a la pasada siguiente.
SEGUNDOS_POR_PASADA = 20.0
# El reloj con el que se mide (aparte, para que un test pueda poner el suyo).
_reloj = time.monotonic

ZONA_POR_DEFECTO = "America/New_York"

# Todas las claves de 0055 (y la de 0059) con su valor por omisión: el mismo que siembra
# la migración
# (un test lo vigila). Es lo que contesta `ajuste` si la clave falta, tiene un valor de
# otro tipo o la base no responde.
DEFECTOS: dict[str, object] = {
    "rojos_registro_activo": True,
    "rojos_caducan_dias": 7,
    "rojos_recordatorios_activos": False,
    "rojos_recordatorios_minutos": [30, 120],
    "rojos_recordatorio_manana": True,
    "rojos_hora_inicio": 8,
    "rojos_hora_fin": 18,
    # 0059: qué días hay recordatorios (ISO, 1 es lunes). De lunes a viernes.
    "rojos_dias_laborables": [1, 2, 3, 4, 5],
    "rojos_posponer_minutos": 120,
    "rojos_escalar_horas": 4,
    "rojos_escalar_a": "",
    "rojos_escalar_sms": False,
    "resultado_activo": False,
    "resultado_espera_dias": 3,
    "rojos_sugerencia_activa": False,
    "rojos_reaviso_activo": False,
    "rojos_cierre_dia_activo": False,
    "rojos_cierre_dia_hora": 17,
    "rojos_marcador_activo": False,
    "rojos_marcador_dia": 1,
    "rojos_marcador_hora": 9,
}
# Lo que se contesta si la base FALLA, cuando no es el valor por omisión: sin poder leer
# un interruptor, está apagado. (Los demás interruptores ya nacen apagados.)
_SI_FALLA: dict[str, object] = {"rojos_registro_activo": False}

# Quién pulsó: un id de usuario de Slack. Más laxa que `prioridad.USUARIO_SLACK` a
# propósito, igual que la de `web/app.py`: aquí solo se apunta, no se etiqueta a nadie.
_QUIEN_PULSO = re.compile(r"^[UW][A-Z0-9]{2,}$")


# ---------------------------------------------------------------------------------
# Los ajustes
# ---------------------------------------------------------------------------------


def ajuste(clave: str):
    """El valor de una clave de 0055, o su valor seguro. Nunca lanza.

    `clave` tiene que ser una de `DEFECTOS` (si no, `KeyError`: es un error de quien
    programa, no de producción). Un valor de otro tipo en la tabla da el de por omisión
    (`db_config.value` ya lo avisa); si la base no contesta, un interruptor está apagado
    y un número vale lo de siempre."""
    defecto = DEFECTOS[clave]
    try:
        return db_config.value(clave, defecto)
    except Exception:
        logger.exception("rojos: no se pudo leer %s; se usa su valor seguro", clave)
        return _SI_FALLA.get(clave, defecto)


def activo(clave: str) -> bool:
    """Si un interruptor de 0055 está encendido. Solo `true` enciende."""
    return ajuste(clave) is True


def calendario() -> list[int]:
    """A los cuántos minutos de publicarse el aviso sale cada recordatorio
    (`rojos_recordatorios_minutos`), ordenado y sin repetidos. Si lo guardado no es una
    lista de enteros positivos, el de por omisión. El recordatorio de la mañana
    siguiente va aparte (`rojos_recordatorio_manana`) y es siempre el último."""
    valor = ajuste("rojos_recordatorios_minutos")
    validos = (
        isinstance(valor, list)
        and 1 <= len(valor) <= 6
        and all(isinstance(m, int) and not isinstance(m, bool) and m >= 1 for m in valor)
    )
    return sorted(set(valor if validos else DEFECTOS["rojos_recordatorios_minutos"]))


def persona_a_escalar() -> str | None:
    """El id (del Slack de Handoff) de la segunda persona a quien etiquetar
    (`rojos_escalar_a`), o None si está vacío o no tiene forma de id de usuario."""
    valor = ajuste("rojos_escalar_a")
    quien = valor.strip().upper() if isinstance(valor, str) else ""
    return quien if prioridad.USUARIO_SLACK.match(quien) else None


def plazo(segundos: float | None = None) -> Callable[[], bool]:
    """El reloj de una pasada: devuelve una función que dice si ya se agotó su tiempo
    (`SEGUNDOS_POR_PASADA` por omisión). Quien la usa la mira DESPUÉS de cada intento de
    publicar y, si ya venció, deja el resto para la pasada siguiente: así una pasada
    siempre hace al menos un intento y nunca retiene el bucle mucho más que su tope."""
    fin = _reloj() + (SEGUNDOS_POR_PASADA if segundos is None else segundos)
    return lambda: _reloj() >= fin


# ---------------------------------------------------------------------------------
# El horario
# ---------------------------------------------------------------------------------


def zona() -> ZoneInfo:
    """La zona de `zona_horaria`, la misma con la que el SMS y las alertas cuentan su
    día. Si falta, está mal escrita o la base no contesta, la de por omisión."""
    try:
        return ZoneInfo(db_config.value("zona_horaria", ZONA_POR_DEFECTO))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        logger.warning("rojos: zona_horaria no es una zona válida; se usa %s", ZONA_POR_DEFECTO)
    except Exception:
        logger.exception("rojos: no se pudo leer zona_horaria; se usa %s", ZONA_POR_DEFECTO)
    return ZoneInfo(ZONA_POR_DEFECTO)


def horario() -> tuple[int, int]:
    """(hora de inicio, hora de fin) del horario de trabajo, en `zona()`. La convención
    de `sms_hora_inicio`/`sms_hora_fin`: desde `inicio` incluida hasta `fin` sin incluir.
    Un horario que no se sostiene (fuera de 0-24, o que no deja ni una hora) es el de
    por omisión: un valor mal puesto no puede callar los recordatorios para siempre ni
    dejarlos sonar de madrugada."""
    inicio, fin = ajuste("rojos_hora_inicio"), ajuste("rojos_hora_fin")
    if not (0 <= inicio < fin <= 24):
        return DEFECTOS["rojos_hora_inicio"], DEFECTOS["rojos_hora_fin"]  # type: ignore[return-value]
    return inicio, fin


def dias_laborables() -> frozenset[int]:
    """Los días de la semana con horario de trabajo (`rojos_dias_laborables`, ISO: 1 es
    lunes y 7 domingo). Si lo guardado no es una lista de días que valga, de lunes a
    viernes: un valor mal puesto no puede callar los recordatorios para siempre."""
    valor = ajuste("rojos_dias_laborables")
    validos = (
        isinstance(valor, list)
        and 1 <= len(valor) <= 7
        and all(isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 7 for d in valor)
    )
    return frozenset(valor if validos else DEFECTOS["rojos_dias_laborables"])  # type: ignore[arg-type]


def en_horario(ahora: datetime | None = None) -> bool:
    """Si `ahora` cae dentro del horario de trabajo: un día laborable y entre sus horas.
    `ahora` lleva zona (por omisión, el momento actual)."""
    inicio, fin = horario()
    local = (ahora or datetime.now(UTC)).astimezone(zona())
    return local.isoweekday() in dias_laborables() and inicio <= local.hour < fin


def _siguiente_laborable(apertura: datetime, dias: frozenset[int]) -> datetime:
    """`apertura` (local, a la hora de inicio) o, si ese día no se trabaja, la misma
    hora del primer día que sí. Suma de calendario: con un cambio de hora por medio
    sigue siendo "a las `inicio`"."""
    for _ in range(7):
        if apertura.isoweekday() in dias:
            break
        apertura += timedelta(days=1)
    return apertura


def proxima_apertura(ahora: datetime | None = None) -> datetime:
    """Cuándo se puede mandar lo siguiente: `ahora` mismo si está en horario; si no, el
    próximo inicio de horario (hoy si aún no ha empezado, y si no el siguiente día
    laborable: lo del viernes por la noche, el lunes). En UTC."""
    momento = ahora or datetime.now(UTC)
    inicio, fin = horario()
    dias = dias_laborables()
    local = momento.astimezone(zona())
    hoy_se_trabaja = local.isoweekday() in dias
    if hoy_se_trabaja and inicio <= local.hour < fin:
        return momento.astimezone(UTC)
    apertura = local.replace(hour=inicio, minute=0, second=0, microsecond=0)
    if hoy_se_trabaja and local.hour >= fin:
        # Suma de calendario: con un cambio de hora por medio sigue siendo "mañana a
        # las `inicio`", no 24 horas después.
        apertura += timedelta(days=1)
    return _siguiente_laborable(apertura, dias).astimezone(UTC)


def apertura_siguiente(desde: datetime) -> datetime:
    """El inicio del horario del día laborable SIGUIENTE al de `desde` (en `zona()`):
    cuándo toca el recordatorio de "la mañana siguiente" de un aviso publicado en
    `desde`. En UTC."""
    inicio, _ = horario()
    local = desde.astimezone(zona())
    manana = local.replace(hour=inicio, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return _siguiente_laborable(manana, dias_laborables()).astimezone(UTC)


def tras_horas_de_trabajo(desde: datetime, horas: float) -> datetime:
    """El momento en que se cumplen `horas` de HORARIO DE TRABAJO contadas desde `desde`
    (o desde la siguiente apertura, si `desde` cae fuera de horas). Las horas de la
    noche y del fin de semana no cuentan: cuatro horas desde las cinco de la tarde, con
    horario de 8 a 18, se cumplen a las once de la mañana siguiente. En UTC."""
    _, fin = horario()
    momento = proxima_apertura(desde)
    quedan = timedelta(hours=horas)
    # Un tope de vueltas por si el horario fuera imposible: nunca un bucle sin fin.
    for _ in range(400):
        local = momento.astimezone(zona())
        cierre = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=fin)
        hueco = cierre.astimezone(UTC) - momento
        if quedan <= hueco:
            return momento + quedan
        if hueco > timedelta(0):
            quedan -= hueco
        momento = proxima_apertura(cierre.astimezone(UTC))
    return momento


# ---------------------------------------------------------------------------------
# Registrar
# ---------------------------------------------------------------------------------


def _uuid(valor: object) -> str | None:
    texto = str(valor) if valor else ""
    return texto or None


def registrar(
    canal: str,
    ts: str,
    tipo: str,
    prospect_id: object = None,
    *,
    nivel: str | None = prioridad.AHORA,
    de_dms: bool = False,
    reaviso: bool = False,
    ahora: datetime | None = None,
) -> str | None:
    """Apunta un aviso rojo recién publicado. Devuelve el id de su fila, o None si no se
    apuntó nada. **Nunca lanza**: quien publica lo llama después de publicar y un fallo
    aquí no puede costar el aviso ni lo que venga detrás.

    - `canal`, `ts`: lo que devolvió `slack_writer.post_card` (dónde quedó de verdad).
    - `tipo`: una constante de `prioridad.TIPOS`.
    - `prospect_id`: de quién habla. Un aviso que salió sin ficha NO se apunta: su
      tarjeta no lleva "Contacted" ni "Discard", así que nadie podría cerrarlo, y un
      aviso que no se puede cerrar no se recuerda.
    - `nivel`: el nivel con el que se pintó el aviso (lo que devolvió
      `prioridad.visible`). Solo se apunta si es `prioridad.AHORA`; con cualquier otro
      -- también None, las marcas apagadas -- no se hace nada. Así cada sitio que
      publica llama siempre y la regla de qué es rojo sigue en un solo sitio.
    - `de_dms`: el aviso sale de los mensajes directos de AG. Se da por cierto además si
      el tipo es de los de DM o si el mensaje quedó en el canal privado.
    - `reaviso`: es alguien ya contactado que vuelve (punto 10).

    Es idempotente por mensaje y persona: registrar dos veces lo mismo devuelve la misma
    fila y no cambia nada de ella (ni la reabre).

    Y hay una sola fila ABIERTA por persona y tipo: si esa persona ya tiene abierto un
    aviso del mismo tipo (el seguimiento vuelve a avisar de la misma conversación cada
    pocas horas), no nace otra fila: la que había se MUDA al mensaje nuevo, con sus
    recordatorios, su escalado y su `publicado_at` tal como estaban. Es la misma espera,
    y se sigue en el hilo del aviso más reciente."""
    try:
        if nivel != prioridad.AHORA or not activo("rojos_registro_activo"):
            return None
        if tipo not in prioridad.TIPOS or not canal or not ts:
            logger.warning("rojos: aviso sin registrar, datos que no valen (tipo=%r)", tipo)
            return None
        persona = _uuid(prospect_id)
        if persona is None:
            logger.info("rojos: aviso %s sin ficha; no se apunta, nadie podría cerrarlo", tipo)
            return None
        privado = bool(de_dms) or tipo in TIPOS_DE_DMS or _es_canal_dms(canal)
        mudada = db.fetch_one(
            """
            update avisos_rojos
               set channel_id = %(canal)s, message_ts = %(ts)s,
                   reaviso = reaviso or %(reaviso)s, actualizado_at = now()
             where id = (select id from avisos_rojos
                          where estado = 'abierto' and prospect_id = %(persona)s::uuid
                            and tipo = %(tipo)s and de_dms = %(privado)s
                          order by publicado_at, id limit 1)
               -- Si este mensaje ya tiene su fila para esa persona (abierta o no), es
               -- un registro repetido y no hay nada que mudar.
               and not exists (select 1 from avisos_rojos
                                where channel_id = %(canal)s and message_ts = %(ts)s
                                  and prospect_id = %(persona)s::uuid)
            returning id::text as id
            """,
            {
                "canal": canal,
                "ts": ts,
                "persona": persona,
                "tipo": tipo,
                "privado": privado,
                "reaviso": bool(reaviso),
            },
        )
        if mudada is not None:
            return mudada["id"]
        fila = db.fetch_one(
            """
            insert into avisos_rojos
                   (channel_id, message_ts, prospect_id, tipo, de_dms, reaviso, publicado_at,
                    persona_estado)
            values (%s, %s, %s, %s, %s, %s, %s,
                    (select state::text from prospects where id = %s::uuid))
            on conflict do nothing
            returning id::text as id
            """,
            (
                canal,
                ts,
                persona,
                tipo,
                privado,
                bool(reaviso),
                ahora or datetime.now(UTC),
                persona,
            ),
        )
        if fila is None:
            fila = db.fetch_one(
                "select id::text as id from avisos_rojos where channel_id = %s "
                "and message_ts = %s and prospect_id is not distinct from %s::uuid",
                (canal, ts, persona),
            )
        return fila["id"] if fila else None
    except Exception:
        logger.exception("rojos: no se pudo registrar el aviso %s/%s", canal, ts)
        return None


def _es_canal_dms(canal: str) -> bool:
    privado = destinos.dms()
    return privado is not None and canal.strip().upper() == privado


# ---------------------------------------------------------------------------------
# Cerrar
# ---------------------------------------------------------------------------------

_SQL_CERRAR = """
    update avisos_rojos
       set estado = %(estado)s, cierre_motivo = %(motivo)s, cerrado_at = %(ahora)s,
           cerrado_por = %(por)s, recordatorio_reservado_at = null, actualizado_at = now()
     where estado = 'abierto' and {donde}
    returning id::text as id
"""


def _cierre(motivo: str, por: object, ahora: datetime | None) -> dict:
    if motivo not in MOTIVOS:
        raise ValueError(f"motivo de cierre desconocido: {motivo!r}")
    quien = por.strip().upper() if isinstance(por, str) else ""
    return {
        "estado": ATENDIDO if motivo in MOTIVOS_ATENDIDO else CADUCADO,
        "motivo": motivo,
        "por": quien if _QUIEN_PULSO.match(quien) else None,
        "ahora": ahora or datetime.now(UTC),
    }


def cerrar_de_persona(
    prospect_id: object, motivo: str, por: str | None = None, ahora: datetime | None = None
) -> list[str]:
    """Cierra TODOS los avisos rojos abiertos de una persona, estén en el mensaje que
    estén. Devuelve los ids de los que cerró (vacío si no había ninguno). Nunca lanza.

    `motivo` es uno de `MOTIVOS`: con los de botón y `RESPUESTA_DETECTADA` quedan
    `atendido`; con `DESCARTADO` y `CADUCO`, `caducado`. `por` es el id de Slack (del
    Slack de Handoff) de quien pulsó, o None si fue el sistema; lo que no tenga forma de
    id se guarda como None. Lo ya cerrado no se toca: el primer cierre gana."""
    try:
        if not prospect_id:
            return []
        filas = db.fetch_all(
            _SQL_CERRAR.format(donde="prospect_id = %(persona)s::uuid"),
            {**_cierre(motivo, por, ahora), "persona": str(prospect_id)},
        )
        return [fila["id"] for fila in filas]
    except Exception:
        logger.exception("rojos: no se pudieron cerrar los avisos de %s", prospect_id)
        return []


def cerrar_de_mensaje(
    canal: str,
    ts: str,
    motivo: str,
    por: str | None = None,
    prospect_id: object = None,
    ahora: datetime | None = None,
) -> list[str]:
    """Cierra los avisos rojos abiertos de UN mensaje: todos, o solo el de
    `prospect_id` si se da (un mensaje con varias personas). Para cerrar UN aviso sin
    tocar los demás de esa persona (la comprobación en vivo de
    `recordatorios_rojos.py`). Lo demás, como `cerrar_de_persona`."""
    try:
        if not canal or not ts:
            return []
        filas = db.fetch_all(
            _SQL_CERRAR.format(
                donde="channel_id = %(canal)s and message_ts = %(ts)s "
                "and (%(persona)s::uuid is null or prospect_id = %(persona)s::uuid)"
            ),
            {
                **_cierre(motivo, por, ahora),
                "canal": canal,
                "ts": ts,
                "persona": _uuid(prospect_id),
            },
        )
        return [fila["id"] for fila in filas]
    except Exception:
        logger.exception("rojos: no se pudieron cerrar los avisos de %s/%s", canal, ts)
        return []


def barrer(ahora: datetime | None = None, dueno: str | None = None) -> int:
    """La pasada barata del bucle: cierra lo que nadie avisa de que se cerró. Devuelve
    cuántos avisos cerró. Nunca lanza, y no habla con Slack: son unos pocos `update`.

    1. **La persona fue descartada por otro camino** (el panel, Claude, otro resumen):
       `caducado` / `descartado`.
    2. **La persona fue marcada contactada (o cliente) por otro camino**, sin botón de
       Slack: `atendido` / `contactado`. Se sabe porque su estado ya no es el que tenía
       cuando salió el aviso (`persona_estado`, 0059); un lead caliente ya estaba
       `contactado` al salir el suyo, y ese no se cierra por esto.
    3. **Él le escribió por mensaje directo después del aviso** (`dm_rastro`, el rastro
       que deja `ingest/dms.py`: quién habló último y cuándo, nunca qué):
       `atendido` / `respuesta_detectada`. Vale para cualquier tipo de aviso. Y si el
       aviso ES de esa conversación (`de_dms`), también si reaccionó con un emoji o
       marcó "Already replied" sobre su último mensaje.
    4. **Él contestó en el club y el watcher ya lo guardó** (solo con `dueno`, su id en
       el Slack del club): hay un mensaje suyo posterior en el hilo del mensaje que
       causó el aviso (`_SQL_ORIGEN`) o, si era una mención suelta, en ese canal --
       la misma regla que `seguimiento_canal`. `atendido` / `respuesta_detectada`. Sin
       esto, lo ya contestado y guardado no lo veía nadie: `seguimiento.py` solo
       comprueba en vivo lo que la base todavía cree sin contestar.
    5. **Lleva abierto más de `rojos_caducan_dias`**: `caducado` / `caducado`.
    6. **Una reserva de recordatorio vieja** (el worker murió publicando): se da por
       mandado (`RESERVA_MINUTOS`). No cierra nada.

    Lo que contestó con una reacción, o en un hilo que el watcher no lee, lo cierra la
    comprobación en vivo contra Slack (`seguimiento.py`, y `recordatorios_rojos.py`
    justo antes de insistir)."""
    momento = ahora or datetime.now(UTC)
    try:
        if not activo("rojos_registro_activo"):
            return 0
        cerrados = _cerrar_contactados(momento) + _cerrar_contestados(momento, dueno)
        return cerrados + _barrer(momento)
    except Exception:
        logger.exception("rojos: la pasada de cierre falló; se reintenta en la siguiente")
        return 0


def _cerrar_contactados(momento: datetime) -> int:
    """La regla 2 de `barrer`. Va aparte y no lanza: una columna que faltara (0059 sin
    aplicar) no puede llevarse por delante el resto de la pasada."""
    try:
        return db.execute(
            """
            update avisos_rojos a
               set estado = 'atendido', cierre_motivo = 'contactado', cerrado_at = %s,
                   recordatorio_reservado_at = null, actualizado_at = now()
              from prospects p
             where a.estado = 'abierto' and p.id = a.prospect_id
               and p.state in ('contactado', 'cliente')
               and a.persona_estado is not null and a.persona_estado <> p.state::text
            """,
            (momento,),
        )
    except Exception:
        logger.exception("rojos: no se pudo cerrar lo marcado contactado por otro camino")
        return 0


# De qué mensaje del club salió cada aviso rojo abierto de canal, por los tres caminos
# que publican uno: la alerta de una señal (`message_signals`), la mención de un lead
# caliente (`eventos_canal`) y el aviso de un hilo o una mención que espera
# (`seguimiento_canal`, que no guarda dónde avisó: se llega por la persona). Solo ids y
# `ts`, nunca texto. `desde` es a partir de cuándo cuenta una respuesta suya: en los dos
# primeros, cualquier cosa posterior al mensaje; en el tercero además posterior al aviso
# (se avisó justo porque hasta entonces no había contestado). `suelta` dice que es una
# mención, donde también vale que escribiera después en el canal, fuera de un hilo.
_SQL_ORIGEN = """
    select a.id, ms.channel_id, ms.ts, 0::numeric as desde, false as suelta
      from avisos_rojos a
      join prospects p on p.id = a.prospect_id
      join message_signals ms
        on ms.alerta_channel_id = a.channel_id and ms.alerta_ts = a.message_ts
      join slack_messages sm
        on sm.channel_id = ms.channel_id and sm.ts = ms.ts and sm.user_id = p.slack_user_id
     where a.estado = 'abierto' and not a.de_dms and a.tipo = 'pidieron'
    union all
    select a.id, e.channel_id, e.ts, 0::numeric, true
      from avisos_rojos a
      join prospects p on p.id = a.prospect_id
      join eventos_canal e
        on e.aviso_channel_id = a.channel_id and e.aviso_ts = a.message_ts
       and e.tipo = 'mencion' and e.slack_user_id = p.slack_user_id
     where a.estado = 'abierto' and not a.de_dms and a.tipo = 'mencion'
    union all
    select a.id, sc.channel_id, sc.pendiente_ts,
           extract(epoch from a.publicado_at)::numeric, sc.tipo = 'mencion'
      from avisos_rojos a
      join prospects p on p.id = a.prospect_id
      join slack_messages pm on pm.user_id = p.slack_user_id
      join seguimiento_canal sc
        on sc.channel_id = pm.channel_id and sc.pendiente_ts = pm.ts
       and sc.avisado_at is not null
     where a.estado = 'abierto' and not a.de_dms and a.tipo in ('hilo', 'mencion')
"""


def _cerrar_contestados(momento: datetime, dueno: str | None) -> int:
    """La regla 4 de `barrer`. Va aparte y no lanza, como `_cerrar_contactados`."""
    quien = dueno.strip().upper() if isinstance(dueno, str) else ""
    if not _QUIEN_PULSO.match(quien):
        return 0
    try:
        return db.execute(
            f"""
            with origen as ({_SQL_ORIGEN})
            update avisos_rojos a
               set estado = 'atendido', cierre_motivo = 'respuesta_detectada',
                   cerrado_at = %(ahora)s, recordatorio_reservado_at = null,
                   actualizado_at = now()
              from origen o
              join slack_messages m on m.channel_id = o.channel_id and m.ts = o.ts
             where a.id = o.id and a.estado = 'abierto'
               and exists (
                   select 1 from slack_messages r
                    where r.channel_id = o.channel_id and r.user_id = %(dueno)s
                      and r.ts::numeric > greatest(o.ts::numeric, o.desde)
                      and (coalesce(r.thread_ts, r.ts) = coalesce(m.thread_ts, m.ts)
                           or (o.suelta
                               and (m.thread_ts is null or m.thread_ts = m.ts)
                               and (r.thread_ts is null or r.thread_ts = r.ts))))
            """,
            {"ahora": momento, "dueno": quien},
        )
    except Exception:
        logger.exception("rojos: no se pudo cerrar lo ya contestado en el club")
        return 0


def origenes(aviso_ids: Iterable[str]) -> dict[str, dict]:
    """De qué mensaje del club salió cada uno de esos avisos (los abiertos y de canal):
    `{id del aviso: {channel_id, ts, clave_ts, en_hilo, suelta}}`, con lo justo para
    preguntarle a Slack en vivo si ya se contestó (`seguimiento_canal.contestado`). Si
    un aviso tiene varios (un hilo re-avisado), el más reciente. Los que no tienen
    origen conocido (una tarjeta de research) no están. Lanza si la base falla."""
    ids = [str(i) for i in aviso_ids]
    if not ids:
        return {}
    filas = db.fetch_all(
        f"""
        select distinct on (o.id) o.id::text as id, o.channel_id, o.ts, o.suelta,
               coalesce(m.thread_ts, m.ts) as clave_ts,
               (m.thread_ts is not null and m.thread_ts <> m.ts) as en_hilo
          from ({_SQL_ORIGEN}) o
          join slack_messages m on m.channel_id = o.channel_id and m.ts = o.ts
         where o.id = any(%s::uuid[])
         order by o.id, o.ts::numeric desc
        """,
        (ids,),
    )
    return {fila["id"]: fila for fila in filas}


def _barrer(momento: datetime) -> int:
    """Las reglas de `barrer` que estaban desde 0055 (1, 3, 5 y 6). Lanza si la base
    falla: `barrer` lo recoge."""
    cerrados = db.execute(
        """
        update avisos_rojos a
           set estado = 'caducado', cierre_motivo = 'descartado', cerrado_at = %s,
               recordatorio_reservado_at = null, actualizado_at = now()
          from prospects p
         where a.estado = 'abierto' and p.id = a.prospect_id and p.state = 'descartado'
        """,
        (momento,),
    )
    cerrados += db.execute(
        """
        update avisos_rojos a
           set estado = 'atendido', cierre_motivo = 'respuesta_detectada',
               cerrado_at = %s, recordatorio_reservado_at = null, actualizado_at = now()
          from dm_rastro r
         where a.estado = 'abierto' and r.prospect_id = a.prospect_id
           and (
                (r.ultimo_de = 'dueno'
                 and to_timestamp(r.ultimo_ts::numeric) > a.publicado_at)
                or (a.de_dms and (
                    r.ultimo_de = 'dueno'
                    or r.respondido_con_emoji
                    or r.respondido_a_mano_hasta >= to_timestamp(r.ultimo_ts::numeric)))
           )
        """,
        (momento,),
    )
    cerrados += db.execute(
        """
        update avisos_rojos
           set estado = 'caducado', cierre_motivo = 'caducado', cerrado_at = %s,
               recordatorio_reservado_at = null, actualizado_at = now()
         where estado = 'abierto' and publicado_at < %s - make_interval(days => %s)
        """,
        (momento, momento, ajuste("rojos_caducan_dias")),
    )
    db.execute(
        """
        update avisos_rojos
           set recordatorios = recordatorios + 1,
               ultimo_recordatorio_at = recordatorio_reservado_at,
               recordatorio_reservado_at = null, recordatorio_intentos = 0,
               actualizado_at = now()
         where estado = 'abierto'
           and recordatorio_reservado_at < %s - make_interval(mins => %s)
        """,
        (momento, RESERVA_MINUTOS),
    )
    return cerrados


# ---------------------------------------------------------------------------------
# Leer
# ---------------------------------------------------------------------------------

# Cada fila de `avisos_rojos` con lo justo de su persona para poder nombrarla: sin texto
# de ningún mensaje. `id` y `prospect_id` salen como texto.
_SQL_LEER = """
    select a.id::text as id, a.channel_id, a.message_ts, a.prospect_id::text as prospect_id,
           a.tipo, a.de_dms, a.reaviso, a.publicado_at, a.estado, a.cierre_motivo,
           a.cerrado_at, a.cerrado_por, a.recordatorios, a.ultimo_recordatorio_at,
           a.ultimo_recordatorio_ts, a.pospuesto_hasta, a.recordatorio_reservado_at,
           a.recordatorio_intentos, a.escalado_at, a.sms_at, a.fin_de_dia,
           p.full_name, p.company_name, p.slack_user_id, p.state::text as persona_estado
      from avisos_rojos a
      left join prospects p on p.id = a.prospect_id
"""


def abiertos(
    *, prospect_id: object = None, de_dms: bool | None = None, limite: int = 200
) -> list[dict]:
    """Los avisos rojos que siguen abiertos, del más viejo al más nuevo. Con
    `prospect_id`, solo los de esa persona; con `de_dms`, solo los que salen (True) o no
    (False) de los mensajes directos. Lanza si la base falla.

    Cada fila trae las columnas de `avisos_rojos` (`id` y `prospect_id` como texto) y,
    de la persona, `full_name`, `company_name`, `slack_user_id` y `persona_estado`
    (nulos si el aviso no tiene ficha)."""
    return db.fetch_all(
        _SQL_LEER + " where a.estado = 'abierto' "
        "and (%(persona)s::uuid is null or a.prospect_id = %(persona)s::uuid) "
        "and (%(dms)s::boolean is null or a.de_dms = %(dms)s::boolean) "
        "order by a.publicado_at, a.id limit %(limite)s",
        {"persona": _uuid(prospect_id), "dms": de_dms, "limite": limite},
    )


def obtener(aviso_id: object) -> dict | None:
    """Una fila por su id, esté abierta o no, con la forma de `abiertos`. None si no
    existe o si `aviso_id` no es un uuid (viene del valor de un botón: nunca se confía).
    Lanza si la base falla."""
    try:
        limpio = str(uuid.UUID(str(aviso_id)))
    except (TypeError, ValueError, AttributeError):
        return None
    return db.fetch_one(_SQL_LEER + " where a.id = %s", (limpio,))


def de_mensaje(canal: str, ts: str) -> list[dict]:
    """Todas las filas de un mensaje (una por persona), abiertas o no, con la forma de
    `abiertos`. Lanza si la base falla."""
    return db.fetch_all(
        _SQL_LEER + " where a.channel_id = %s and a.message_ts = %s order by a.created_at, a.id",
        (canal, ts),
    )


def historial(prospect_id: object) -> dict:
    """Lo que se sabe del último contacto con una persona, para adjuntarlo cuando vuelve
    (punto 10). Siempre el mismo diccionario, con None en lo que no se sabe:

    - `contactado_at`: la última vez que alguien pulsó "Contacted" sobre ella (el ledger,
      que lo apunta siempre, o el hilo de resultado si es posterior);
    - `resultado`, `resultado_at`: el último resultado que se dijo (uno de `RESULTADOS`;
      su texto visible está en `ETIQUETAS_RESULTADO`).

    **Solo lo que no es privado.** Esto acaba en una tarjeta del canal principal (y en
    el prompt de su sugerencia), así que NO cuenta lo que salió de los mensajes directos
    de AG: ni los contactos `de_dms` de `resultados_contacto` (su resultado y su fecha
    solo constan en el canal privado), ni un "Contacted" pulsado sobre una línea de
    conversación por DM o dentro del canal privado (`conversacion = 'dm:…'` o
    `privado` en el ledger). Si lo único que hay es privado, aquí no hay historia, y
    quien pregunta sigue sus reglas de siempre.

    Lanza si la base falla."""
    vacio = {"contactado_at": None, "resultado": None, "resultado_at": None}
    persona = _uuid(prospect_id)
    if persona is None:
        return vacio
    fila = db.fetch_one(
        """
        select greatest(
                 (select max(created_at) from agent_actions
                   where prospect_id = %(p)s::uuid and action = 'boton_pulsado'
                     and payload->>'accion' = 'contactado'
                     and coalesce(payload->>'conversacion', '') not like 'dm:%%'
                     and coalesce(payload->>'privado', '') <> 'true'),
                 (select max(contactado_at) from resultados_contacto
                   where prospect_id = %(p)s::uuid and not de_dms)) as contactado_at,
               r.resultado, r.resultado_at
          from (select 1) uno
          left join lateral (
                select resultado, resultado_at from resultados_contacto
                 where prospect_id = %(p)s::uuid and resultado is not null and not de_dms
                 order by resultado_at desc nulls last limit 1) r on true
        """,
        {"p": persona},
    )
    return {**vacio, **(fila or {})}


# Qué "Contacted" (`x`, una fila de `resultados_contacto`) corresponde a un aviso rojo
# (`a`): el de esa persona, pulsado después de salir el aviso y antes de que saliera
# otro aviso suyo posterior al cierre de este (ese contacto ya es del aviso nuevo). Es
# lo que usan el marcador y el cierre del día, en vez de `aviso_rojo_id`, que solo
# guarda UN aviso: un "Contacted" cierra todos los avisos abiertos de la persona, y
# también cuenta para el que el sistema ya había cerrado al verle contestar.
SQL_CONTACTO_DEL_AVISO = """
    x.prospect_id = a.prospect_id
    and x.contactado_at >= a.publicado_at
    and not exists (
        select 1 from avisos_rojos b
         where b.prospect_id = a.prospect_id and b.id <> a.id
           and b.publicado_at > coalesce(a.cerrado_at, a.publicado_at)
           and b.publicado_at <= x.contactado_at)
"""
# Los cierres tras los que un "Contacted" sigue siendo el contacto de ese aviso: el
# botón mismo, y lo que el sistema o él dijeron antes ("ya contestó").
MOTIVOS_CON_CONTACTO = (CONTACTADO, RESPONDIDO, RESPUESTA_DETECTADA)


# ---------------------------------------------------------------------------------
# Dónde se publica lo que cuelga de un aviso
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Hilo:
    """Dónde va el seguimiento de un aviso: el canal de su mensaje y su `ts` como hilo.
    `privado` dice que es el canal de los mensajes directos."""

    canal: str
    thread_ts: str
    privado: bool


def hilo_de(aviso: dict) -> Hilo | None:
    """Dónde se publica el seguimiento de un aviso (una fila de `abiertos`/`obtener`):
    siempre el hilo de su propio mensaje, en su mismo canal. None = no se puede publicar
    en ningún sitio, y quien llama no publica.

    Un aviso `de_dms` solo tiene hilo si su mensaje vive en el canal privado que hay
    configurado AHORA (`destinos.dms()`): si se publicó cuando no había canal privado, o
    el canal cambió, lo suyo no se recuerda en ningún otro sitio. Si la base no deja
    saberlo, tampoco. Lanza solo si `aviso` no es una fila."""
    canal, ts = aviso["channel_id"], aviso["message_ts"]
    if not canal or not ts:
        return None
    if not aviso["de_dms"]:
        return Hilo(canal, ts, False)
    try:
        if _es_canal_dms(canal):
            return Hilo(canal, ts, True)
    except Exception:
        logger.exception("rojos: no se pudo comprobar el canal privado; no se publica")
    return None


def publicar_en_hilo(aviso: dict, bloques: list[dict], texto: str) -> str | None:
    """Publica en el hilo de un aviso (`hilo_de`) con `slack_writer.post_hilo` y devuelve
    el `ts` de lo publicado. None si ese aviso no admite seguimiento en ningún sitio
    (`hilo_de` dio None): no se publicó nada y no hay que reintentar.

    **Lanza** lo que lance el escritor (`SlackWriteRefused`, `DestinoNoDisponible`, un
    fallo de Slack): quien llama reservó antes de publicar y tiene que liberar. No
    comprueba el kill switch ni los interruptores: eso es de la pasada que llama."""
    hilo = hilo_de(aviso)
    if hilo is None:
        return None
    return slack_writer.post_hilo(hilo.canal, hilo.thread_ts, bloques, texto)


def repartir(avisos: Iterable[dict]) -> list[tuple[str | None, list[dict]]]:
    """Reparte unas filas por el canal donde se pueden LISTAR en un mensaje nuevo (el
    cierre del día): `[(None, las que no son de DMs), (canal privado, las de DMs)]`, sin
    las partes vacías. Cada parte se publica con
    `slack_writer.post_card(bloques, texto, **destinos.hacia(canal, privado=canal is not None))`.

    Las de DMs solo salen si hay canal privado configurado; si no, NO están en ninguna
    parte: nunca caen al canal principal. Sirve igual para filas de `resultados_contacto`
    (cualquier diccionario con `de_dms`). Lanza si la base falla."""
    filas = list(avisos)
    partes: list[tuple[str | None, list[dict]]] = [
        (None, [fila for fila in filas if not fila["de_dms"]])
    ]
    privadas = [fila for fila in filas if fila["de_dms"]]
    if privadas:
        canal = destinos.dms()
        if canal is None:
            logger.info(
                "rojos: %d aviso(s) de mensajes directos sin canal privado: no se listan",
                len(privadas),
            )
        else:
            partes.append((canal, privadas))
    return [(canal, parte) for canal, parte in partes if parte]


# ---------------------------------------------------------------------------------
# Las reservas de las columnas compartidas
# ---------------------------------------------------------------------------------


def reservar_recordatorio(aviso: dict, ahora: datetime | None = None) -> bool:
    """Reserva el siguiente recordatorio de un aviso ANTES de publicarlo. True = es
    tuyo, publícalo y luego `confirmar_recordatorio` o `liberar_recordatorio`. False =
    no lo publiques (otro worker lo tiene o ya lo mandó, el aviso se cerró, o la base
    falló). Nunca lanza.

    `aviso` es la fila que leíste (`abiertos`): la reserva solo entra si el aviso sigue
    abierto, nadie lo tiene reservado y su cuenta de `recordatorios` sigue siendo la que
    viste. Esa última condición es la que impide mandar dos veces el mismo."""
    try:
        return (
            db.fetch_one(
                """
                update avisos_rojos
                   set recordatorio_reservado_at = %s,
                       recordatorio_intentos = recordatorio_intentos + 1,
                       actualizado_at = now()
                 where id = %s and estado = 'abierto' and recordatorios = %s
                   and recordatorio_reservado_at is null
                returning id
                """,
                (ahora or datetime.now(UTC), aviso["id"], aviso["recordatorios"]),
            )
            is not None
        )
    except Exception:
        logger.exception("rojos: no se pudo reservar el recordatorio")
        return False


def confirmar_recordatorio(
    aviso_id: str, ts: str | None = None, ahora: datetime | None = None
) -> None:
    """El recordatorio reservado salió: cuenta uno más, apunta cuándo y (si se da) el
    `ts` del mensaje, y suelta la reserva. Nunca lanza: si falla, la reserva se queda y
    `barrer` lo da por mandado a los `RESERVA_MINUTOS`, que es lo mismo."""
    try:
        db.execute(
            """
            update avisos_rojos
               set recordatorios = recordatorios + 1, ultimo_recordatorio_at = %s,
                   ultimo_recordatorio_ts = coalesce(%s, ultimo_recordatorio_ts),
                   recordatorio_reservado_at = null, recordatorio_intentos = 0,
                   actualizado_at = now()
             where id = %s and recordatorio_reservado_at is not null
            """,
            (ahora or datetime.now(UTC), ts, aviso_id),
        )
    except Exception:
        logger.exception("rojos: no se pudo confirmar el recordatorio de %s", aviso_id)


def liberar_recordatorio(aviso_id: str) -> None:
    """El recordatorio reservado NO salió (Slack falló): suelta la reserva para que la
    pasada siguiente lo reintente. Al `MAX_INTENTOS_RECORDATORIO`.º fallo seguido se da
    por mandado, para no reintentarlo para siempre. Nunca lanza."""
    try:
        db.execute(
            """
            update avisos_rojos
               set recordatorios = recordatorios
                       + case when recordatorio_intentos >= %(tope)s then 1 else 0 end,
                   recordatorio_intentos =
                       case when recordatorio_intentos >= %(tope)s then 0
                            else recordatorio_intentos end,
                   recordatorio_reservado_at = null, actualizado_at = now()
             where id = %(id)s and recordatorio_reservado_at is not null
            """,
            {"tope": MAX_INTENTOS_RECORDATORIO, "id": aviso_id},
        )
    except Exception:
        logger.exception("rojos: no se pudo liberar el recordatorio de %s", aviso_id)


def posponer(aviso_id: str, hasta: datetime) -> bool:
    """ "Remind me later": no recordar este aviso hasta `hasta`. El aviso sigue abierto.
    True si quedó pospuesto; False si ya no está abierto o la base falló. Nunca lanza."""
    try:
        return bool(
            db.execute(
                "update avisos_rojos set pospuesto_hasta = %s, actualizado_at = now() "
                "where id = %s and estado = 'abierto'",
                (hasta, aviso_id),
            )
        )
    except Exception:
        logger.exception("rojos: no se pudo posponer %s", aviso_id)
        return False


def reservar_escalado(aviso_id: str, sms: bool = False, ahora: datetime | None = None) -> bool:
    """Gasta el escalado de un aviso ANTES de publicarlo o de mandar el SMS: escribe
    `escalado_at` (o `sms_at` con `sms=True`) si estaba vacío y el aviso sigue abierto.
    True = es tuyo, hazlo. No se deshace: si luego Slack o el SMS fallan, ese escalado
    se pierde antes que repetirse. Nunca lanza."""
    columna = "sms_at" if sms else "escalado_at"
    try:
        return bool(
            db.execute(
                f"update avisos_rojos set {columna} = %s, actualizado_at = now() "
                f"where id = %s and estado = 'abierto' and {columna} is null",
                (ahora or datetime.now(UTC), aviso_id),
            )
        )
    except Exception:
        logger.exception("rojos: no se pudo reservar el escalado de %s", aviso_id)
        return False
