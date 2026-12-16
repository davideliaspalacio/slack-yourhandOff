"""El marcador semanal de lo rojo (0055, punto 9 del seguimiento de avisos rojos).

Un mensaje a la semana en el canal de tarjetas de Handoff, con el bot de Handoff (nunca
en el Founders Club), el día `rojos_marcador_dia` a partir de `rojos_marcador_hora` en
`zona_horaria`. Dice, de la semana que acaba de cerrar, cuántos avisos rojos (ACT NOW)
salieron, cuánto se tardó en atenderlos, cuántos acabaron en "Contacted", en llamada
agendada, esperando respuesta o en "Not a fit", y cuántos siguen abiertos. Nace apagado
(`rojos_marcador_activo`).

Qué semana cuenta
-----------------

Siempre la última semana COMPLETA, de lunes a domingo en `zona_horaria`: la anterior a
la semana en la que cae el momento de publicar. Con el día por omisión (lunes) es la
que acaba de terminar. `marcadores_rojos.semana` es el lunes de esa semana contada, así
que cambiar el día a mitad de semana no puede publicar el mismo marcador dos veces.

Un aviso pertenece a la semana en la que SALIÓ (`publicado_at`), y lo que se cuenta de
él es cómo estaba en el momento de publicar el marcador: uno que salió el viernes y se
atendió el lunes a las ocho cuenta como atendido en el marcador de las nueve.

Qué es cada número
------------------

Todo sale de `avisos_rojos` (una fila por aviso y persona) y `resultados_contacto`:

- **Raised**: filas con `publicado_at` dentro de la semana.
- **Responded to**: las que están `atendido` (un botón, o el sistema vio que ya
  contestó). El tiempo de respuesta es `cerrado_at - publicado_at` de esas filas: la
  mediana y la más lenta. Un "Discard" es una respuesta (hizo algo con el aviso); una
  persona descartada por otro camino o un aviso caducado no lo son.
- **Contacted / already replied / not qualified or discarded**: cómo se atendieron
  (`cierre_motivo`). Las tres suman lo atendido. Un aviso que el sistema cerró al verle
  contestar y sobre cuya persona después se pulsó "Contacted" cuenta como "Contacted":
  es lo que él dijo que pasó.
- **Calls booked / waiting on their reply / not a fit / no outcome yet**: de los
  "Contacted", el ÚLTIMO resultado dicho en el hilo de ese contacto. Qué contacto es
  el de cada aviso lo dice `rojos.SQL_CONTACTO_DEL_AVISO` (por persona y por fechas):
  un "Contacted" cierra todos los avisos abiertos de la persona y su resultado vale
  para todos. Las cuatro suman los "Contacted". Un resultado sin aviso rojo, o de un
  aviso de otra semana, no cuenta aquí.
- **Still open** y **expired or dropped**: lo que nadie atendió. Con lo atendido suman
  lo que salió.

Privado
-------

Aquí no hay ningún nombre, de nadie: solo números. Lo que sale de los mensajes directos
de AG entra en las cuentas (y se dice cuántos eran), pero nada de quién ni de qué; por
eso puede ir al canal principal.

Sin duplicar
------------

- **Se reserva antes de publicar** (`marcadores_rojos`, una fila por semana contada):
  dos workers, o un reintento, chocan con la clave primaria y solo uno publica.
- **Solo el día que toca.** Si ese día el worker estuvo parado, esa semana no hay
  marcador: no sale con retraso otro día.
- **Una semana sin avisos rojos se dice en una línea**, no con una tabla de ceros.
- **Si Slack falla** se reintenta en la pasada siguiente, hasta `MAX_INTENTOS`.
- Respeta el kill switch y el tope mensual, como el resto de la entrega.

Todo es por reglas, sin modelo. Nada de esto lanza: el bucle no puede caerse por un
marcador.
"""

from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from .. import db, guards, ledger
from ..config import load_settings
from . import rojos, slack_writer

logger = logging.getLogger(__name__)

ACCION_PUBLICADO = "marcador_rojos_publicado"
ACCION_FALLIDO = "marcador_rojos_fallido"
ACCION_PARADA = "marcador_rojos_parada"

CABECERA = "📊 *WEEKLY SCOREBOARD · ACT NOW alerts*"
PIE = (
    "Counts every ACT NOW alert raised Monday to Sunday, and where each one stood when "
    "this was posted. Numbers only, direct messages included: no names."
)

# Cuántas veces se intenta publicar el marcador de una semana si Slack falla.
MAX_INTENTOS = 3

# Una fila por aviso rojo de la semana, tal como estaba en `corte`: un cierre posterior
# a `corte` todavía no había pasado, y un resultado dicho después tampoco. De cada aviso,
# si hubo un "Contacted" que le corresponde (`rojos.SQL_CONTACTO_DEL_AVISO`) y el último
# resultado dicho en esos hilos.
_SQL_SEMANA = f"""
select a.de_dms, a.reaviso, a.publicado_at,
       case when a.cerrado_at <= %(corte)s then a.estado else 'abierto' end as estado,
       case when a.cerrado_at <= %(corte)s then a.cierre_motivo end as cierre_motivo,
       case when a.cerrado_at <= %(corte)s then a.cerrado_at end as cerrado_at,
       coalesce(r.contactado, false) as contactado, r.resultado
  from avisos_rojos a
  left join lateral (
        select true as contactado,
               (array_agg(x.resultado
                          order by coalesce(x.resultado_at, x.actualizado_at) desc,
                                   x.created_at desc, x.id)
                  filter (where x.resultado is not null
                            and coalesce(x.resultado_at, x.actualizado_at) <= %(corte)s)
               )[1] as resultado
          from resultados_contacto x
         where {rojos.SQL_CONTACTO_DEL_AVISO}
           and x.contactado_at <= %(corte)s
        having count(*) > 0
       ) r on true
 where a.publicado_at >= %(desde)s
   and a.publicado_at < %(hasta)s
"""


@dataclass(frozen=True)
class Cuentas:
    """Los números de una semana. `rojos == atendidos + abiertos + caducados`,
    `atendidos == contactados + respondidos + descartes` y
    `contactados == llamadas + esperando + no_encaja + sin_resultado`."""

    rojos: int = 0
    de_dms: int = 0
    reavisos: int = 0
    atendidos: int = 0
    contactados: int = 0
    respondidos: int = 0
    descartes: int = 0
    llamadas: int = 0
    esperando: int = 0
    no_encaja: int = 0
    sin_resultado: int = 0
    abiertos: int = 0
    caducados: int = 0
    # Minutos enteros (hacia abajo). None si no se atendió ninguno.
    minutos_mediana: int | None = None
    minutos_max: int | None = None


@dataclass(frozen=True)
class Previa:
    """Lo que se compara con la semana anterior: lo mismo que guarda `marcadores_rojos`."""

    rojos: int
    atendidos: int
    contactados: int
    llamadas: int
    abiertos: int
    minutos_mediana: int | None


def activo() -> bool:
    return rojos.activo("rojos_marcador_activo")


def _dia_y_hora() -> tuple[int, int]:
    """(día ISO, hora) de la configuración. Un valor fuera de rango es el de por omisión:
    un día 9 no puede dejar el marcador sin salir nunca."""
    dia, hora = rojos.ajuste("rojos_marcador_dia"), rojos.ajuste("rojos_marcador_hora")
    if not 1 <= dia <= 7:
        dia = rojos.DEFECTOS["rojos_marcador_dia"]
    if not 0 <= hora <= 23:
        hora = rojos.DEFECTOS["rojos_marcador_hora"]
    return dia, hora  # type: ignore[return-value]


def semana_contada(local: datetime) -> date:
    """El lunes de la última semana completa antes de `local` (que ya va en la zona)."""
    return local.date() - timedelta(days=local.weekday() + 7)


def limites(semana: date) -> tuple[datetime, datetime]:
    """[lunes 00:00, lunes siguiente 00:00) de `semana`, en `zona_horaria`. Se montan
    desde la fecha, no sumando horas: con un cambio de hora por medio la semana sigue
    empezando y acabando a medianoche."""
    zona = rojos.zona()
    return (
        datetime.combine(semana, time.min, tzinfo=zona),
        datetime.combine(semana + timedelta(days=7), time.min, tzinfo=zona),
    )


def contar(semana: date, corte: datetime) -> Cuentas:
    """Los números de la semana que empieza el lunes `semana`, tal como estaban en
    `corte`. Lanza si la base falla."""
    desde, hasta = limites(semana)
    filas = db.fetch_all(_SQL_SEMANA, {"desde": desde, "hasta": hasta, "corte": corte})
    c = dict.fromkeys(Cuentas.__dataclass_fields__, 0)
    segundos: list[float] = []
    for fila in filas:
        c["rojos"] += 1
        c["de_dms"] += bool(fila["de_dms"])
        c["reavisos"] += bool(fila["reaviso"])
        if fila["estado"] == rojos.ABIERTO:
            c["abiertos"] += 1
            continue
        if fila["estado"] != rojos.ATENDIDO:
            c["caducados"] += 1
            continue
        c["atendidos"] += 1
        segundos.append(max(0.0, (fila["cerrado_at"] - fila["publicado_at"]).total_seconds()))
        motivo = fila["cierre_motivo"]
        if motivo == rojos.CONTACTADO or (
            fila["contactado"] and motivo in rojos.MOTIVOS_CON_CONTACTO
        ):
            c["contactados"] += 1
            clave = {
                rojos.LLAMADA_AGENDADA: "llamadas",
                rojos.ESPERANDO_RESPUESTA: "esperando",
                rojos.NO_ENCAJA: "no_encaja",
            }.get(fila["resultado"], "sin_resultado")
            c[clave] += 1
        elif motivo in (rojos.NO_CALIFICA, rojos.DESCARTAR):
            c["descartes"] += 1
        else:
            c["respondidos"] += 1
    c["minutos_mediana"] = int(statistics.median(segundos) // 60) if segundos else None
    c["minutos_max"] = int(max(segundos) // 60) if segundos else None
    return Cuentas(**c)


def previa(semana: date, ahora: datetime) -> Previa | None:
    """Con qué comparar: la semana anterior a `semana`. Si su marcador salió, los números
    que se publicaron entonces (es lo que el equipo vio). Si no (el primer marcador), se
    cuentan como estaban hace justo una semana, para comparar lo mismo con lo mismo; y si
    esa semana no tuvo ningún aviso rojo, no hay con qué comparar. Nunca lanza: sin
    comparación el marcador sale igual."""
    anterior = semana - timedelta(days=7)
    try:
        fila = db.fetch_one(
            "select rojos, atendidos, contactados, llamadas, abiertos, minutos_mediana "
            "from marcadores_rojos where semana = %s and estado in ('publicado', 'vacio')",
            (anterior,),
        )
        if fila is not None:
            return Previa(**fila)
        c = contar(anterior, ahora - timedelta(days=7))
    except Exception:
        logger.exception("marcador: no se pudo leer la semana anterior; sale sin comparar")
        return None
    if c.rojos == 0:
        return None
    return Previa(c.rojos, c.atendidos, c.contactados, c.llamadas, c.abiertos, c.minutos_mediana)


# ---------------------------------------------------------------------------------
# Pintarlo
# ---------------------------------------------------------------------------------


def duracion(minutos: int) -> str:
    """`under 1 min`, `42 min`, `6 h 10 min`, `2 d 3 h`."""
    if minutos < 1:
        return "under 1 min"
    if minutos < 60:
        return f"{minutos} min"
    if minutos < 24 * 60:
        horas, resto = divmod(minutos, 60)
        return f"{horas} h" + (f" {resto} min" if resto else "")
    dias, resto = divmod(minutos // 60, 24)
    return f"{dias} d" + (f" {resto} h" if resto else "")


def rango(semana: date) -> str:
    """`Dec 7 – Dec 13`: el lunes y el domingo de la semana contada."""
    domingo = semana + timedelta(days=6)
    return f"{semana:%b} {semana.day} – {domingo:%b} {domingo.day}"


def _antes(valor: object) -> str:
    return f" ({valor} the week before)"


def lineas(c: Cuentas, antes: Previa | None) -> list[str]:
    """Las líneas del marcador de una semana con avisos."""
    salieron = f"• *Raised:* {c.rojos}" + (_antes(antes.rojos) if antes else "")
    if c.de_dms:
        salieron += f" · {c.de_dms} from direct messages"
    if c.reavisos:
        salieron += f" · {c.reavisos} from people coming back with a new need"

    atendidos = f"• *Responded to:* {c.atendidos} of {c.rojos}"
    if antes:
        atendidos += f" ({antes.atendidos} of {antes.rojos} the week before)"
    if c.minutos_mediana is not None and c.minutos_max is not None:
        atendidos += f" · median response {duracion(c.minutos_mediana)}"
        if antes and antes.minutos_mediana is not None:
            atendidos += _antes(duracion(antes.minutos_mediana))
        atendidos += f" · slowest {duracion(c.minutos_max)}"

    contactados = (
        f"• *Contacted:* {c.contactados}"
        + (_antes(antes.contactados) if antes else "")
        + f" · already replied: {c.respondidos} · not qualified or discarded: {c.descartes}"
    )
    salida = [salieron, atendidos, contactados]
    if c.contactados or (antes and antes.llamadas):
        salida.append(
            f"• *Calls booked:* {c.llamadas}"
            + (_antes(antes.llamadas) if antes else "")
            + f" · waiting on their reply: {c.esperando} · not a fit: {c.no_encaja}"
            + f" · no outcome yet: {c.sin_resultado}"
        )
    salida.append(
        f"• *Still open:* {c.abiertos}"
        + (_antes(antes.abiertos) if antes else "")
        + f" · expired or dropped without a response: {c.caducados}"
    )
    return salida


def bloques(semana: date, c: Cuentas, antes: Previa | None = None) -> list[dict]:
    """Los bloques de Slack, con la forma del resumen del día: cabecera, líneas y un pie.
    Una semana sin avisos rojos es una sola línea."""
    titulo = f"{CABECERA} · {rango(semana)}"
    if c.rojos == 0:
        texto = f"{titulo}\nNo ACT NOW alerts were raised that week."
        if antes and antes.rojos:
            texto = texto[:-1] + f" ({antes.rojos} the week before)."
        return [{"type": "section", "text": {"type": "mrkdwn", "text": texto}}]
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": titulo}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lineas(c, antes))}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": PIE}]},
    ]


def resumen_texto(c: Cuentas) -> str:
    """El texto de la notificación del móvil: solo números."""
    if c.rojos == 0:
        return "Weekly scoreboard: no ACT NOW alerts last week"
    return (
        f"Weekly scoreboard: {c.rojos} ACT NOW alert"
        + ("" if c.rojos == 1 else "s")
        + f", {c.atendidos} responded to, {c.llamadas} call"
        + ("" if c.llamadas == 1 else "s")
        + f" booked, {c.abiertos} still open"
    )


# ---------------------------------------------------------------------------------
# Publicarlo: una vez a la semana, reservando antes
# ---------------------------------------------------------------------------------


def _registrar(action: str, payload: dict) -> None:
    try:
        ledger.record_action(action, payload)
    except Exception:
        logger.exception("marcador: no se pudo registrar %s en el ledger", action)


def _parada(exc: Exception, semana: date) -> None:
    """Una parada del sistema se anota una vez por semana, no en cada pasada."""
    logger.warning("marcador semanal detenido: %s", exc)
    ya = db.fetch_one(
        "select 1 as hay from agent_actions where action = %s and payload->>'semana' = %s limit 1",
        (ACCION_PARADA, str(semana)),
    )
    if ya is None:
        _registrar(ACCION_PARADA, {"semana": str(semana), "motivo": f"{type(exc).__name__}: {exc}"})


def _decidida(semana: date) -> bool:
    """Si la semana ya no admite otro intento: salió, está saliendo ahora mismo, o falló
    demasiadas veces."""
    fila = db.fetch_one(
        "select estado, intentos from marcadores_rojos where semana = %s", (semana,)
    )
    if fila is None:
        return False
    return fila["estado"] != "fallido" or fila["intentos"] >= MAX_INTENTOS


def _reservar(semana: date) -> bool:
    """Se queda la semana ANTES de publicar. Una sola sentencia: si otro worker ya la
    tiene, o ya salió, no devuelve fila y aquí no se publica nada. Solo una semana
    `fallido` con intentos de sobra se puede volver a reservar."""
    return (
        db.fetch_one(
            """
            insert into marcadores_rojos (semana, estado, intentos)
            values (%(semana)s, 'reservado', 1)
            on conflict (semana) do update
                set estado = 'reservado',
                    intentos = marcadores_rojos.intentos + 1,
                    actualizado_at = now()
              where marcadores_rojos.estado = 'fallido'
                and marcadores_rojos.intentos < %(tope)s
            returning semana
            """,
            {"semana": semana, "tope": MAX_INTENTOS},
        )
        is not None
    )


def _publicar(now: datetime | None) -> int:
    ahora = now or datetime.now(UTC)
    if not activo():
        return 0
    local = ahora.astimezone(rojos.zona())
    dia, hora = _dia_y_hora()
    # Solo su día: un marcador que no pudo salir no se recupera otro día, y encender
    # esto a media semana no publica nada hasta que llegue.
    if local.isoweekday() != dia or local.hour < hora:
        return 0
    semana = semana_contada(local)
    if _decidida(semana):
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        _parada(exc, semana)
        return 0

    settings = load_settings()
    if not (settings.handoff_bot_token and settings.handoff_channel_id):
        # Sin bot o sin canal no hay dónde publicar; la semana no se gasta.
        logger.info("marcador semanal sin configurar (faltan HANDOFF_SLACK_*), se omite")
        return 0

    # Se cuenta antes de reservar: si la base falla aquí, la semana no se gasta.
    cuentas = contar(semana, ahora)
    antes = previa(semana, ahora)
    if not _reservar(semana):
        return 0

    try:
        # Sin destino: al canal principal. Solo lleva números.
        canal, ts = slack_writer.post_card(bloques(semana, cuentas, antes), resumen_texto(cuentas))
    except Exception as exc:
        logger.exception("marcador semanal: no se pudo publicar")
        try:
            db.execute(
                "update marcadores_rojos set estado = 'fallido', actualizado_at = now() "
                "where semana = %s and estado = 'reservado'",
                (semana,),
            )
        except Exception:
            # Se queda `reservado`: esta semana ya no sale. Peor sería un duplicado.
            logger.exception("marcador semanal: no se pudo liberar la reserva de %s", semana)
        _registrar(
            ACCION_FALLIDO, {"semana": str(semana), "motivo": f"{type(exc).__name__}: {exc}"}
        )
        return 0

    numeros = {
        "rojos": cuentas.rojos,
        "atendidos": cuentas.atendidos,
        "contactados": cuentas.contactados,
        "llamadas": cuentas.llamadas,
        "abiertos": cuentas.abiertos,
        "minutos_mediana": cuentas.minutos_mediana,
    }
    try:
        db.execute(
            "update marcadores_rojos set estado = 'publicado', rojos = %(rojos)s, "
            "atendidos = %(atendidos)s, contactados = %(contactados)s, llamadas = %(llamadas)s, "
            "abiertos = %(abiertos)s, minutos_mediana = %(minutos_mediana)s, "
            "channel_id = %(canal)s, message_ts = %(ts)s, actualizado_at = now() "
            "where semana = %(semana)s",
            {**numeros, "canal": canal, "ts": ts, "semana": semana},
        )
    except Exception:
        # Ya salió a Slack: la fila se queda `reservado` y sigue bloqueando un segundo
        # marcador esta semana, que es lo que importa.
        logger.exception("marcador semanal: publicado (ts=%s) pero no se pudo anotar", ts)
    _registrar(ACCION_PUBLICADO, {"semana": str(semana), **numeros, "canal": canal, "ts": ts})
    return 1


def publicar(now: datetime | None = None) -> int:
    """Publica el marcador de la semana pasada si toca. Devuelve 1 si salió y 0 si no.
    Nunca lanza: un marcador no puede tumbar el bucle."""
    try:
        return _publicar(now)
    except Exception:
        logger.exception("marcador semanal: fallo inesperado; se reintenta en la pasada siguiente")
        return 0
