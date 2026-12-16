"""Los recordatorios de un aviso rojo que nadie ha tocado (0055, puntos 1, 2, 3 y 6).

Un aviso rojo (ACT NOW) salía, etiquetaba a AG y ahí se acababa. Con
`rojos_recordatorios_activos` encendido, mientras el aviso siga abierto en el registro
(`delivery/rojos.py`) el agente se lo recuerda EN EL HILO de ese mismo aviso:

1. **El calendario** (`siguiente`): a los `rojos_recordatorios_minutos` de publicarse
   (30 minutos y 2 horas) y, con `rojos_recordatorio_manana`, una última vez a la
   mañana siguiente. Después se calla, y el aviso sale en el resumen del día marcado
   como "red, still open" (`sin_atender`, que usa `resumen_prioridad.py`). Se para solo
   en cuanto el aviso se cierra: un botón, o el sistema ve que ya contestó.
2. **El horario**: solo dentro de `rojos_hora_inicio`-`rojos_hora_fin` en
   `zona_horaria`. Lo que toca fuera de horas sale al abrir; un aviso de madrugada
   tiene su primer recordatorio por la mañana.
3. **"Remind me later"** (`atender_boton`): el botón de cada recordatorio. Pospone
   `rojos_posponer_minutos` (o hasta la mañana siguiente, si eso cae fuera de horas)
   sin cerrar el aviso, y garantiza un recordatorio al acabar la pausa aunque el
   calendario ya se hubiera agotado.
4. **El escalado**: a las `rojos_escalar_horas` de un aviso sin tocar se etiqueta en el
   hilo a una segunda persona (`rojos_escalar_a`, vacío = a nadie) y, con
   `rojos_escalar_sms`, se le manda un SMS a AG (`sms.enviar_escalado`, con sus topes,
   su horario y su kill switch). Una vez por aviso cada cosa. Un "Remind me later" en
   marcha lo aplaza: ese aviso ya lo ha visto alguien. Esas horas son de HORARIO DE
   TRABAJO (`rojos.tras_horas_de_trabajo`) y nunca se escala a nadie antes de que AG
   haya tenido al menos un recordatorio: a la segunda persona no se le dice "sin
   respuesta" de algo que salió de madrugada y que él aún no ha podido ver.
5. **Lo viejo no se anuncia** (`_vigente`): un aviso publicado ANTES de la última vez
   que se tocó `rojos_recordatorios_activos` no recibe recordatorios ni escalado -- el
   registro nace encendido y los recordatorios apagados, así que al encenderlos habría
   días de avisos acumulados sonando a la vez --, y tampoco uno cuyo recordatorio lleva
   más de `MAX_RETRASO_HORAS` de horario de trabajo de retraso (el worker, o el kill
   switch, lo tuvieron parado). Esos pasan directos a "red, still open" en el resumen del día y siguen en
   el cierre del día.
6. **Antes de insistir se mira si ya contestó** (`_sin_contestar`): con el lector del
   club delante, se pregunta a Slack en vivo (solo lectura) si AG ya respondió al
   mensaje que causó el aviso -- también con una reacción --; si sí, el aviso se
   cierra y no se le recuerda ni se escala.

Lo que no puede pasar, y por qué no pasa:

- **Nunca un mensaje nuevo en el canal**: lo único que publica es
  `rojos.publicar_en_hilo`, que responde en el hilo del aviso, sin difundir, y nunca
  cae a otro canal. Jamás en el Founders Club: no hay otro escritor que `slack_writer`.
- **Lo de los mensajes directos no sale de su canal privado**: un aviso `de_dms` solo
  tiene hilo si su mensaje vive en `canal_dms` (`rojos.hilo_de`). Si no, no se
  recuerda, no se escala y no cuenta para la marca del resumen. Y nunca tiene SMS.
- **Nunca dos veces**: cada recordatorio se reserva antes de publicarlo
  (`rojos.reservar_recordatorio`) y el escalado se gasta antes de mandarlo
  (`rojos.reservar_escalado`). Si Slack falla, el recordatorio se reintenta en la
  pasada siguiente (tres veces como mucho) y el escalado se pierde antes que repetirse.
- **Nunca tumba nada**: `pasada`, `atender_boton` y `sin_atender` no lanzan. Respeta el
  kill switch y el tope mensual, como el resto de la entrega.

Varias personas pueden compartir un mensaje (la alerta de un hilo, el aviso de
conversaciones): sus filas se juntan y sale UN recordatorio para todas.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from .. import db, guards, ledger
from ..config import load_settings
from . import prioridad, rojos, seguimiento_canal, slack_writer, sms
from .card import COMPANY_CHARS, NAME_CHARS, _escape_and_cap

logger = logging.getLogger(__name__)

# El `action_id` del botón de cada recordatorio. Su valor es el id de una fila de
# `avisos_rojos`, que `atender_boton` comprueba con `rojos.obtener`.
ACTION_ID = "rojo_posponer"
ETIQUETA_POSPONER = "Remind me later"
BLOQUE_BOTON = "rojo_recordatorio"

ACCION_RECORDATORIO = "rojo_recordatorio"
ACCION_ESCALADO = "rojo_escalado"
ACCION_POSPUESTO = "rojo_pospuesto"
ACCION_FALLIDO = "rojo_recordatorio_fallido"

# El freno de una pasada: cuántos hilos como mucho. Los avisos rojos ya tienen su tope
# al publicarse, así que esto solo corta una pasada que se encontrara con algo raro.
MAX_HILOS_POR_PASADA = 20
# Cuántas personas se nombran en un recordatorio de un mensaje con varias.
MAX_NOMBRES = 5
# Con cuánto retraso sale todavía un recordatorio o un escalado, en horas de HORARIO DE
# TRABAJO (la noche y el fin de semana no son retraso: lo que tocaba el viernes a última
# hora sale el lunes a primera). Más allá, el worker (o el kill switch) estuvo parado y
# eso ya no es un recordatorio: no sale.
MAX_RETRASO_HORAS = 8
# El interruptor cuya última vez tocado marca desde cuándo cuentan los avisos.
INTERRUPTOR = "rojos_recordatorios_activos"

NOTA_POSPUESTO = "⏰ Snoozed until {cuando}"
NOTA_CERRADO = "✅ Already handled: no more reminders for this alert"
ULTIMO = "Last reminder: after this it stays in the Daily Brief as red, still open."


# ---------------------------------------------------------------------------------
# El calendario
# ---------------------------------------------------------------------------------


def _total(calendario: list[int], manana: bool) -> int:
    return len(calendario) + (1 if manana else 0)


def _final(aviso: dict, manana: bool) -> datetime | None:
    """Cuándo toca el recordatorio de "la mañana siguiente": la apertura del día
    siguiente al primer día de trabajo en que el aviso estuvo a la vista. Un aviso de las
    once de la noche se vio por primera vez a la mañana, así que su "mañana siguiente"
    es la de después."""
    if not manana:
        return None
    return rojos.apertura_siguiente(rojos.proxima_apertura(aviso["publicado_at"]))


def _del_calendario(aviso: dict) -> datetime | None:
    """Cuándo toca el siguiente recordatorio del calendario, sin contar "Remind me
    later". None = el calendario se agotó."""
    calendario = rojos.calendario()
    manana = rojos.activo("rojos_recordatorio_manana")
    publicado, ultimo = aviso["publicado_at"], aviso["ultimo_recordatorio_at"]
    numero = aviso["recordatorios"]
    final = _final(aviso, manana)
    if numero >= _total(calendario, manana):
        return None
    if final is not None and ultimo is not None and ultimo >= final:
        # Ya salió uno en la mañana siguiente o después (el de las dos horas cayó fuera
        # de horas y se juntó con el de la mañana): ese fue el último.
        return None
    if numero >= len(calendario):
        return final
    toca = publicado + timedelta(minutes=calendario[numero])
    if numero > 0 and ultimo is not None:
        # Los que esperaron a que abriera el horario no salen uno detrás de otro: entre
        # dos seguidos pasa al menos lo que los separa en el calendario.
        toca = max(toca, ultimo + timedelta(minutes=calendario[numero] - calendario[numero - 1]))
    toca = rojos.proxima_apertura(toca)
    return min(toca, final) if final is not None else toca


def _pausa(aviso: dict) -> datetime | None:
    """Hasta cuándo dura un "Remind me later" que todavía no ha tenido su recordatorio,
    o None si no hay ninguno pendiente."""
    hasta = aviso["pospuesto_hasta"]
    referencia = aviso["ultimo_recordatorio_at"] or aviso["publicado_at"]
    return hasta if hasta is not None and hasta > referencia else None


def siguiente(aviso: dict) -> datetime | None:
    """Cuándo toca el siguiente recordatorio de un aviso (una fila de `rojos.abiertos`),
    en UTC y ya dentro del horario. None = no le queda ninguno: se agotó el calendario y
    no hay un "Remind me later" pendiente."""
    toca = _del_calendario(aviso)
    pausa = _pausa(aviso)
    if pausa is None:
        return toca
    fin_de_pausa = rojos.proxima_apertura(pausa)
    return fin_de_pausa if toca is None else max(toca, fin_de_pausa)


def marca() -> datetime | None:
    """Desde cuándo cuentan los avisos: la última vez que se tocó el interruptor de los
    recordatorios (`config.updated_at`, la regla de "lo viejo no se anuncia" de
    `seguimiento_canal.desde_ts`). None si el interruptor no existe: sin marca no cuenta
    nada. Lanza si la base falla."""
    fila = db.fetch_one("select updated_at from config where key = %s", (INTERRUPTOR,))
    return fila["updated_at"] if fila else None


def _con_retraso(toca: datetime, ahora: datetime) -> bool:
    """Si algo que tocaba en `toca` lleva ya más de `MAX_RETRASO_HORAS` de horario de
    trabajo sin salir."""
    if toca >= ahora - timedelta(hours=MAX_RETRASO_HORAS):
        # Ni contando la noche como trabajo llega al tope: no hace falta mirar más.
        return False
    return rojos.tras_horas_de_trabajo(toca, MAX_RETRASO_HORAS) < ahora


def _vigente(aviso: dict, ahora: datetime, desde: datetime | None) -> datetime | None:
    """Cuándo toca el siguiente recordatorio de un aviso al que TODAVÍA se le recuerda;
    None si ya no: se agotó su calendario, salió antes de `desde` (`marca`), o lo que le
    toca lleva demasiado retraso (`_con_retraso`)."""
    if desde is None or aviso["publicado_at"] < desde:
        return None
    toca = siguiente(aviso)
    if toca is None or _con_retraso(toca, ahora):
        return None
    return toca


def agotado(aviso: dict, ahora: datetime | None = None, desde: datetime | None = None) -> bool:
    """Si a este aviso ya no le va a salir ningún recordatorio: se agotó su calendario
    o, con `ahora` y `desde` (`marca`), se quedó fuera por viejo (`_vigente`)."""
    if ahora is None:
        return siguiente(aviso) is None
    return _vigente(aviso, ahora, desde) is None


def _es_ultimo(aviso: dict, ahora: datetime) -> bool:
    """Si el recordatorio que sale ahora es el último del calendario."""
    despues = {
        **aviso,
        "recordatorios": aviso["recordatorios"] + 1,
        "ultimo_recordatorio_at": ahora,
    }
    return _del_calendario(despues) is None


# ---------------------------------------------------------------------------------
# Los textos
# ---------------------------------------------------------------------------------


def lleva(desde: datetime, ahora: datetime) -> str:
    """Cuánto tiempo ha pasado, para leerlo de un vistazo: "35 minutes", "2 hours",
    "3 days"."""
    minutos = max(0, int((ahora - desde).total_seconds() // 60))
    if minutos < 60:
        return f"{minutos} minute{'s' if minutos != 1 else ''}"
    horas = minutos // 60
    if horas < 48:
        return f"{horas} hour{'s' if horas != 1 else ''}"
    return f"{horas // 24} days"


def quien(aviso: dict) -> str | None:
    """`*Nombre* (Empresa)`, escapado y recortado como en las tarjetas; None si el aviso
    no tiene ficha o la ficha no tiene nombre."""
    nombre = (aviso.get("full_name") or "").strip()
    if not nombre:
        return None
    empresa = _escape_and_cap(aviso.get("company_name"), COMPANY_CHARS)
    return f"*{_escape_and_cap(nombre, NAME_CHARS)}*" + (f" ({empresa})" if empresa else "")


def _nombres(avisos: list[dict]) -> str:
    """A quién nombra un mensaje del hilo: "*Ada* (Acme)", "*Ada* (Acme) and *Bo*", o
    "this alert" si nadie tiene nombre."""
    # Por orden alfabético: el mismo mensaje dice siempre lo mismo.
    nombres = sorted({n for n in map(quien, avisos) if n})
    if not nombres:
        return ""
    visibles, resto = nombres[:MAX_NOMBRES], len(nombres) - MAX_NOMBRES
    if resto > 0:
        return ", ".join(visibles) + f" and {resto} more"
    if len(visibles) == 1:
        return visibles[0]
    return ", ".join(visibles[:-1]) + " and " + visibles[-1]


def texto_recordatorio(avisos: list[dict], ahora: datetime, ultimo: bool = False) -> str:
    """El recordatorio: corto, etiqueta a AG (`prioridad.mencion`, la misma etiqueta
    que lleva lo rojo), dice quién es y cuánto lleva abierto el aviso."""
    etiqueta = prioridad.mencion(prioridad.AHORA)
    tiempo = lleva(min(a["publicado_at"] for a in avisos), ahora)
    nombres = _nombres(avisos)
    if nombres:
        verbo = "is" if len({n for n in map(quien, avisos) if n}) == 1 else "are"
        cuerpo = f"{nombres} {verbo} still waiting. This alert has been open for {tiempo}."
    else:
        cuerpo = f"This alert has been open for {tiempo} and nobody has acted on it."
    texto = f"⏰ {etiqueta} {cuerpo}" if etiqueta else f"⏰ {cuerpo}"
    return f"{texto}\n_{ULTIMO}_" if ultimo else texto


def bloques_recordatorio(avisos: list[dict], ahora: datetime, ultimo: bool = False) -> list[dict]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": texto_recordatorio(avisos, ahora, ultimo)},
        },
        {
            "type": "actions",
            "block_id": BLOQUE_BOTON,
            "elements": [
                {
                    "type": "button",
                    "action_id": ACTION_ID,
                    "text": {"type": "plain_text", "text": ETIQUETA_POSPONER},
                    "value": avisos[0]["id"],
                }
            ],
        },
    ]


def texto_escalado(avisos: list[dict], a_quien: str, ahora: datetime) -> str:
    tiempo = lleva(min(a["publicado_at"] for a in avisos), ahora)
    nombres = _nombres(avisos)
    sobre = f" about {nombres}" if nombres else ""
    return (
        f"🚨 <@{a_quien}> heads-up: this ACT NOW alert{sobre} has been open for {tiempo} "
        "with no action. Can you step in?"
    )


# ---------------------------------------------------------------------------------
# La pasada
# ---------------------------------------------------------------------------------


def _registrar(accion: str, payload: dict) -> None:
    try:
        ledger.record_action(accion, payload)
    except Exception:
        logger.exception("recordatorios: no se pudo registrar %s en el ledger", accion)


def _con_hilo(aviso: dict) -> bool:
    """Si este aviso admite seguimiento en algún sitio. Lo de los mensajes directos solo
    si su mensaje vive en el canal privado: la regla está en `rojos.hilo_de`."""
    try:
        return rojos.hilo_de(aviso) is not None
    except Exception:
        logger.exception("recordatorios: no se pudo saber dónde va el hilo; no se publica")
        return False


def _por_mensaje(avisos: list[dict]) -> list[list[dict]]:
    grupos: dict[tuple[str, str], list[dict]] = {}
    for aviso in avisos:
        grupos.setdefault((aviso["channel_id"], aviso["message_ts"]), []).append(aviso)
    return list(grupos.values())


def _soltar_pausa(aviso: dict) -> None:
    """Un recordatorio que se da por mandado tras fallar tres veces se lleva también su
    "Remind me later": si no, esa pausa lo pediría otra vez en cada pasada."""
    if _pausa(aviso) is not None and (
        aviso["recordatorio_intentos"] + 1 >= rojos.MAX_INTENTOS_RECORDATORIO
    ):
        rojos.posponer(aviso["id"], aviso["ultimo_recordatorio_at"] or aviso["publicado_at"])


def _sin_contestar(avisos: list[dict], reader) -> list[dict]:
    """Lo último antes de insistir: pregunta a Slack, en vivo, si AG ya contestó en el
    club al mensaje que causó cada aviso (`seguimiento_canal.contestado`: escribió
    después, o reaccionó). Los que sí se cierran (`respuesta_detectada`) y no se
    devuelven. Solo LEE del club. Sin lector, sin origen conocido o ante cualquier duda
    o fallo, el aviso se queda como estaba: sigue abierto y se le recuerda. No lanza."""
    if reader is None or not avisos:
        return avisos
    try:
        origenes = rojos.origenes(aviso["id"] for aviso in avisos)
        if not origenes:
            return avisos
        dueno = reader.owner_id()
    except Exception:
        logger.exception("recordatorios: no se pudo comprobar en vivo; se recuerda igual")
        return avisos
    quedan = []
    for aviso in avisos:
        origen = origenes.get(aviso["id"])
        contesto = False
        if origen is not None:
            try:
                pendiente = seguimiento_canal.Pendiente(
                    tipo=seguimiento_canal.MENCION if origen["suelta"] else seguimiento_canal.HILO,
                    channel_id=origen["channel_id"],
                    clave_ts=origen["clave_ts"],
                    ts=origen["ts"],
                    en_hilo=bool(origen["en_hilo"]),
                )
                contesto = seguimiento_canal.contestado(reader, dueno, pendiente) is True
            except Exception:
                logger.exception("recordatorios: la comprobación en vivo falló; se recuerda")
        if contesto and rojos.cerrar_de_mensaje(
            aviso["channel_id"],
            aviso["message_ts"],
            rojos.RESPUESTA_DETECTADA,
            prospect_id=aviso["prospect_id"],
        ):
            continue
        quedan.append(aviso)
    return quedan


def _recordar(grupo: list[dict], ahora: datetime, desde: datetime | None, reader=None) -> int:
    """Publica, si toca, el recordatorio de un mensaje. Devuelve 1 si salió."""
    vencidos = []
    for aviso in grupo:
        toca = _vigente(aviso, ahora, desde)
        if toca is not None and toca <= ahora and aviso["recordatorio_reservado_at"] is None:
            vencidos.append(aviso)
    vencidos = _sin_contestar(vencidos, reader)
    reservados = [aviso for aviso in vencidos if rojos.reservar_recordatorio(aviso, ahora)]
    if not reservados:
        return 0
    try:
        ultimo = all(_es_ultimo(aviso, ahora) for aviso in reservados)
        ts = rojos.publicar_en_hilo(
            reservados[0],
            bloques_recordatorio(reservados, ahora, ultimo),
            # La notificación del móvil: sin nombres, como el resumen del día.
            f"Reminder: a red alert has been open for "
            f"{lleva(min(a['publicado_at'] for a in reservados), ahora)}",
        )
        if ts is None:
            raise slack_writer.DestinoNoDisponible("el aviso no admite seguimiento")
    except Exception as exc:
        # Slack no lo aceptó (o el hilo dejó de valer entre medias): se suelta la
        # reserva y la pasada siguiente lo reintenta, hasta el tope de intentos.
        logger.exception("recordatorios: no se pudo publicar (%s)", type(exc).__name__)
        for aviso in reservados:
            _soltar_pausa(aviso)
            rojos.liberar_recordatorio(aviso["id"])
        _registrar(ACCION_FALLIDO, {"avisos": len(reservados), "motivo": type(exc).__name__})
        return 0
    for aviso in reservados:
        rojos.confirmar_recordatorio(aviso["id"], ts, ahora)
    _registrar(
        ACCION_RECORDATORIO,
        {
            "avisos": len(reservados),
            "numero": max(a["recordatorios"] for a in reservados) + 1,
            "ultimo": ultimo,
        },
    )
    return 1


def _horas_de_escalado() -> int:
    horas = rojos.ajuste("rojos_escalar_horas")
    return horas if horas >= 1 else rojos.DEFECTOS["rojos_escalar_horas"]  # type: ignore[return-value]


def _toca_escalar(aviso: dict, ahora: datetime, desde: datetime | None, horas: int) -> bool:
    """Si a este aviso ya le toca el escalado. "Sin tocar" es: abierto, posterior a la
    marca del interruptor, con al menos un recordatorio ya mandado en una pasada
    ANTERIOR (`aviso` es la fila leída antes de recordar: nunca se escala en la misma
    pasada que el primer recordatorio), cumplidas `horas` de horario de trabajo desde
    que salió, sin demasiado retraso (`_con_retraso`) y sin un "Remind me later" en
    marcha."""
    if desde is None or aviso["publicado_at"] < desde or aviso["recordatorios"] < 1:
        return False
    if aviso["pospuesto_hasta"] is not None and aviso["pospuesto_hasta"] > ahora:
        return False
    toca = rojos.tras_horas_de_trabajo(aviso["publicado_at"], horas)
    return toca <= ahora and not _con_retraso(toca, ahora)


def _escalar(grupo: list[dict], ahora: datetime, desde: datetime | None, reader=None) -> int:
    """El escalado de un mensaje, si ya toca: etiqueta a la segunda persona en el hilo y,
    si está encendido, manda el SMS. Devuelve cuántas cosas salieron (0 a 2)."""
    a_quien = rojos.persona_a_escalar()
    con_sms = rojos.activo("rojos_escalar_sms")
    if a_quien is None and not con_sms:
        return 0
    horas = _horas_de_escalado()
    viejos = [
        aviso
        for aviso in grupo
        if _toca_escalar(aviso, ahora, desde, horas)
        and (
            (a_quien is not None and aviso["escalado_at"] is None)
            or (con_sms and aviso["sms_at"] is None)
        )
    ]
    # Solo se pregunta a Slack por lo que de verdad iba a escalarse ahora.
    viejos = _sin_contestar(viejos, reader)
    hechos = 0
    if a_quien is not None:
        mios = [
            aviso
            for aviso in viejos
            if aviso["escalado_at"] is None and rojos.reservar_escalado(aviso["id"], ahora=ahora)
        ]
        if mios:
            texto = texto_escalado(mios, a_quien, ahora)
            try:
                ts = rojos.publicar_en_hilo(
                    mios[0],
                    [{"type": "section", "text": {"type": "mrkdwn", "text": texto}}],
                    f"A red alert has been open for {lleva(mios[0]['publicado_at'], ahora)}",
                )
            except Exception as exc:
                # El escalado ya está gastado y no se deshace: mejor uno de menos que
                # etiquetar dos veces a alguien.
                logger.exception("recordatorios: no se pudo escalar (%s)", type(exc).__name__)
                ts = None
            if ts is not None:
                hechos += 1
                _registrar(ACCION_ESCALADO, {"avisos": len(mios), "via": "slack"})
    if con_sms:
        for aviso in viejos:
            # Sin ficha no hay a quién apuntárselo; lo de los mensajes directos no sale
            # de su canal privado, y un SMS no lo es; y sin sitio en el tope diario del
            # SMS no se gasta el escalado.
            if aviso["sms_at"] is not None or not aviso["prospect_id"] or aviso["de_dms"]:
                continue
            if not sms.escalado_disponible(ahora):
                break
            if not rojos.reservar_escalado(aviso["id"], sms=True, ahora=ahora):
                continue
            try:
                enviado = sms.enviar_escalado(aviso, lleva(aviso["publicado_at"], ahora), now=ahora)
            except Exception as exc:
                logger.exception("recordatorios: el SMS de escalado falló (%s)", type(exc).__name__)
                enviado = False
            if enviado:
                hechos += 1
                _registrar(ACCION_ESCALADO, {"avisos": 1, "via": "sms"})
    return hechos


def _pasada(ahora: datetime, reader=None) -> int:
    if not rojos.activo(INTERRUPTOR):
        return 0
    if not rojos.en_horario(ahora):
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        logger.warning("recordatorios de avisos rojos detenidos: %s", exc)
        return 0
    settings = load_settings()
    if not (settings.handoff_bot_token and settings.handoff_channel_id):
        logger.info("recordatorios sin configurar (faltan HANDOFF_SLACK_*), se omiten")
        return 0

    publicados = 0
    hilos = 0
    desde = marca()
    sin_tiempo = rojos.plazo()
    for grupo in _por_mensaje([aviso for aviso in rojos.abiertos() if _con_hilo(aviso)]):
        if hilos >= MAX_HILOS_POR_PASADA:
            logger.warning("recordatorios: tope de hilos por pasada; el resto espera")
            break
        try:
            salieron = _recordar(grupo, ahora, desde, reader) + _escalar(
                grupo, ahora, desde, reader
            )
        except Exception:
            # Un mensaje que falla no se lleva a los demás.
            logger.exception("recordatorios: un aviso falló; se sigue con los demás")
            salieron = 0
        if salieron:
            hilos += 1
            publicados += salieron
        if sin_tiempo():
            # Slack va lento o no contesta: el tope de hilos solo cuenta lo que sale, y
            # sin esto una pasada con muchos avisos tendría parado el bucle entero.
            logger.warning("recordatorios: se acabó el tiempo de la pasada; el resto espera")
            break
    return publicados


def pasada(ahora: datetime | None = None, reader=None) -> int:
    """Una pasada: los recordatorios y los escalados que tocan ahora. Devuelve cuántos
    mensajes salieron (hilo y SMS). Con `reader` (el lector del club, solo para LEER)
    se comprueba en vivo, antes de insistir, que AG no haya contestado ya. Nunca lanza:
    no puede tumbar el bucle ni costar ningún otro aviso."""
    try:
        return _pasada(ahora or datetime.now(UTC), reader)
    except Exception:
        logger.exception("recordatorios: fallo inesperado; se reintenta en la pasada siguiente")
        return 0


# ---------------------------------------------------------------------------------
# "Remind me later"
# ---------------------------------------------------------------------------------


def _minutos_de_pausa() -> int:
    minutos = rojos.ajuste("rojos_posponer_minutos")
    return minutos if minutos >= 1 else rojos.DEFECTOS["rojos_posponer_minutos"]  # type: ignore[return-value]


def hasta_cuando(ahora: datetime) -> datetime:
    """Hasta cuándo pospone un "Remind me later" pulsado ahora: `rojos_posponer_minutos`
    más tarde, o la siguiente apertura si eso cae fuera del horario (por la tarde, la
    mañana siguiente)."""
    return rojos.proxima_apertura(ahora + timedelta(minutes=_minutos_de_pausa()))


def _cuando(hasta: datetime) -> str:
    """`Tue 8:00 AM`, en la zona de Settings."""
    local = hasta.astimezone(rojos.zona())
    return f"{local:%a} {local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def _repintar(canal: str, message: object, nota: str) -> None:
    """Cambia el botón del recordatorio por una nota. El texto del recordatorio es el
    que ya estaba publicado. Un fallo aquí no deshace la pausa."""
    if not isinstance(message, dict) or not isinstance(message.get("ts"), str):
        return
    bloques = [
        b
        for b in (message.get("blocks") or [])
        if isinstance(b, dict) and b.get("type") != "actions"
    ]
    bloques.append({"type": "context", "elements": [{"type": "mrkdwn", "text": nota}]})
    try:
        slack_writer.update_card(canal, message["ts"], bloques, nota)
    except Exception as exc:
        logger.exception(
            "recordatorios: no se pudo repintar el recordatorio: %s", type(exc).__name__
        )


def _atender(payload: dict, action: dict, canal: str, ahora: datetime) -> bool:
    aviso = rojos.obtener(action.get("value"))
    if aviso is None:
        return False
    # El clic tiene que venir del canal donde vive el aviso, y del hilo de ese aviso: el
    # valor de un botón no pospone un aviso de otro sitio.
    if not isinstance(canal, str) or aviso["channel_id"].strip().upper() != canal.strip().upper():
        return False
    message = payload.get("message")
    hilo = message.get("thread_ts") if isinstance(message, dict) else None
    if hilo is not None and hilo != aviso["message_ts"]:
        # Otro hilo solo vale si el mensaje pulsado es el último recordatorio de este
        # aviso: la fila se mudó a un aviso más nuevo de la misma espera
        # (`rojos.registrar`) y su recordatorio se quedó en el hilo de antes.
        pulsado = message.get("ts") if isinstance(message, dict) else None
        if not pulsado or pulsado != aviso["ultimo_recordatorio_ts"]:
            return False

    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    abiertas = [
        fila
        for fila in rojos.de_mensaje(aviso["channel_id"], aviso["message_ts"])
        if fila["estado"] == rojos.ABIERTO
    ]
    hasta = hasta_cuando(ahora)
    pospuestas = [fila for fila in abiertas if rojos.posponer(fila["id"], hasta)]
    if not pospuestas:
        # Ya lo atendieron (o caducó) con el recordatorio todavía a la vista.
        _repintar(canal, message, NOTA_CERRADO)
        return False
    _registrar(
        ACCION_POSPUESTO,
        {
            "avisos": len(pospuestas),
            "hasta": hasta.isoformat(),
            "usuario_id": user.get("id") if isinstance(user.get("id"), str) else None,
        },
    )
    nota = NOTA_POSPUESTO.format(cuando=_cuando(hasta))
    quien_pulso = user.get("id")
    if isinstance(quien_pulso, str) and prioridad.USUARIO_SLACK.match(quien_pulso):
        nota += f" · by <@{quien_pulso}>"
    _repintar(canal, message, nota)
    return True


def atender_boton(payload: dict, action: dict, canal: str, ahora: datetime | None = None) -> bool:
    """El clic en "Remind me later". Pospone los avisos abiertos de ese mensaje (todos:
    el recordatorio era uno para todos) y cambia el botón por una nota con la hora.
    True si algo quedó pospuesto. Lo llama `web/app.py`, que ya comprobó la firma y el
    canal. Nunca lanza, y vale con el interruptor apagado: un botón ya publicado tiene
    que seguir contestando."""
    try:
        return _atender(payload, action, canal, ahora or datetime.now(UTC))
    except Exception:
        logger.exception("recordatorios: no se pudo atender 'Remind me later'")
        return False


# ---------------------------------------------------------------------------------
# "Red, still open" en el resumen del día
# ---------------------------------------------------------------------------------


def filas_sin_atender(ahora: datetime | None = None) -> list[dict]:
    """Los avisos rojos abiertos (filas de `rojos.abiertos`) a los que ya no les va a
    salir ningún recordatorio: se agotó su calendario, o se quedaron fuera por viejos
    (`_vigente`). Solo los que tienen ficha y admiten seguimiento en algún sitio: un
    aviso `de_dms` cuyo mensaje no vive en el canal privado no está. Vacío con los
    recordatorios apagados. Nunca lanza."""
    try:
        if not rojos.activo(INTERRUPTOR):
            return []
        momento = ahora or datetime.now(UTC)
        desde = marca()
        return [
            aviso
            for aviso in rojos.abiertos()
            if aviso["prospect_id"] and agotado(aviso, momento, desde) and _con_hilo(aviso)
        ]
    except Exception:
        logger.exception("recordatorios: no se pudo leer lo rojo sin atender; sale sin marca")
        return []


def sin_atender(ahora: datetime | None = None) -> tuple[set[str], set[str]]:
    """Las personas con un aviso rojo abierto al que ya no le queda ningún recordatorio
    (`filas_sin_atender`): `(las de avisos de canal, las de avisos de mensajes
    directos)`, por id de ficha. El resumen del día marca sus líneas como "red, still
    open": las primeras en lo que va al canal principal, las segundas solo en la parte
    privada. Nunca lanza."""
    publicas: set[str] = set()
    privadas: set[str] = set()
    for aviso in filas_sin_atender(ahora):
        (privadas if aviso["de_dms"] else publicas).add(aviso["prospect_id"])
    return publicas, privadas
