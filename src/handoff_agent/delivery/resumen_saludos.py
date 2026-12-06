"""A quién falta saludar: un resumen al día de las presentaciones sin respuesta (0051).

Hasta 0051 esto era una sección del resumen del día (`resumen_prioridad.py`): "introduced
themselves 5 hours ago, no hello from you yet". AG pidió sacarlo de ahí y juntarlo con las
presentaciones, en su propio canal. Así que, cuando hay canal de introducciones
(`canal_introducciones`), es un mensaje aparte, una vez al día, en ese canal. Con la
clave vacía este módulo no publica nada y la sección sigue en el resumen del día,
exactamente como antes. Con el bot de Handoff, nunca en el Founders Club.

Qué entra: lo mismo que entraba en el resumen del día, con la misma consulta y la misma
comprobación en vivo. Quien se presentó en las últimas `PRESENTACION_HORAS`, de quien ya
se avisó, que no está atendido ni en modo de pruebas, y a quien Slack dice claramente
que él todavía no contestó ni reaccionó (`seguimiento_canal.contestado`). Ante la duda
-- sin lector, Slack no contesta, no hay nombre -- esa persona no sale.

Cuándo: a la misma hora que el resumen del día (`resumen_prioridad_hora` en
`zona_horaria`) y con su mismo interruptor (`resumen_prioridad_activo`): era una parte
suya y se apaga con él.

Sin duplicar y sin insistir, igual que el resumen del día:

- **Se reserva antes de publicar** (`resumenes_saludos`, una fila por día).
- **Sin nadie a quien saludar no se publica**, y el día queda cerrado (`vacio`).
- **Si Slack falla** se reintenta en la pasada siguiente, hasta `MAX_INTENTOS`.
- Respeta el kill switch y el tope mensual.

Si algo falla antes de reservar el día (Slack no dice quién es él, la base no contesta)
no se reintenta en cada pasada del bucle: se espera `MINUTOS_ENTRE_REINTENTOS`.

Todo es por reglas, sin modelo, y nada de esto lanza. Solo lee del Founders Club, con
los métodos de lectura que el seguimiento ya usaba.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from .. import db, db_config, guards, ledger
from ..config import load_settings
from . import (
    destinos,
    enlace_app,
    resumen_prioridad,
    seguimiento,
    seguimiento_canal,
    slack_writer,
)
from .card import COMPANY_CHARS, NAME_CHARS, _escape_and_cap

logger = logging.getLogger(__name__)

ACCION_PUBLICADO = "resumen_saludos_publicado"
ACCION_FALLIDO = "resumen_saludos_fallido"
ACCION_PARADA = "resumen_saludos_parada"

CABECERA = "👋 *INTRODUCTIONS · no hello from you yet*"
PIE = (
    "Checked against Slack just now: a reply in their intro thread or a reaction counts "
    "as a hello. People drop off after two days."
)

# La misma ventana que tenía la sección del resumen del día.
PRESENTACION_HORAS = resumen_prioridad.PRESENTACION_HORAS
# Tras un fallo inesperado, cuánto se espera antes de volver a intentarlo.
MINUTOS_ENTRE_REINTENTOS = 30
# Hasta cuándo no se reintenta. Por proceso: tras un reinicio se prueba una vez más.
_no_antes_de: datetime | None = None
# Cuántas líneas como mucho; las demás se cuentan ("+3 more").
MAX_LINEAS = 15
# Cuántas presentaciones se comprueban contra Slack como mucho, las más recientes
# primero. Cada una son una o dos lecturas, una vez al día.
MAX_COMPROBAR = 30
MAX_INTENTOS = 3
# El tope de Slack es de 3000 caracteres por bloque `section`.
BLOQUE_CHARS = 2900


@dataclass(frozen=True)
class SinSaludar:
    """Alguien que se presentó y todavía no tiene un saludo suyo."""

    nombre: str
    empresa: str | None
    # Cuántas horas hace que se presentó.
    horas: int
    # El enlace permanente a su presentación, o None si Slack no lo dio.
    enlace: str | None


def linea(persona: SinSaludar) -> str:
    """`• *Nombre* — Empresa · introduced themselves 5 hours ago · Say hi in Slack`. El
    nombre y la empresa salen de un perfil ajeno: se escapan y se recortan como en las
    tarjetas."""
    empresa = _escape_and_cap(persona.empresa, COMPANY_CHARS)
    partes = [
        f"*{_escape_and_cap(persona.nombre, NAME_CHARS)}*" + (f" — {empresa}" if empresa else ""),
        f"introduced themselves {seguimiento._hace_horas(persona.horas)}",
    ]
    decir_hola = resumen_prioridad._enlace(persona.enlace, "Say hi in Slack")
    if decir_hola:
        # Con el enlace de la app detrás, para el teléfono (0041).
        partes.append(enlace_app.con_app(decir_hola, enlace_app.de_mensaje(persona.enlace)))
    return "• " + " · ".join(partes)


def pendientes(ahora: datetime, reader) -> list[SinSaludar]:
    """Quien se presentó hace poco y todavía no tiene un saludo suyo, lo más reciente
    primero.

    Lo que sale de la base son candidatos, como en `seguimiento_canal.py`: la base va
    por detrás de Slack y las reacciones no se guardan. Cada uno se comprueba en vivo
    con `seguimiento_canal.contestado` -- escribió en el hilo de la presentación, o
    reaccionó a ella -- y solo sale si Slack dice claramente que no. Sin lector, o ante
    cualquier duda, no sale ninguno."""
    if reader is None:
        return []
    filas = db.fetch_all(
        resumen_prioridad._SQL_PRESENTACIONES,
        {
            "desde": ahora.timestamp() - PRESENTACION_HORAS * 3600,
            "atendidos": list(resumen_prioridad.ESTADOS_ATENDIDOS),
            "limite": MAX_COMPROBAR,
        },
    )
    if not filas:
        return []
    owner_id = reader.owner_id()
    lista: list[SinSaludar] = []
    for fila in filas:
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
            lista.append(
                SinSaludar(
                    nombre=nombre,
                    empresa=fila.get("company_name_override") or fila.get("company_name"),
                    horas=seguimiento._horas_desde_ts(fila["ts"], ahora),
                    enlace=seguimiento_canal.enlace(reader, pendiente),
                )
            )
        except Exception:
            # Ante la duda, no recordar; y que una falle no se lleva a las demás.
            logger.exception("saludos: no se pudo comprobar una presentación")
    return lista


def bloques(lista: list[SinSaludar]) -> list[dict]:
    """Los bloques de Slack: la cabecera con el total, una línea por persona (las que
    no caben se cuentan) y un pie que dice qué cuenta como saludo."""
    lineas = [texto for texto in map(linea, lista[:MAX_LINEAS]) if len(texto) <= BLOQUE_CHARS]
    resto = len(lista) - len(lineas)
    if resto > 0:
        lineas.append(f"_+{resto} more not shown_")
    return [
        *resumen_prioridad._secciones(f"{CABECERA} ({len(lista)})", lineas),
        {"type": "context", "elements": [{"type": "mrkdwn", "text": PIE}]},
    ]


def resumen_texto(lista: list[SinSaludar]) -> str:
    """El texto de la notificación del móvil: cuántos, nunca quién."""
    cuantos = len(lista)
    return (
        f"Introductions: {cuantos} "
        f"{'person is' if cuantos == 1 else 'people are'} still waiting for a hello"
    )


# ---------------------------------------------------------------------------------
# Publicarlo: una vez al día, reservando antes
# ---------------------------------------------------------------------------------


def _registrar(action: str, payload: dict) -> None:
    try:
        ledger.record_action(action, payload)
    except Exception:
        logger.exception("saludos: no se pudo registrar %s en el ledger", action)


def _parada(exc: Exception, ahora: datetime) -> None:
    """Una parada del sistema se anota una vez al día, no en cada pasada del bucle."""
    logger.warning("resumen de saludos detenido: %s", exc)
    inicio = ahora.astimezone(resumen_prioridad._zona()).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    ya = db.fetch_one(
        "select 1 as hay from agent_actions where action = %s and created_at >= %s limit 1",
        (ACCION_PARADA, inicio),
    )
    if ya is None:
        _registrar(ACCION_PARADA, {"motivo": f"{type(exc).__name__}: {exc}"})


def _decidido(dia: date) -> bool:
    """Si el día ya no admite otro intento: salió, se cerró vacío, está saliendo ahora
    mismo, o falló demasiadas veces."""
    fila = db.fetch_one("select estado, intentos from resumenes_saludos where dia = %s", (dia,))
    if fila is None:
        return False
    return fila["estado"] != "fallido" or fila["intentos"] >= MAX_INTENTOS


def _cerrar_vacio(dia: date) -> None:
    db.execute(
        "insert into resumenes_saludos (dia, estado, intentos) values (%s, 'vacio', 0) "
        "on conflict (dia) do nothing",
        (dia,),
    )


def _reservar(dia: date) -> bool:
    """Se queda el día ANTES de publicar, en una sola sentencia: si otro worker ya lo
    tiene, o ya salió, no devuelve fila y aquí no se publica nada. Solo un día `fallido`
    con intentos de sobra se puede volver a reservar."""
    return (
        db.fetch_one(
            """
            insert into resumenes_saludos (dia, estado, intentos) values (%(dia)s, 'reservado', 1)
            on conflict (dia) do update
                set estado = 'reservado',
                    intentos = resumenes_saludos.intentos + 1,
                    actualizado_at = now()
              where resumenes_saludos.estado = 'fallido'
                and resumenes_saludos.intentos < %(tope)s
            returning dia
            """,
            {"dia": dia, "tope": MAX_INTENTOS},
        )
        is not None
    )


def _publicar(now: datetime | None, reader) -> int:
    ahora = now or datetime.now(UTC)
    if not resumen_prioridad.activo():
        return 0
    if destinos.introducciones() is None:
        # Sin canal de introducciones todo sigue como antes: la sección va dentro del
        # resumen del día y aquí no se publica nada.
        return 0
    if reader is None:
        # Sin lector no se puede comprobar nada contra Slack: el día no se gasta.
        return 0
    local = ahora.astimezone(resumen_prioridad._zona())
    if local.hour < db_config.value("resumen_prioridad_hora", resumen_prioridad.HORA):
        return 0
    dia = local.date()
    if _decidido(dia):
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
        logger.info("resumen de saludos sin configurar (faltan HANDOFF_SLACK_*), se omite")
        return 0

    lista = pendientes(ahora, reader)
    if not lista:
        _cerrar_vacio(dia)
        return 0
    if not _reservar(dia):
        return 0

    try:
        canal, ts = slack_writer.post_card(
            bloques(lista), resumen_texto(lista), **destinos.hacia(destinos.introducciones())
        )
    except Exception as exc:
        logger.exception("resumen de saludos: no se pudo publicar")
        try:
            db.execute(
                "update resumenes_saludos set estado = 'fallido', actualizado_at = now() "
                "where dia = %s and estado = 'reservado'",
                (dia,),
            )
        except Exception:
            # Se queda `reservado`: hoy ya no sale. Peor sería arriesgar un duplicado.
            logger.exception("resumen de saludos: no se pudo liberar la reserva de %s", dia)
        _registrar(ACCION_FALLIDO, {"dia": str(dia), "motivo": f"{type(exc).__name__}: {exc}"})
        return 0

    try:
        db.execute(
            "update resumenes_saludos set estado = 'publicado', personas = %s, "
            "channel_id = %s, message_ts = %s, actualizado_at = now() where dia = %s",
            (len(lista), canal, ts, dia),
        )
    except Exception:
        # Ya salió a Slack: la fila se queda `reservado` y sigue bloqueando un segundo
        # resumen, que es lo que importa.
        logger.exception("resumen de saludos: publicado (ts=%s) pero no se pudo anotar", ts)
    _registrar(
        ACCION_PUBLICADO, {"dia": str(dia), "personas": len(lista), "canal": canal, "ts": ts}
    )
    return len(lista)


def publicar(now: datetime | None = None, reader=None) -> int:
    """Publica el resumen de hoy si toca. Devuelve cuántas personas salieron. `reader`
    (el lector del Founders Club) solo se usa para leer; sin él no sale nada. Nunca
    lanza: un resumen no puede tumbar el bucle."""
    global _no_antes_de
    ahora = now or datetime.now(UTC)
    if _no_antes_de is not None and ahora < _no_antes_de:
        return 0
    try:
        resultado = _publicar(ahora, reader)
    except Exception:
        _no_antes_de = ahora + timedelta(minutes=MINUTOS_ENTRE_REINTENTOS)
        logger.exception(
            "resumen de saludos: fallo inesperado; no se reintenta en %d minutos",
            MINUTOS_ENTRE_REINTENTOS,
        )
        return 0
    _no_antes_de = None
    return resultado
