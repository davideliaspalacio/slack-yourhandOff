"""El resumen de cada noche durante un evento (migración 0049).

AG lo aprobó con estas palabras: "Daily recap during the retreat. One message each
evening: who you talked to, what they said, and who's left from your Top 20."

Por cada lista de evento activa (`listas_evento`, 0042), un mensaje al día en el canal de
tarjetas de Handoff, con el bot de Handoff (nunca en el Founders Club), a partir de
`resumen_evento_hora` en `zona_horaria`. Solo lee de la base: lo que el equipo marcó y
apuntó en el panel.

Qué dice
--------

- **Talked to today**: con quién se habló en el tramo de este resumen (su marca
  "Mark as talked" cae en el tramo, o se le apuntó una nota en él), con sus notas de ese
  tramo citadas en corto. Quien tiene la marca deshecha no sale.
- **Still to find from your Top 20**: los del Top 20 con los que aún no se ha hablado,
  con su puntuación. El Top 20 es el mismo del panel, con la misma regla (`_top`).
- Los totales y un enlace a la lista en el panel.

Qué es "hoy"
------------

El tramo de un resumen va desde donde cortó el de ayer hasta el instante en que sale
este (`resumenes_evento.hasta`). Así lo que se habla después de que salga el mensaje --
la cena, las copas -- no se pierde: sale en el de mañana, marcado "last night". Un día
cuyo resumen falló o no llegó a decidirse (el worker parado) no corta el tramo: lo suyo
sale en el siguiente, marcado "earlier", hasta tres días atrás. El primer día de una
lista el tramo empieza a la medianoche de hoy en `zona_horaria`.

Sin movimiento no hay mensaje
-----------------------------

Si en el tramo nadie fue marcado ni se apuntó ninguna nota, no se publica y el día queda
cerrado (`vacio`). Antes y después del retiro no hay movimiento, así que esto se queda
callado sin que nadie tenga que apagarlo.

Sin duplicar
------------

- **Se reserva antes de publicar** (`resumenes_evento`, una fila por lista y día): dos
  workers, o un reinicio, chocan con la clave primaria y solo uno publica.
- **Si Slack falla** se reintenta en la pasada siguiente, hasta `MAX_INTENTOS`; si el
  worker muere a medias, ese día no hay resumen de esa lista, que es mejor que dos.
- Respeta el kill switch y el tope mensual, como el resto de la entrega.

Todo es por reglas, sin modelo, y nada de esto lanza: el bucle no puede caerse por un
resumen. Las notas las teclea el equipo y los nombres salen de perfiles ajenos: todo se
escapa y se recorta antes de llegar a Slack.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db, db_config, guards, ledger
from ..config import load_settings
from . import prioridad, slack_writer
from .card import NUM_CHARS, _escape_and_cap, _escape_mrkdwn, _safe_number, _trim_escaped
from .resumen_prioridad import _enlace_panel, _secciones

logger = logging.getLogger(__name__)

ACCION_PUBLICADO = "resumen_evento_publicado"
ACCION_FALLIDO = "resumen_evento_fallido"
ACCION_PARADA = "resumen_evento_parada"

# Valor por omisión, el mismo que la migración 0049 deja en config.
HORA = 20
# Los primeros de la lista: el mismo número que `TOP` en `panel/lib/evento.ts`.
TOP = 20
# Cuántas veces se intenta publicar el resumen de un día si Slack falla.
MAX_INTENTOS = 3
# Con cuántas personas habladas se pinta la línea; el resto se cuenta ("+3 more").
MAX_HABLADOS = 15
# Cuántas notas se citan por persona, y cuánto de cada una.
MAX_NOTAS = 2
NOTA_CHARS = 200
# Más cortos que en la tarjeta: aquí cada persona es una línea.
NOMBRE_CHARS = 80
EMPRESA_CHARS = 80
LISTA_CHARS = 80
# El cargo solo se pinta si es corto: "COO" sí, una biografía no.
CARGO_CHARS = 40

# Los asistentes en el orden del panel (`eventos/[id]/page.tsx`: `puntos` de mayor a
# menor y después `nombre`), ordenados por la base igual que allí.
_SQL_ASISTENTES = """
select slack_user_id, nombre, empresa, cargo, cargo_slack, estado, tipo, puntos, hablado_at
  from lista_asistentes_vista
 where lista_id = %s
 order by puntos desc, nombre asc, slack_user_id asc
"""

_SQL_NOTAS = """
select slack_user_id, texto
  from lista_notas
 where lista_id = %(lista)s and created_at > %(desde)s and created_at <= %(hasta)s
 order by created_at
"""


@dataclass(frozen=True)
class Resumen:
    """Lo que dice el resumen de una lista: ya calculado, sin pintar."""

    lista_id: str
    nombre: str
    dia: date
    # Con quién se habló en el tramo, en el orden en que se habló, cada uno con sus
    # notas del tramo: (fila de la vista, notas, "" o cuándo fue si no fue hoy).
    hablados: tuple[tuple[dict, tuple[str, ...], str], ...]
    # Los del Top 20 con los que aún no se ha hablado, en el orden del ranking.
    pendientes: tuple[dict, ...]
    # Cuántos del Top 20 hay en total (menos de 20 si la lista es corta).
    top: int
    total_hablados: int
    total: int


def _zona() -> ZoneInfo:
    return ZoneInfo(db_config.value("zona_horaria", "America/New_York"))


def activo() -> bool:
    return db_config.value("resumen_evento_activo", True) is True


def _top(filas: list[dict]) -> list[dict]:
    """El Top 20 del panel. Allí (`ListaEvento.tsx`) el puesto se cuenta sobre las filas
    de la vista en su orden, quedándose con las que pasan `enRanking`
    (`panel/lib/evento.ts`): `a.tipo === "prospecto" && a.estado !== "descartado"`. Un
    competidor, alguien del club, un cliente o un descartado no ocupan sitio; alguien
    sin ficha (estado nulo) sí cuenta. `filas` ya viene en ese orden."""
    return [f for f in filas if f["tipo"] == "prospecto" and f["estado"] != "descartado"][:TOP]


# Hasta cuántos días atrás se recoge lo que un resumen fallido dejó sin contar.
DIAS_ATRAS = 3


def _desde(lista_id: str, dia: date, zona: ZoneInfo) -> datetime:
    """Dónde empieza el tramo de hoy: donde cortó el último resumen que de verdad cerró
    su tramo (salió, o no había nada que contar). Un día que falló o que no llegó a
    decidirse —el worker caído, una parada— no corta: lo que se habló ese día sale en el
    siguiente, no se pierde. Como mucho se mira tres días atrás, y sin ningún resumen
    cerrado en esos días se empieza ahí, salvo el primer día de la lista, que empieza a
    la medianoche de hoy."""
    medianoche = datetime(dia.year, dia.month, dia.day, tzinfo=zona)
    ultimo = db.fetch_one(
        "select max(hasta) as hasta from resumenes_evento "
        "where lista_id = %s and dia < %s and estado in ('publicado', 'vacio') "
        "and hasta >= %s",
        (lista_id, dia, medianoche - timedelta(days=DIAS_ATRAS)),
    )
    if ultimo is not None and ultimo["hasta"] is not None:
        return ultimo["hasta"]
    # Ninguno cerró en esos días. Si la lista ya tenía resúmenes es que hubo un fallo o
    # un hueco, y se recoge lo de esos días; si nunca tuvo ninguno es su primer día.
    antes = db.fetch_one(
        "select 1 from resumenes_evento where lista_id = %s and dia < %s limit 1",
        (lista_id, dia),
    )
    return medianoche - timedelta(days=DIAS_ATRAS) if antes else medianoche


def resumen(lista: dict, ahora: datetime, zona: ZoneInfo) -> Resumen | None:
    """El resumen de una lista para el tramo que acaba en `ahora`, o None si en el tramo
    no hubo movimiento."""
    dia = ahora.astimezone(zona).date()
    desde = _desde(lista["id"], dia, zona)
    filas = db.fetch_all(_SQL_ASISTENTES, (lista["id"],))
    notas: dict[str, list[str]] = {}
    for nota in db.fetch_all(_SQL_NOTAS, {"lista": lista["id"], "desde": desde, "hasta": ahora}):
        notas.setdefault(nota["slack_user_id"], []).append(nota["texto"])

    def en_tramo(fila: dict) -> bool:
        # Sin la marca no se habló: quien la deshizo no sale aunque tenga una nota.
        if fila["hablado_at"] is None or fila["hablado_at"] > ahora:
            return False
        return fila["hablado_at"] > desde or fila["slack_user_id"] in notas

    hablados = sorted(
        (f for f in filas if en_tramo(f)), key=lambda f: (f["hablado_at"], f["slack_user_id"])
    )
    if not hablados:
        return None
    medianoche = datetime(dia.year, dia.month, dia.day, tzinfo=zona)
    top = _top(filas)
    return Resumen(
        lista_id=lista["id"],
        nombre=lista["nombre"],
        dia=dia,
        hablados=tuple(
            (
                f,
                tuple(notas.get(f["slack_user_id"], ())),
                # Se habló antes de hoy y aún no se había contado: anoche, después de que
                # saliera el resumen, o un día cuyo resumen no llegó a salir.
                ""
                if f["hablado_at"] >= medianoche or f["hablado_at"] <= desde
                else "last night"
                if f["hablado_at"] >= medianoche - timedelta(days=1)
                else "earlier",
            )
            for f in hablados
        ),
        pendientes=tuple(f for f in top if f["hablado_at"] is None),
        top=len(top),
        total_hablados=sum(1 for f in filas if f["hablado_at"] is not None),
        total=len(filas),
    )


# ---------------------------------------------------------------------------------
# Pintarlo
# ---------------------------------------------------------------------------------


def _empresa_visible(nombre: str | None) -> str | None:
    """Lo mismo que `empresaVisible` en `panel/lib/format.ts`: un nombre de empresa que
    en realidad es un trozo de enlace pegado en el título de Slack no se enseña."""
    n = (nombre or "").strip()
    if not n or "://" in n or "?" in n or "=" in n or n.lower().startswith("www."):
        return None
    if len(n) > 40 and not any(c.isspace() for c in n):
        return None
    return n


def _quien(fila: dict, con_cargo: bool = False) -> str:
    """`*Ada Ruiz* — Acme (COO)`. El nombre, la empresa y el cargo salen de perfiles
    ajenos: se escapan y se recortan."""
    texto = f"*{_escape_and_cap(fila['nombre'] or fila['slack_user_id'], NOMBRE_CHARS)}*"
    empresa = _escape_and_cap(_empresa_visible(fila["empresa"]), EMPRESA_CHARS)
    if empresa:
        texto += f" — {empresa}"
    cargo = " ".join((fila["cargo"] or fila["cargo_slack"] or "").split())
    if con_cargo and cargo and len(_escape_mrkdwn(cargo)) <= CARGO_CHARS:
        texto += f" ({_escape_mrkdwn(cargo)})"
    return texto


def _cita(texto: str) -> str:
    """Una nota, en una línea de cita de Slack. La tecleó el equipo: va en una sola
    línea (un salto la sacaría de la cita), escapada y recortada."""
    limpio = _escape_mrkdwn(" ".join(texto.split()))
    corto = _trim_escaped(limpio, NOTA_CHARS)
    return "> " + (corto.rstrip() + "…" if len(limpio) > len(corto) else corto)


def _linea_hablado(fila: dict, notas: tuple[str, ...], cuando: str) -> str:
    lineas = ["• " + _quien(fila, con_cargo=True) + (f" · _{cuando}_" if cuando else "")]
    lineas += [_cita(n) for n in notas[:MAX_NOTAS]]
    resto = len(notas) - MAX_NOTAS
    if resto > 0:
        lineas.append(f"> _+{resto} more note" + ("" if resto == 1 else "s") + "_")
    return "\n".join(lineas)


def _linea_pendiente(fila: dict) -> str:
    # Sin puntos (aún sin investigar, o sin nada que sumar) no se pinta un "score 0".
    puntos = _safe_number(fila["puntos"], NUM_CHARS) if fila["puntos"] else ""
    return "• " + _quien(fila) + (f" · score {puntos}" if puntos else "")


def _fecha(dia: date) -> str:
    return f"{dia:%a, %b} {dia.day}"


def bloques(r: Resumen, nivel: str | None = None) -> list[dict]:
    """Los bloques de Slack: la cabecera con la lista y el día, con quién se habló, quién
    queda del Top 20 y un pie con los totales y el enlace a la lista."""
    cabecera = prioridad.cabecera(
        f"🤝 *EVENT RECAP · {_escape_and_cap(r.nombre, LISTA_CHARS)}* · {_fecha(r.dia)}", nivel
    )
    hablados = [_linea_hablado(*h) for h in r.hablados[:MAX_HABLADOS]]
    resto = len(r.hablados) - len(hablados)
    if resto > 0:
        hablados.append(f"_+{resto} more not shown_")
    salida = _secciones(f"{cabecera}\n\n*Talked to today ({len(r.hablados)})*", hablados)

    if r.pendientes:
        salida += _secciones(
            f"*Still to find from your Top {TOP} ({len(r.pendientes)})*",
            [_linea_pendiente(f) for f in r.pendientes],
        )
    elif r.top:
        salida += _secciones(f"*Your Top {TOP}*", ["You have talked to all of them. ✅"])

    pie = f"Talked to {r.total_hablados} of {r.total} so far"
    if r.top:
        pie += f" · {r.top - len(r.pendientes)} of your Top {TOP}"
    panel = _enlace_panel(f"/eventos/{r.lista_id}", "Open the list")
    if panel:
        pie += f" · {panel}"
    salida.append({"type": "context", "elements": [{"type": "mrkdwn", "text": pie}]})
    return salida


def resumen_texto(r: Resumen) -> str:
    """El texto de la notificación del móvil: cuántos, nunca quién ni qué dijeron."""
    return (
        f"Event recap · {_escape_and_cap(r.nombre, LISTA_CHARS)}: talked to "
        f"{len(r.hablados)} today, {len(r.pendientes)} of your Top {TOP} still to find"
    )


# ---------------------------------------------------------------------------------
# Publicarlo: una vez por lista y día, reservando antes
# ---------------------------------------------------------------------------------


def _registrar(action: str, payload: dict) -> None:
    try:
        ledger.record_action(action, payload)
    except Exception:
        logger.exception("resumen de evento: no se pudo registrar %s en el ledger", action)


def _parada(exc: Exception, dia: date) -> None:
    """Una parada del sistema se anota una vez al día, no en cada pasada del bucle."""
    logger.warning("resumen de evento detenido: %s", exc)
    ya = db.fetch_one(
        "select 1 as hay from agent_actions where action = %s and payload->>'dia' = %s limit 1",
        (ACCION_PARADA, str(dia)),
    )
    if ya is None:
        _registrar(ACCION_PARADA, {"dia": str(dia), "motivo": f"{type(exc).__name__}: {exc}"})


def _pendientes_de_decidir(dia: date) -> list[dict]:
    """Las listas activas cuyo día todavía admite un intento: sin fila, o con una fila
    `fallido` a la que le quedan intentos."""
    return db.fetch_all(
        """
        select l.id::text as id, l.nombre
          from listas_evento l
          left join resumenes_evento r on r.lista_id = l.id and r.dia = %(dia)s
         where l.activa
           and (r.lista_id is null or (r.estado = 'fallido' and r.intentos < %(tope)s))
         order by l.created_at, l.id
        """,
        {"dia": dia, "tope": MAX_INTENTOS},
    )


def _cerrar_vacio(lista_id: str, dia: date, hasta: datetime) -> None:
    db.execute(
        "insert into resumenes_evento (lista_id, dia, estado, intentos, hasta) "
        "values (%s, %s, 'vacio', 0, %s) on conflict (lista_id, dia) do update "
        # Un día que falló y al reintentar ya no tiene nada que contar se cierra aquí,
        # en vez de volver a mirarse en cada pasada hasta medianoche.
        "set estado = 'vacio', hasta = excluded.hasta, actualizado_at = now() "
        "where resumenes_evento.estado = 'fallido'",
        (lista_id, dia, hasta),
    )


def _reservar(lista_id: str, dia: date, hasta: datetime) -> bool:
    """Se queda el día de esa lista ANTES de publicar. Una sola sentencia: si otro
    worker ya lo tiene, o ya salió, no devuelve fila y aquí no se publica nada. Solo un
    día `fallido` con intentos de sobra se puede volver a reservar."""
    return (
        db.fetch_one(
            """
            insert into resumenes_evento (lista_id, dia, estado, intentos, hasta)
            values (%(lista)s, %(dia)s, 'reservado', 1, %(hasta)s)
            on conflict (lista_id, dia) do update
                set estado = 'reservado',
                    intentos = resumenes_evento.intentos + 1,
                    hasta = excluded.hasta,
                    actualizado_at = now()
              where resumenes_evento.estado = 'fallido'
                and resumenes_evento.intentos < %(tope)s
            returning dia
            """,
            {"lista": lista_id, "dia": dia, "hasta": hasta, "tope": MAX_INTENTOS},
        )
        is not None
    )


def _publicar_lista(lista: dict, ahora: datetime, zona: ZoneInfo) -> bool:
    r = resumen(lista, ahora, zona)
    if r is None:
        _cerrar_vacio(lista["id"], ahora.astimezone(zona).date(), ahora)
        return False
    if not _reservar(r.lista_id, r.dia, ahora):
        return False

    # Para estar al tanto: nadie de la lista espera nada esta noche.
    nivel = prioridad.visible(prioridad.FYI)
    try:
        canal, ts = slack_writer.post_card(
            bloques(r, nivel), prioridad.resumen(resumen_texto(r), nivel)
        )
    except Exception as exc:
        logger.exception("resumen de evento: no se pudo publicar el de %s", r.lista_id)
        try:
            db.execute(
                "update resumenes_evento set estado = 'fallido', actualizado_at = now() "
                "where lista_id = %s and dia = %s and estado = 'reservado'",
                (r.lista_id, r.dia),
            )
        except Exception:
            # Se queda `reservado`: hoy ya no sale. Peor sería arriesgar un duplicado.
            logger.exception("resumen de evento: no se pudo liberar la reserva de %s", r.dia)
        _registrar(
            ACCION_FALLIDO,
            {"lista": r.lista_id, "dia": str(r.dia), "motivo": f"{type(exc).__name__}: {exc}"},
        )
        return False

    try:
        db.execute(
            "update resumenes_evento set estado = 'publicado', hablados = %s, pendientes = %s, "
            "channel_id = %s, message_ts = %s, actualizado_at = now() "
            "where lista_id = %s and dia = %s",
            (len(r.hablados), len(r.pendientes), canal, ts, r.lista_id, r.dia),
        )
    except Exception:
        # Ya salió a Slack: la fila se queda `reservado` y sigue bloqueando un segundo
        # resumen, que es lo que importa.
        logger.exception("resumen de evento: publicado (ts=%s) pero no se pudo anotar", ts)
    _registrar(
        ACCION_PUBLICADO,
        {
            "lista": r.lista_id,
            "dia": str(r.dia),
            "hablados": len(r.hablados),
            "pendientes": len(r.pendientes),
            "canal": canal,
            "ts": ts,
        },
    )
    return True


def _publicar(now: datetime | None) -> int:
    # El reloj de la base, que es el que fecha las marcas y las notas: con el del worker,
    # una marca hecha en el mismo segundo podría quedar fuera de hoy y de mañana.
    ahora = now or db.fetch_one("select now() as ahora")["ahora"]
    if not activo():
        return 0
    zona = _zona()
    local = ahora.astimezone(zona)
    if local.hour < db_config.value("resumen_evento_hora", HORA):
        return 0
    listas = _pendientes_de_decidir(local.date())
    if not listas:
        return 0
    try:
        guards.check_kill_switch()
        guards.check_monthly_budget()
    except (guards.KillSwitchActive, guards.MonthlyBudgetExceeded) as exc:
        _parada(exc, local.date())
        return 0

    settings = load_settings()
    if not (settings.handoff_bot_token and settings.handoff_channel_id):
        # Sin bot o sin canal no hay dónde publicar; el día no se gasta.
        logger.info("resumen de evento sin configurar (faltan HANDOFF_SLACK_*), se omite")
        return 0

    publicados = 0
    for lista in listas:
        try:
            publicados += _publicar_lista(lista, ahora, zona)
        except Exception:
            # Una lista que falla no se lleva a las demás.
            logger.exception("resumen de evento: la lista %s falló; se reintenta", lista["id"])
    return publicados


def publicar(now: datetime | None = None) -> int:
    """Publica el resumen de hoy de cada lista de evento a la que le toque. Devuelve
    cuántos mensajes salieron. Nunca lanza: un resumen no puede tumbar el bucle."""
    try:
        return _publicar(now)
    except Exception:
        logger.exception("resumen de evento: fallo inesperado; se reintenta en la pasada siguiente")
        return 0
