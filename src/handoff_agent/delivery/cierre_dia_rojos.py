"""El cierre del día de lo rojo: un mensaje con cada aviso ACT NOW que sigue sin
resultado (0055, punto 8).

Una vez al día, a partir de `rojos_cierre_dia_hora` en `zona_horaria` y con
`rojos_cierre_dia_activo` encendido, sale UN mensaje en el Slack de Handoff (nunca en el
Founders Club) con lo rojo que se queda sin cerrar:

- **"No action yet"**: los avisos que siguen abiertos en el registro (`rojos.abiertos`).
  Nadie pulsó nada y el sistema no ha visto que contestara.
- **"Contacted, outcome not logged"**: los "Contacted" cuyo hilo de "how did it go?"
  (`resultados_contacto`) sigue sin respuesta y que corresponden a un aviso rojo
  (`rojos.SQL_CONTACTO_DEL_AVISO`): una línea por contacto, aunque cerrara varios
  avisos, y también si el aviso lo había cerrado ya el sistema al verle contestar.
  Solo existen si ese hilo llegó a publicarse, así que con `resultado_activo` apagado
  esta parte no sale.

Solo los días laborables (`rojos_dias_laborables`, 0059): un sábado no hay cierre del
día, y lo que siga abierto el lunes sale en el del lunes.

Lo que sale de los mensajes directos de AG es privado
-----------------------------------------------------

Las líneas `de_dms` van en un segundo mensaje, en el canal privado (`canal_dms`) y solo
ahí (`rojos.repartir`, publicado con `destinos.hacia(canal, privado=True)`: si ese canal
no admite el mensaje, no salen en ningún otro sitio). En el mensaje del canal principal
solo queda un número ("+2 from your direct messages"), sin nombres. Un aviso `de_dms`
cuyo mensaje no vive en el canal privado configurado ahora no se lista en ninguna parte.

Sin duplicar y sin insistir
---------------------------

Como el resumen del día (`resumen_prioridad.py`): el día se reserva en
`cierres_dia_rojos` ANTES de publicar (dos workers chocan con la clave primaria), sin
nada que listar el día se cierra `vacio` y no sale nada, y si Slack falla se reintenta
hasta `MAX_INTENTOS`. La parte privada que ya salió en un intento no se repite en el
siguiente. Respeta el kill switch y el tope mensual. Nada de esto lanza.

Cada línea de "No action yet" lleva el menú de `acciones_linea.py` ("Contacted", "Not
qualified", "Discard"): el clic lo atiende `web/app.py` como el de cualquier línea de un
resumen, y cierra el aviso.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from .. import db, guards, ledger
from ..config import load_settings
from . import acciones_linea, destinos, prioridad, rojos, slack_writer
from .card import COMPANY_CHARS, NAME_CHARS, _escape_and_cap, _is_safe_link
from .recordatorios_rojos import lleva

logger = logging.getLogger(__name__)

ACCION_PUBLICADO = "cierre_dia_rojos_publicado"
ACCION_FALLIDO = "cierre_dia_rojos_fallido"

CABECERA = "🌙 *END OF DAY · red alerts with no outcome*"
CABECERA_DMS = "🌙 *END OF DAY · red alerts from your direct messages*"
TITULO_ABIERTOS = "*No action yet*"
TITULO_SIN_RESULTADO = "*Contacted, outcome not logged*"
PIE = (
    "Use the ⋯ menu on a line, or the buttons on the alert itself. Anything still open "
    "tomorrow shows up in the Daily Brief."
)
PIE_DMS = "Only in this private channel."

MAX_INTENTOS = 3
# Cuántas líneas como mucho en cada mensaje; el resto se cuenta, no se pinta.
MAX_LINEAS = 20
ENLACE_CHARS = 500

# Cómo se llama cada tipo de aviso en una línea. Texto fijo, sin nada de ningún mensaje.
TIPOS = {
    prioridad.RESEARCH: "high signal",
    prioridad.PIDIERON: "they asked",
    prioridad.MENCION: "mentioned you",
    prioridad.HILO: "replied in a thread",
    prioridad.NO_LEIDO: "unread direct message",
    prioridad.RESPONDER: "direct message waiting on your reply",
}

ABIERTO = "abierto"
SIN_RESULTADO = "sin_resultado"

# Los "Contacted" cuyo hilo de resultado sigue sin respuesta. Solo los de un aviso rojo,
# solo si la pregunta llegó a salir, y solo mientras el aviso no sea más viejo que lo
# que dura abierto uno sin atender (`rojos_caducan_dias`).
# Una línea por contacto (`x`): si cerró varios avisos de la persona, el más reciente.
_SQL_SIN_RESULTADO = f"""
select distinct on (x.id)
       a.id::text as id, a.channel_id, a.message_ts, a.prospect_id::text as prospect_id,
       a.tipo, a.de_dms as aviso_de_dms, (a.de_dms or x.de_dms) as de_dms,
       a.publicado_at, a.recordatorios, x.contactado_at,
       x.channel_id as hilo_channel_id, coalesce(x.hilo_ts, x.message_ts) as hilo_ts,
       p.full_name, p.company_name, p.slack_user_id
  from resultados_contacto x
  join avisos_rojos a
    on {rojos.SQL_CONTACTO_DEL_AVISO}
   and a.estado = 'atendido' and a.cierre_motivo = any(%(motivos)s)
  join prospects p on p.id = x.prospect_id
 where x.resultado is null
   and x.estado = 'publicado'
   and x.contactado_at >= %(ahora)s - make_interval(days => %(dias)s)
   and p.state::text <> 'descartado'
 order by x.id, a.publicado_at desc, a.id
"""


def _hora() -> int:
    hora = rojos.ajuste("rojos_cierre_dia_hora")
    return hora if 0 <= hora <= 23 else rojos.DEFECTOS["rojos_cierre_dia_hora"]  # type: ignore[return-value]


def _visible(fila: dict) -> bool:
    """Si esta fila se puede listar en algún sitio. Un aviso de los mensajes directos
    solo si su mensaje vive en el canal privado de ahora (`rojos.hilo_de`)."""
    if not fila["aviso_de_dms"]:
        return True
    try:
        return rojos.hilo_de({**fila, "de_dms": True}) is not None
    except Exception:
        logger.exception("cierre del día: no se pudo comprobar el canal privado; no se lista")
        return False


def pendientes(ahora: datetime) -> list[dict]:
    """Lo rojo sin resultado, de lo más viejo a lo más nuevo: primero lo que nadie ha
    tocado, luego lo contactado sin resultado. Cada fila lleva `clase` (`ABIERTO` o
    `SIN_RESULTADO`) y `de_dms`. Lanza si la base falla."""
    abiertos = [
        {**fila, "clase": ABIERTO, "aviso_de_dms": fila["de_dms"]} for fila in rojos.abiertos()
    ]
    dias = rojos.ajuste("rojos_caducan_dias")
    sin_resultado = [
        {**fila, "clase": SIN_RESULTADO}
        for fila in db.fetch_all(
            _SQL_SIN_RESULTADO,
            {
                "ahora": ahora,
                "dias": dias if dias >= 1 else rojos.DEFECTOS["rojos_caducan_dias"],
                "motivos": list(rojos.MOTIVOS_CON_CONTACTO),
            },
        )
    ]
    sin_resultado.sort(key=lambda fila: fila["contactado_at"])
    return [fila for fila in abiertos + sin_resultado if _visible(fila)]


def _enlace(canal: str | None, ts: str | None, texto: str) -> str | None:
    """El enlace real a un mensaje del Slack de Handoff. Lo pide el bot y es una
    lectura; si no se puede, la línea sale sin él."""
    if not canal or not ts:
        return None
    try:
        url = slack_writer.card_permalink(canal, ts)
    except Exception:
        logger.exception("cierre del día: sin enlace a %s/%s", canal, ts)
        return None
    if not url or len(url) > ENLACE_CHARS or not _is_safe_link(url):
        return None
    return f"<{url}|{texto}>"


def linea(fila: dict, ahora: datetime) -> str:
    """`• *Ada Ruiz* — Acme · they asked · open for 5 hours · 2 reminders · Open alert`.
    El nombre y la empresa salen de un perfil ajeno: se escapan y se recortan como en
    las tarjetas. Nada del texto de ningún mensaje."""
    nombre = _escape_and_cap(fila.get("full_name") or fila.get("slack_user_id"), NAME_CHARS)
    empresa = _escape_and_cap(fila.get("company_name"), COMPANY_CHARS)
    partes = [(f"*{nombre}*" if nombre else "*Someone without a profile*")]
    if empresa:
        partes[0] += f" — {empresa}"
    partes.append(TIPOS.get(fila["tipo"], "red alert"))
    if fila["clase"] == SIN_RESULTADO:
        partes.append(f"contacted {lleva(fila['contactado_at'], ahora)} ago")
        enlace = _enlace(fila["hilo_channel_id"], fila["hilo_ts"], "Log the outcome")
    else:
        partes.append(f"open for {lleva(fila['publicado_at'], ahora)}")
        veces = fila.get("recordatorios") or 0
        if veces:
            partes.append(f"{veces} reminder{'s' if veces != 1 else ''}")
        enlace = _enlace(fila["channel_id"], fila["message_ts"], "Open alert")
    if enlace:
        partes.append(enlace)
    return "• " + " · ".join(partes)


def _menu(fila: dict) -> acciones_linea.Menu | None:
    """El menú de una línea sin tocar: lo que se puede hacer con la persona. Lo ya
    contactado no lleva: lo que le falta se dice en su hilo."""
    if fila["clase"] != ABIERTO or not fila["prospect_id"]:
        return None
    return acciones_linea.menu(fila["prospect_id"])


def bloques(filas: list[dict], ahora: datetime, privado: bool = False, aparte: int = 0) -> list:
    """Los bloques de un mensaje del cierre. `aparte` es cuántas líneas salieron en el
    canal privado: en el principal solo se dice el número."""
    visibles, resto = filas[:MAX_LINEAS], len(filas) - MAX_LINEAS
    grupos: list[acciones_linea.Grupo] = []
    for clase, titulo in ((ABIERTO, TITULO_ABIERTOS), (SIN_RESULTADO, TITULO_SIN_RESULTADO)):
        suyas = [fila for fila in visibles if fila["clase"] == clase]
        if suyas:
            total = sum(1 for fila in filas if fila["clase"] == clase)
            grupos.append(
                (f"{titulo} ({total})", [(linea(fila, ahora), _menu(fila)) for fila in suyas])
            )
    if resto > 0 and grupos:
        titulo, lineas = grupos[-1]
        grupos[-1] = (titulo, [*lineas, (f"_+{resto} more not shown_", None)])
    cabecera = f"{CABECERA_DMS if privado else CABECERA} ({len(filas)})"
    etiqueta = prioridad.mencion(prioridad.AHORA)
    if etiqueta:
        cabecera += f" · {etiqueta}"
    pie = PIE_DMS if privado else PIE
    if aparte and not privado:
        pie += f" +{aparte} more from your direct messages, listed in the private channel."
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": cabecera}},
        *acciones_linea.repartir(grupos, fijos=2),
        {"type": "context", "elements": [{"type": "mrkdwn", "text": pie}]},
    ]


def resumen_texto(filas: list[dict]) -> str:
    """El texto de la notificación del móvil: cuántos, nunca quién."""
    n = len(filas)
    return f"End of day: {n} red alert{'s' if n != 1 else ''} with no outcome"


# ---------------------------------------------------------------------------------
# Publicarlo: una vez al día, reservando antes
# ---------------------------------------------------------------------------------


def _registrar(accion: str, payload: dict) -> None:
    try:
        ledger.record_action(accion, payload)
    except Exception:
        logger.exception("cierre del día: no se pudo registrar %s en el ledger", accion)


def _decidido(dia: date) -> bool:
    """Si el día ya no admite otro intento: salió, se cerró vacío, está saliendo ahora
    mismo, o falló demasiadas veces."""
    fila = db.fetch_one("select estado, intentos from cierres_dia_rojos where dia = %s", (dia,))
    if fila is None:
        return False
    return fila["estado"] != "fallido" or fila["intentos"] >= MAX_INTENTOS


def _cerrar_vacio(dia: date) -> None:
    db.execute(
        "insert into cierres_dia_rojos (dia, estado, intentos) values (%s, 'vacio', 0) "
        "on conflict (dia) do nothing",
        (dia,),
    )


def _reservar(dia: date) -> dict | None:
    """Se queda el día ANTES de publicar, en una sola sentencia: si otro worker ya lo
    tiene, o ya salió, no devuelve fila y aquí no se publica nada. Solo un día `fallido`
    con intentos de sobra se puede volver a reservar. Devuelve la fila reservada, que
    trae lo que un intento anterior ya dejó publicado en el canal privado."""
    return db.fetch_one(
        """
        insert into cierres_dia_rojos (dia, estado, intentos) values (%(dia)s, 'reservado', 1)
        on conflict (dia) do update
            set estado = 'reservado',
                intentos = cierres_dia_rojos.intentos + 1,
                actualizado_at = now()
          where cierres_dia_rojos.estado = 'fallido'
            and cierres_dia_rojos.intentos < %(tope)s
        returning dia, lineas_dms, dms_message_ts
        """,
        {"dia": dia, "tope": MAX_INTENTOS},
    )


def _anotar(dia: date, sql: str, parametros: tuple) -> None:
    """Una escritura sobre la fila del día que no puede costar nada: si falla, la fila
    se queda `reservado` y hoy ya no sale otro, que es mejor que arriesgar un duplicado."""
    try:
        db.execute(
            f"update cierres_dia_rojos set {sql}, actualizado_at = now() where dia = %s",
            (*parametros, dia),
        )
    except Exception:
        logger.exception("cierre del día: no se pudo anotar el estado de %s", dia)


def _marcar_listados(dia: date, filas: list[dict]) -> None:
    try:
        db.execute(
            "update avisos_rojos set fin_de_dia = %s, actualizado_at = now() "
            "where id = any(%s::uuid[])",
            (dia, [fila["id"] for fila in filas]),
        )
    except Exception:
        logger.exception("cierre del día: no se pudo apuntar qué avisos se listaron")


def _publicar_dms(dia: date, canal: str, filas: list[dict], ahora: datetime) -> int:
    """La parte privada, en `canal_dms` y solo ahí. Devuelve cuántas líneas salieron; 0
    si no se pudo. Nunca lanza."""
    try:
        donde, ts = slack_writer.post_card(
            bloques(filas, ahora, privado=True),
            resumen_texto(filas),
            **destinos.hacia(canal, privado=True),
        )
    except Exception as exc:
        logger.exception("cierre del día: la parte privada no salió (%s)", type(exc).__name__)
        _registrar(ACCION_FALLIDO, {"dia": str(dia), "parte": "dms", "motivo": type(exc).__name__})
        return 0
    lineas = min(len(filas), MAX_LINEAS)
    _anotar(dia, "lineas_dms = %s, dms_channel_id = %s, dms_message_ts = %s", (lineas, donde, ts))
    _marcar_listados(dia, filas[:MAX_LINEAS])
    _registrar(ACCION_PUBLICADO, {"dia": str(dia), "parte": "dms", "lineas": lineas})
    return lineas


def _publicar(ahora: datetime) -> int:
    if not rojos.activo("rojos_cierre_dia_activo"):
        return 0
    local = ahora.astimezone(rojos.zona())
    if local.hour < _hora() or local.isoweekday() not in rojos.dias_laborables():
        return 0
    dia = local.date()
    if _decidido(dia):
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        logger.warning("cierre del día de lo rojo detenido: %s", exc)
        return 0
    settings = load_settings()
    if not (settings.handoff_bot_token and settings.handoff_channel_id):
        logger.info("cierre del día sin configurar (faltan HANDOFF_SLACK_*), se omite")
        return 0

    partes = dict(rojos.repartir(pendientes(ahora)))
    if not partes:
        _cerrar_vacio(dia)
        return 0
    reserva = _reservar(dia)
    if reserva is None:
        return 0

    principales = partes.pop(None, [])
    lineas_dms = 0
    for canal, privadas in partes.items():
        if reserva["dms_message_ts"]:
            # Ya salió en un intento anterior de hoy: no se repite.
            lineas_dms = reserva["lineas_dms"]
        else:
            lineas_dms = _publicar_dms(dia, canal, privadas, ahora)

    if not principales:
        _anotar(
            dia, "estado = %s, lineas = %s", ("publicado" if lineas_dms else "fallido", lineas_dms)
        )
        return lineas_dms

    try:
        canal, ts = slack_writer.post_card(
            bloques(principales, ahora, aparte=lineas_dms), resumen_texto(principales)
        )
    except Exception as exc:
        logger.exception("cierre del día: no se pudo publicar (%s)", type(exc).__name__)
        _anotar(dia, "estado = 'fallido', lineas = %s", (lineas_dms,))
        _registrar(ACCION_FALLIDO, {"dia": str(dia), "motivo": type(exc).__name__})
        return lineas_dms
    lineas = min(len(principales), MAX_LINEAS)
    _anotar(
        dia,
        "estado = 'publicado', lineas = %s, channel_id = %s, message_ts = %s",
        (lineas + lineas_dms, canal, ts),
    )
    _marcar_listados(dia, principales[:MAX_LINEAS])
    _registrar(ACCION_PUBLICADO, {"dia": str(dia), "lineas": lineas, "canal": canal, "ts": ts})
    return lineas + lineas_dms


def publicar(ahora: datetime | None = None) -> int:
    """Publica el cierre de hoy si toca. Devuelve cuántas líneas salieron. Nunca lanza:
    un cierre del día no puede tumbar el bucle."""
    try:
        return _publicar(ahora or datetime.now(UTC))
    except Exception:
        logger.exception("cierre del día: fallo inesperado; se reintenta en la pasada siguiente")
        return 0
