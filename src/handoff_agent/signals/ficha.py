"""Que quien protagoniza un aviso tenga ficha y nombre ANTES de publicarlo.

La fila de `prospects` solo la creaba el research (`research/worker.py`, con
`tools/prospects.upsert_prospect`), y el research de un mensaje espera a propósito unos
minutos y hace cola. Los avisos, en cambio, salen en la misma vuelta en que se lee el
mensaje. Así que el aviso de alguien nuevo se publicaba sin ficha, y de ahí venían las
dos cosas que vio AG en la misma tarjeta:

- sin fila no hay id que poner en "Contacted"/"Discard"/"Open in panel", y la tarjeta
  salía solo con "View original message";
- sin fila no hay nombre guardado, y donde va el nombre salía el código de usuario de
  Slack (`U06L2CT1924`).

`asegurar` cierra el hueco por el mismo camino que usa el research, no por uno nuevo: lee
el perfil de Slack con el lector (`users.info`, una lectura, la misma llamada de
`ingest/research_runner.py`) y crea o completa la fila con `upsert_prospect`, que nunca
pisa un nombre o un correo ya guardados. El research que llegue después encuentra la fila
y sigue como siempre: una ficha en estado `nuevo` se investiga igual
(`ingest/resolver.py`).

Si Slack no contesta por el perfil, la fila se crea igual, sin nombre: los botones
funcionan y la tarjeta dice `card.SIN_NOMBRE` en vez del código. El nombre llega con el
research (que vuelve a leer el perfil) y la tarjeta lo recoge la próxima vez que se
repinta (`web/app.py`).

A un bot o a una cuenta borrada no se le crea ficha -- el research tampoco los investiga
-- y quien llama decide no avisar de ellos.

Nada de esto lanza: asegurar la ficha no puede costar el aviso.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .. import db
from ..ingest import queue
from ..ingest.profile_hints import company_from_title
from ..tools import prospects

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Ficha:
    # La fila de `prospects`, o None si no se pudo crear (bot, o la base falló).
    persona: dict | None
    # La empresa que sale del título del perfil de Slack. No se guarda: es una pista para
    # pintar el aviso mientras el research no diga cuál es de verdad.
    empresa: str | None = None
    es_bot: bool = False

    @property
    def prospect_id(self) -> str | None:
        return str(self.persona["id"]) if self.persona else None

    @property
    def nombre(self) -> str | None:
        return _texto((self.persona or {}).get("full_name"))


def _texto(valor: object) -> str | None:
    return valor.strip() or None if isinstance(valor, str) else None


def _perfil(slack_user_id: str, reader):
    """El perfil de Slack, o None si no se puede leer: sin lector, una persona del radar
    (`li:...`, que no existe en Slack) o cualquier fallo de la llamada."""
    if reader is None or slack_user_id.startswith(queue.PREFIJO_LINKEDIN):
        return None
    try:
        return reader.user_profile(slack_user_id)
    except Exception:  # noqa: BLE001 - sin perfil el aviso sale igual, sin nombre
        logger.warning("sin perfil de Slack para %s; el aviso sale sin su nombre", slack_user_id)
        return None


def asegurar(slack_user_id: str, reader, persona: dict | None = None) -> Ficha:
    """La ficha de `slack_user_id`, creada o completada si hacía falta. Nunca lanza.

    `persona` es la fila si quien llama ya la tiene leída; si no, se lee aquí. Con
    ficha, nombre y empresa no se habla con Slack. Si falta algo se lee el perfil una vez:

    - sin ficha o sin nombre, se guarda lo que diga (y un bot no llega a tener ficha);
    - con nombre pero sin empresa -- la ficha la creó hace un momento otro aviso y el
      research aún no llegó --, solo se saca la empresa del título, como pista para
      pintar. No se guarda ni se toca la fila."""
    try:
        if persona is None:
            persona = db.fetch_one(
                "select * from prospects where slack_user_id = %s", (slack_user_id,)
            )
        con_nombre = persona is not None and bool(_texto(persona.get("full_name")))
        if con_nombre and (
            _texto(persona.get("company_name_override")) or _texto(persona.get("company_name"))
        ):
            return Ficha(persona)

        perfil = _perfil(slack_user_id, reader)
        empresa = company_from_title(perfil.title) if perfil is not None else None
        if con_nombre:
            return Ficha(persona, empresa=empresa)
        if perfil is not None and (perfil.is_bot or perfil.deleted):
            return Ficha(persona, es_bot=True)
        nombre = _texto(perfil.real_name) if perfil is not None else None
        if persona is None or nombre:
            # El mismo camino que el research. El correo del perfil se guarda igual que
            # allí (0035): es lo que evita duplicar el contacto en HubSpot más adelante.
            persona = prospects.upsert_prospect(
                slack_user_id,
                full_name=nombre,
                email=_texto(perfil.email) if perfil is not None else None,
            )
        return Ficha(persona, empresa=empresa)
    except Exception:
        logger.exception("no se pudo asegurar la ficha de %s", slack_user_id)
        return Ficha(persona)
