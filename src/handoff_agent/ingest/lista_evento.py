"""Listas de evento (0042): la gente de un canal de Slack, lista para investigar.

El panel crea la lista eligiendo un canal (p. ej. el del retiro de Cap Cana). En cada
pasada, por cada lista activa a la que le toca:

1. Lee el padrón del canal (`conversations.members`, de solo lectura) y lo reconcilia:
   quien entra se añade, quien se va deja de salir (`en_canal`), y nunca se borra nada
   -- las notas y el "hablé con esta persona" son lo que más vale de la lista.
2. Lee el perfil de quien aún no lo tiene (nombre y cargo), para que la lista se pueda
   leer antes de que termine el research. Con tope por pasada: son cientos de
   `users.info` y Slack limita el ritmo. Los bots, las cuentas borradas y la propia
   cuenta lectora se marcan `excluido` y no vuelven a preguntarse.
3. Encola el research de quien no tiene dossier, con el motivo `evento`: va detrás de
   lo demás en la cola y no publica tarjeta ni SMS (ver `queue.py` y `deliver.py`).

Nada de esto escribe en el Founders Club ni publica en el canal de Handoff. Una lista
que falla (canal archivado, la cuenta ya no está dentro) apunta su error en la fila y
no frena a las demás; la credencial caducada sí se propaga, porque la trata el bucle.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .. import db
from ..slack_client import SlackAuthFailed, SlackUnavailable, SlackUserNotFound
from . import queue

logger = logging.getLogger(__name__)

# Cada cuánto se vuelve a leer el padrón de una lista. El canal de un evento cambia
# poco; lo que corre prisa (perfiles y cola) se completa en cada pasada.
MINUTOS_ENTRE_PADRONES = 30
# Perfiles de Slack por pasada. `users.info` admite bastante más, pero el lector
# comparte el límite con todo lo demás que lee.
MAX_PERFILES_POR_PASADA = 20
MAX_ERROR = 300
MAX_FOTO = 500


@dataclass
class Resultado:
    listas: int = 0
    nuevos: int = 0
    perfiles: int = 0
    encolados: int = 0
    errores: list[str] = field(default_factory=list)


def _padron(lista: dict, reader, resultado: Resultado) -> None:
    miembros = sorted(reader.members(lista["slack_channel_id"]))
    if not miembros:
        # Un padrón vacío es casi siempre una lectura a medias: marcar a todos como
        # "fuera" vaciaría la lista. Se deja como está y se dice.
        raise SlackUnavailable("el padrón llegó vacío")
    resultado.nuevos += db.execute(
        """
        insert into lista_asistentes (lista_id, slack_user_id)
        select %s, unnest(%s::text[])
        on conflict (lista_id, slack_user_id) do nothing
        """,
        (lista["id"], miembros),
    )
    db.execute(
        "update lista_asistentes set en_canal = (slack_user_id = any(%s::text[])) "
        "where lista_id = %s and en_canal is distinct from (slack_user_id = any(%s::text[]))",
        (miembros, lista["id"], miembros),
    )
    db.execute(
        "update listas_evento set sincronizada_at = now(), error = null where id = %s",
        (lista["id"],),
    )


def _foto(url: str | None) -> str | None:
    """La dirección de la foto, si es una dirección https normal. Lo que no lo sea se
    queda fuera: acaba en un `src` del panel, que la vuelve a validar por su cuenta."""
    url = (url or "").strip()
    if not url.startswith("https://") or len(url) > MAX_FOTO or any(c.isspace() for c in url):
        return None
    return url


def _perfiles(reader, resultado: Resultado) -> None:
    pendientes = db.fetch_all(
        """
        select a.lista_id, a.slack_user_id
          from lista_asistentes a join listas_evento l on l.id = a.lista_id
         where l.activa and a.en_canal and (a.excluido is null or a.perfil_at is null)
         order by a.added_at, a.slack_user_id
         limit %s
        """,
        (MAX_PERFILES_POR_PASADA,),
    )
    if not pendientes:
        return
    propio = reader.owner_id()
    for fila in pendientes:
        uid = fila["slack_user_id"]
        try:
            perfil = reader.user_profile(uid)
        except SlackUserNotFound:
            nombre, cargo, foto, excluido = None, None, None, True
        except SlackUnavailable as exc:
            # Slack limita o falla: lo que queda se lee en la pasada siguiente.
            resultado.errores.append(f"perfil {uid}: {exc}")
            return
        else:
            nombre = (perfil.real_name or "").strip()[:200] or None
            cargo = (perfil.title or "").strip()[:200] or None
            foto = _foto(perfil.image)
            excluido = bool(perfil.is_bot or perfil.deleted or uid == propio)
        db.execute(
            "update lista_asistentes set nombre = %s, cargo = %s, foto_url = %s, "
            "excluido = %s, perfil_at = now() where lista_id = %s and slack_user_id = %s",
            (nombre, cargo, foto, excluido, fila["lista_id"], uid),
        )
        resultado.perfiles += 1


def _encolar(resultado: Resultado) -> None:
    """Research para quien ya tiene el perfil leído, no está excluido y no tiene
    dossier. `enqueue_evento` es quien garantiza el "una sola vez"."""
    sin_dossier = db.fetch_all(
        """
        select distinct a.slack_user_id
          from lista_asistentes a join listas_evento l on l.id = a.lista_id
         where l.activa and a.en_canal and a.excluido is false
           and not exists (
                   select 1 from prospects p join dossiers d on d.prospect_id = p.id
                    where p.slack_user_id = a.slack_user_id)
           and not exists (
                   select 1 from research_jobs j
                    where j.slack_user_id = a.slack_user_id
                      and (j.reason = 'evento' or j.status in ('pendiente', 'en_curso')))
        """
    )
    for fila in sin_dossier:
        if queue.enqueue_evento(fila["slack_user_id"]):
            resultado.encolados += 1


def sincronizar(reader) -> Resultado:
    """Una pasada sobre todas las listas activas. Lanza solo `SlackAuthFailed`."""
    resultado = Resultado()
    listas = db.fetch_all(
        "select id, nombre, slack_channel_id, "
        "       (sincronizada_at is null "
        "        or sincronizada_at < now() - make_interval(mins => %s)) as toca "
        "from listas_evento where activa order by created_at",
        (MINUTOS_ENTRE_PADRONES,),
    )
    if not listas:
        return resultado
    resultado.listas = len(listas)
    for lista in listas:
        if not lista["toca"]:
            continue
        try:
            _padron(lista, reader, resultado)
        except SlackAuthFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - una lista rota no frena a las demás
            mensaje = f"{type(exc).__name__}: {exc}"[:MAX_ERROR]
            resultado.errores.append(f"{lista['nombre']}: {mensaje}")
            # Se apunta también la hora: una lista rota se reintenta a su ritmo, no en
            # cada vuelta del bucle.
            db.execute(
                "update listas_evento set error = %s, sincronizada_at = now() where id = %s",
                (mensaje, lista["id"]),
            )
    _perfiles(reader, resultado)
    _encolar(resultado)
    return resultado
