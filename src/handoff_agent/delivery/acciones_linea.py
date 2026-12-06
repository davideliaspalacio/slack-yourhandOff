"""El menú de cada línea de un resumen: marcar a alguien sin salir de Slack (0052).

El resumen del día y "FOLLOW-UPS" eran texto: para quitar a alguien de la lista había
que abrir su tarjeta o el panel. Aquí está lo que hace falta para que cada línea lleve
sus propias acciones, y nada más: cómo se llama cada línea, qué opciones le tocan, y
cómo se reparten las líneas en bloques sin pasarse de los topes de Slack. Lo que cada
acción HACE vive en `web/app.py`, que es quien recibe el clic.

Por qué un menú y no botones
----------------------------

Slack admite 50 bloques por mensaje. Una fila de botones debajo de cada persona son dos
bloques por línea, y cuatro botones por persona convierten una lista que se lee de un
vistazo en una pared de botones. Un bloque `section` puede llevar UN accesorio, y un
menú `overflow` (los tres puntos a la derecha) guarda hasta cinco opciones: una línea,
un bloque, y el texto sigue siendo lo que se ve. Con una sola opción el accesorio es un
botón, que para eso no hace falta desplegar nada.

Cómo se llama una línea
-----------------------

El `block_id` de su bloque: `ln|<ficha>|<conversación>`. Con eso quien recibe el clic
sabe qué línea repintar en el mensaje del que vino, sea cual sea ese mensaje y esté en
el canal que esté: no se supone ni un resumen al día ni un solo canal. Y sabe qué otras
líneas del mismo mensaje son de la misma persona, por si se la descarta.

- `<ficha>` es el id del prospect, o `-` si esa persona no tiene ficha.
- `<conversación>` es `dm:<id del DM>`, `hilo:<canal>:<ts>`, `mencion:<canal>:<ts>`,
  `sc` ("marcado contactado, sin conversación") o `-` (una persona con tarjeta).

El valor de cada opción es `<acción>|<objetivo>`: la ficha para las acciones sobre la
persona, la conversación para "Already replied". Ni el `block_id` ni el valor llevan
nunca texto de nadie: solo identificadores nuestros y de Slack, con forma fija, que
`leer_block_id` y `leer_valor` comprueban antes de que nada toque la base.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .. import db

# El `action_id` del accesorio, sea menú o botón: una sola puerta en `web/app.py`.
ACTION_ID = "linea_menu"

CONTACTADO = "contactado"
RESPONDIDO = "respondido"
NO_CALIFICA = "no_califica"
DESCARTAR = "descartar"
# En el orden en que se ven: lo que se hace a diario arriba, lo definitivo abajo.
ETIQUETAS = {
    CONTACTADO: "Contacted",
    RESPONDIDO: "Already replied",
    NO_CALIFICA: "Not qualified",
    DESCARTAR: "Discard",
}
# Las que actúan sobre la persona: su objetivo es una ficha.
DE_PERSONA = (CONTACTADO, NO_CALIFICA, DESCARTAR)

# La frase del pie de un resumen con menús.
PIE = (
    "Use the ⋯ menu on a line to mark it Contacted, Already replied, Not qualified or "
    "Discard — it then drops off this list."
)

PREFIJO = "ln"
SEP = "|"
NADA = "-"
SIN_CONVERSACION = "sc"

# Los topes de Slack: 50 bloques por mensaje y 3000 caracteres por `section` (se deja
# margen, como en el resto de la entrega).
MAX_BLOQUES = 50
# Cuántos días se guarda qué líneas de qué mensaje ya están atendidas (ver `limpiar`).
RETENCION_DIAS = 30
BLOQUE_CHARS = 2900

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_TS = r"\d{1,12}\.\d{1,9}"
_DM = r"dm:D[A-Z0-9]{1,30}"
_CANAL = rf"(?:hilo|mencion):[A-Z][A-Z0-9]{{1,30}}:{_TS}"
_BLOCK_ID_RE = re.compile(
    rf"^{PREFIJO}\|(?P<ficha>{_UUID}|-)\|(?P<conv>{_DM}|{_CANAL}|{SIN_CONVERSACION}|-)$"
)
_FICHA_RE = re.compile(rf"^{_UUID}$")
_RESPONDIBLE_RE = re.compile(rf"^(?:{_DM}|{_CANAL})$")


@dataclass(frozen=True)
class Menu:
    """Lo que una línea ofrece: su `block_id` y sus opciones, `(acción, valor)`."""

    block_id: str
    opciones: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Linea:
    """Un `block_id` ya comprobado: de quién es la línea y de qué conversación."""

    prospect_id: str | None
    conversacion: str | None


def es_respondible(conversacion: str | None) -> bool:
    """Si es una conversación de verdad -- un mensaje directo, un hilo o una mención --,
    que se puede dar por contestada. `sc` y `-` no lo son."""
    return bool(conversacion and _RESPONDIBLE_RE.match(conversacion))


def limpiar() -> int:
    """Borra el apunte de las líneas atendidas de los mensajes de hace más de
    `RETENCION_DIAS`. Solo sirve para repintar un mensaje cuando alguien pulsa en él, y
    nadie pulsa en un resumen de hace un mes; si alguien lo hiciera, la acción se
    aplicaría igual y solo se repintaría esa línea. Devuelve cuántas filas se fueron."""
    return db.execute(
        "delete from resumen_lineas_cerradas where created_at < now() - make_interval(days => %s)",
        (RETENCION_DIAS,),
    )


def conversacion_dm(dm_id: str) -> str:
    return f"dm:{dm_id}"


def conversacion_canal(tipo: str, channel_id: str, clave_ts: str) -> str:
    return f"{tipo}:{channel_id}:{clave_ts}"


def block_id(prospect_id: str | None, conversacion: str | None) -> str:
    return SEP.join((PREFIJO, prospect_id or NADA, conversacion or NADA))


def menu(
    prospect_id: str | None,
    conversacion: str | None = None,
    *,
    contactar: bool = True,
    responder: bool = False,
) -> Menu | None:
    """El menú de una línea, o None si no hay nada que ofrecerle o si sus datos no
    tienen la forma esperada (ante la duda la línea sale como texto, sin menú: un
    `block_id` raro haría que Slack rechazara el mensaje entero).

    `contactar`: si "Contacted" tiene sentido (no lo tiene para quien ya lo está).
    `responder`: si la línea es una conversación que espera respuesta SUYA. Sin ficha
    solo queda "Already replied": las otras tres necesitan a quién marcar."""
    prospect_id = str(prospect_id) if prospect_id else None
    identificador = block_id(prospect_id, conversacion)
    if leer_block_id(identificador) is None:
        return None
    opciones: list[tuple[str, str]] = []
    if prospect_id and contactar:
        opciones.append((CONTACTADO, f"{CONTACTADO}{SEP}{prospect_id}"))
    if responder and es_respondible(conversacion):
        opciones.append((RESPONDIDO, f"{RESPONDIDO}{SEP}{conversacion}"))
    if prospect_id:
        opciones.append((NO_CALIFICA, f"{NO_CALIFICA}{SEP}{prospect_id}"))
        opciones.append((DESCARTAR, f"{DESCARTAR}{SEP}{prospect_id}"))
    return Menu(identificador, tuple(opciones)) if opciones else None


def leer_block_id(valor: object) -> Linea | None:
    """El `block_id` de una línea nuestra, o None si no lo es. Lo que llega en un clic
    es entrada de fuera: solo pasa lo que tiene exactamente esta forma."""
    if not isinstance(valor, str) or len(valor) > 255:
        return None
    encaja = _BLOCK_ID_RE.match(valor)
    if encaja is None:
        return None
    ficha, conv = encaja["ficha"], encaja["conv"]
    return Linea(None if ficha == NADA else ficha, None if conv == NADA else conv)


def leer_valor(valor: object) -> tuple[str, str] | None:
    """`(acción, objetivo)` del valor de una opción, o None si no es uno de los
    nuestros: una acción conocida y un objetivo con la forma que esa acción pide."""
    if not isinstance(valor, str) or len(valor) > 150:
        return None
    accion, sep, objetivo = valor.partition(SEP)
    if not sep:
        return None
    if accion in DE_PERSONA and _FICHA_RE.match(objetivo):
        return accion, objetivo
    if accion == RESPONDIDO and _RESPONDIBLE_RE.match(objetivo):
        return accion, objetivo
    return None


def _accesorio(opciones: tuple[tuple[str, str], ...]) -> dict:
    if len(opciones) == 1:
        accion, valor = opciones[0]
        return {
            "type": "button",
            "action_id": ACTION_ID,
            "text": {"type": "plain_text", "text": ETIQUETAS[accion]},
            "value": valor,
        }
    return {
        "type": "overflow",
        "action_id": ACTION_ID,
        "options": [
            {"text": {"type": "plain_text", "text": ETIQUETAS[accion]}, "value": valor}
            for accion, valor in opciones
        ],
    }


def seccion(texto: str, del_menu: Menu) -> dict:
    """Una línea en su propio bloque, con su menú a la derecha."""
    return {
        "type": "section",
        "block_id": del_menu.block_id,
        "text": {"type": "mrkdwn", "text": texto},
        "accessory": _accesorio(del_menu.opciones),
    }


def _texto(partes: list[str]) -> list[dict]:
    """Varias líneas de texto en uno o más bloques `section`, sin pasar del tope de
    caracteres en ninguno."""
    bloques: list[dict] = []
    actual: str | None = None
    for parte in partes:
        if actual is None:
            actual = parte
        elif len(actual) + 1 + len(parte) > BLOQUE_CHARS:
            bloques.append({"type": "section", "text": {"type": "mrkdwn", "text": actual}})
            actual = parte
        else:
            actual += "\n" + parte
    if actual is not None:
        bloques.append({"type": "section", "text": {"type": "mrkdwn", "text": actual}})
    return bloques


Grupo = tuple[str, Sequence[tuple[str, Menu | None]]]


def _armar(grupos: Sequence[Grupo], cupo: int) -> list[dict]:
    bloques: list[dict] = []
    usados: set[str] = set()
    for titulo, lineas in grupos:
        texto = [titulo]
        for linea, del_menu in lineas:
            # Sin menú va como texto: la que no tiene, la que ya no cabe con el suyo, la
            # que no cabría en un bloque, y -- no debería pasar -- la que repetiría un
            # `block_id`, que Slack rechaza con el mensaje entero.
            if (
                del_menu is None
                or cupo <= 0
                or del_menu.block_id in usados
                or "\n" in linea
                or len(linea) > BLOQUE_CHARS
            ):
                texto.append(linea)
                continue
            bloques += _texto(texto)
            texto = []
            bloques.append(seccion(linea, del_menu))
            usados.add(del_menu.block_id)
            cupo -= 1
        bloques += _texto(texto)
    return bloques


def repartir(grupos: Sequence[Grupo], fijos: int = 0) -> list[dict]:
    """Los bloques de una lista por grupos -- un título y sus líneas, cada una con su
    menú o sin él --, sin pasar nunca de los 50 bloques de Slack. `fijos` son los
    bloques que quien llama pone aparte (la cabecera, el pie).

    Cada línea con menú es un bloque. Si no caben todas (el tope de líneas por nivel se
    puede subir desde Settings), las ÚLTIMAS se quedan sin menú y van juntas como texto,
    igual que antes de 0052: arriba está lo más urgente, y es donde el menú hace falta.
    Nunca se deja de publicar una línea por no tener sitio para su menú."""
    con_menu = sum(1 for _, lineas in grupos for _, del_menu in lineas if del_menu is not None)
    bloques: list[dict] = []
    for cupo in range(con_menu, -1, -1):
        bloques = _armar(grupos, cupo)
        if len(bloques) + fijos <= MAX_BLOQUES:
            break
    return bloques
