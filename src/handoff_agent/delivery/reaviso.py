"""Alguien ya contactado que vuelve con una necesidad nueva (punto 10, 0055 y 0058).

AG marca "Contacted" a una persona y, días después, esa persona escribe en el club que
necesita otra cosa. Hasta ahora eso podía perderse: si ya había salido una alerta suya
en los últimos `alertas_dias_misma_persona` días, la señal nueva se omitía
(`same_person_window`), y si salía, salía como cualquier otra, sin decir que ya se había
hablado con ella. Este módulo decide cuándo esa señal es un **reaviso**: vuelve como
aviso rojo (ACT NOW) y con su historia delante -- cuándo se la contactó y cómo quedó.

Qué es un reaviso, entero. Tienen que cumplirse TODAS:

1. `rojos_reaviso_activo` encendido, las marcas de prioridad encendidas y el registro de
   avisos rojos encendido. Un reaviso es, por definición, un aviso rojo apuntado: sin
   marca o sin registro no hay nada que hacer distinto y la señal sigue las reglas de
   siempre.
2. La persona tiene ficha y el sistema la da por contactada (`contactado` o `cliente`),
   y se sabe CUÁNDO: alguien pulsó "Contacted" sobre ella (`rojos.historial`). A quien
   se marcó desde el panel, sin pulsación, no se le puede poner fecha y no vuelve.
3. El mensaje de la señal es POSTERIOR a ese contacto. Lo que dijo antes ya se atendió.
4. La señal se detectó con confianza alta o media. Una duda del detector no vuelve a
   poner en rojo a nadie.
5. Desde el contacto no ha salido ya ninguna alerta de señal suya. Si salió, esa era la
   necesidad nueva y ya se avisó: lo que venga detrás es la regla de siempre.
6. No ha vuelto ya dentro de la ventana (`rojos_reaviso_dias`): como mucho un reaviso
   por persona y ventana, aunque en medio la vuelvan a marcar contactada.

Lo que NO cambia, a propósito: una señal sigue saliendo una sola vez (la reserva de
`signals/alertas.py`), una persona sigue saliendo una vez por hilo, el tope diario de
alertas cuenta igual, y a un descartado o a alguien en modo de pruebas no se le avisa.
Lo único que un reaviso se salta es `alertas_dias_misma_persona`, y solo cuando todas
las alertas de esa ventana son anteriores al contacto (la condición 5).

Aquí no se publica nada ni se lee texto de ningún mensaje: solo se decide (`de`), se
escribe la línea de la historia (`linea`, texto fijo nuestro y fechas) y se apunta
(`anotar`). Nada de esto lanza: ante cualquier fallo no hay reaviso y la señal sigue el
camino de siempre.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .. import db, db_config, ledger
from . import prioridad, rojos

logger = logging.getLogger(__name__)

# Una fila en el ledger por reaviso publicado: la segunda prueba de que esa persona ya
# volvió dentro de la ventana, por si la fila de `avisos_rojos` no llegó a escribirse.
ACCION = "reaviso_publicado"
CLAVE_DIAS = "rojos_reaviso_dias"
DIAS = 7
# Con qué confianza del detector vuelve alguien (`signals/detector.py`).
CONFIANZAS = ("alta", "media")
# El nivel de un reaviso. Las reglas de nivel viven en `prioridad.py`, y esta es la
# única que vive fuera: no depende del tipo de aviso sino de la historia de la persona,
# y `prioridad.nivel` no la conoce. Quien ya fue contactado y muestra una necesidad
# nueva es lo más caliente que hay.
NIVEL = prioridad.AHORA
# Lo que se añade a la notificación del móvil.
RESUMEN = "contacted before"
# Si la línea no se puede escribir (no debería), la historia se queda en esto.
LINEA_MINIMA = "🔁 *Contacted before* · back with a new need"


@dataclass(frozen=True)
class Vuelta:
    """La historia de alguien que vuelve: cuándo se le contactó y cómo quedó (uno de
    `rojos.RESULTADOS`, o None si nadie lo dijo)."""

    contactado_at: datetime
    resultado: str | None = None
    resultado_at: datetime | None = None


def dias() -> int:
    """La ventana del reaviso. Un valor que no vale es el de por omisión."""
    try:
        valor = db_config.value(CLAVE_DIAS, DIAS)
    except Exception:
        logger.exception("reaviso: no se pudo leer %s; se usa %d", CLAVE_DIAS, DIAS)
        return DIAS
    return valor if isinstance(valor, int) and not isinstance(valor, bool) and valor >= 1 else DIAS


def _momento(ts: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(str(ts)), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _alertada_desde(slack_user_id: str, desde: datetime) -> bool:
    """¿Salió (o está saliendo) una alerta de señal de esta persona desde `desde`?"""
    return (
        db.fetch_one(
            "select 1 as hay from message_signals ms "
            "join slack_messages sm on sm.channel_id = ms.channel_id and sm.ts = ms.ts "
            "where sm.user_id = %s and ms.alerta_estado in ('reservada', 'publicada') "
            "and ms.alerta_at >= %s limit 1",
            (slack_user_id, desde),
        )
        is not None
    )


def _ya_volvio(prospect_id: str, desde: datetime) -> bool:
    """¿Ya hubo un reaviso de esta persona desde `desde`? Lo dicen dos sitios y basta
    uno: su fila en `avisos_rojos` y la del ledger."""
    return (
        db.fetch_one(
            """
            select 1 as hay
             where exists (select 1 from avisos_rojos
                            where prospect_id = %(p)s::uuid and reaviso
                              and publicado_at >= %(desde)s)
                or exists (select 1 from agent_actions
                            where prospect_id = %(p)s::uuid and action = %(accion)s
                              and created_at >= %(desde)s)
            """,
            {"p": prospect_id, "desde": desde, "accion": ACCION},
        )
        is not None
    )


def _de(persona: dict | None, senal: dict, ahora: datetime) -> Vuelta | None:
    if not rojos.activo("rojos_reaviso_activo"):
        return None
    if not persona or not persona.get("id") or not persona.get("slack_user_id"):
        return None
    if persona.get("state") not in prioridad.ESTADOS_CALIENTES:
        return None
    if senal.get("confianza") not in CONFIANZAS:
        return None
    if not (prioridad.activa() and rojos.activo("rojos_registro_activo")):
        return None
    dicho = _momento(senal.get("ts"))
    if dicho is None:
        return None

    historia = rojos.historial(persona["id"])
    contactado = historia.get("contactado_at")
    if not isinstance(contactado, datetime) or dicho <= contactado:
        return None
    if _alertada_desde(persona["slack_user_id"], contactado):
        return None
    if _ya_volvio(str(persona["id"]), ahora - timedelta(days=dias())):
        return None

    resultado = historia.get("resultado")
    cuando = historia.get("resultado_at")
    return Vuelta(
        contactado_at=contactado,
        resultado=resultado if resultado in rojos.RESULTADOS else None,
        resultado_at=cuando if isinstance(cuando, datetime) else None,
    )


def de(persona: dict | None, senal: dict, ahora: datetime | None = None) -> Vuelta | None:
    """La historia de esta persona si su señal es un reaviso, o None si no lo es.

    `persona` es su fila de `prospects` (o None, sin ficha) y `senal` la señal pendiente
    de `signals/alertas.py` (`ts`, `confianza`). Las condiciones están en la cabecera
    del módulo. **Nunca lanza**: si algo falla no hay reaviso, y la señal sigue las
    reglas de siempre."""
    try:
        return _de(persona, senal, ahora or datetime.now(UTC))
    except Exception:
        logger.exception("reaviso: no se pudo decidir; la señal sigue las reglas de siempre")
        return None


def _fecha(momento: datetime, ahora: datetime) -> str:
    """ "Dec 3", o "Dec 3, 2025" si no es de este año. En `zona_horaria`."""
    local, hoy = momento.astimezone(rojos.zona()), ahora.astimezone(rojos.zona())
    texto = f"{local:%b} {local.day}"
    return texto if local.year == hoy.year else f"{texto}, {local.year}"


def _hace(momento: datetime, ahora: datetime) -> str:
    zona = rojos.zona()
    n = (ahora.astimezone(zona).date() - momento.astimezone(zona).date()).days
    if n <= 0:
        return "today"
    return "yesterday" if n == 1 else f"{n} days ago"


def linea(vuelta: Vuelta, ahora: datetime | None = None) -> str:
    """La historia, en una línea y en inglés, para la tarjeta:

    `🔁 *Contacted before* · marked Contacted on Dec 3 (12 days ago) · last outcome:
    *Waiting on their reply* (Dec 5)`

    Sin resultado dicho, `· no outcome recorded`. Todo es texto fijo de este módulo y
    fechas: nada de aquí lo escribió un tercero. Nunca lanza."""
    try:
        momento = ahora or datetime.now(UTC)
        cuando = _fecha(vuelta.contactado_at, momento)
        hace = _hace(vuelta.contactado_at, momento)
        partes = ["🔁 *Contacted before*", f"marked Contacted on {cuando} ({hace})"]
        etiqueta = rojos.ETIQUETAS_RESULTADO.get(vuelta.resultado or "")
        if etiqueta:
            dia = f" ({_fecha(vuelta.resultado_at, momento)})" if vuelta.resultado_at else ""
            partes.append(f"last outcome: *{etiqueta}*{dia}")
        else:
            partes.append("no outcome recorded")
        return " · ".join(partes)
    except Exception:
        logger.exception("reaviso: no se pudo escribir la historia; sale la línea mínima")
        return LINEA_MINIMA


def anotar(prospect_id: object, senal_id: object = None) -> None:
    """Apunta en el ledger que esta persona volvió. Lo llama quien publicó, después de
    publicar. Nunca lanza."""
    try:
        ledger.record_action(
            ACCION, {"senal_id": str(senal_id) if senal_id else None}, prospect_id=str(prospect_id)
        )
    except Exception:
        logger.exception("reaviso: no se pudo apuntar en el ledger el reaviso de %s", prospect_id)
