"""La tarjeta de alerta de señal: más ligera que la de research.

Sale cuando alguien dice algo que Handoff cubre ("we're hiring a support rep"),
sin esperar a ningún research: cabecera, quién es, la cita y poco más. Si la
persona ya tiene dossier, una línea con su encaje y su estado; si no, una línea
diciendo que la investigación está en marcha.

Mismas defensas que `card.py`, y se reutilizan sus funciones en vez de
reescribirlas: la cita, el nombre y la empresa los escribió un tercero, así que
todo pasa por `_escape_and_cap`/`_quote` antes de entrar en un bloque `mrkdwn`;
el encaje solo se pinta si es un `int` de verdad (`_safe_number`); y el único
enlace que sale de aquí es el del panel (montado con `settings.panel_url` y el
id de la persona) o el permalink que dio Slack, validados con `_is_safe_link`.

La fila de botones es la de todos los avisos sobre una persona
(`card.bloque_botones`): "Contacted", "Discard", "Open in panel" y "View original
message", con los mismos `action_id` y `value` que la tarjeta de research, así que
el receptor (`web/app.py`) los procesa igual. `value` es el id del prospect, y
`signals/alertas.py` se asegura de que quien escribe tenga ficha antes de publicar
(`signals/ficha.py`): ya no sale ninguna alerta sin esos botones ni con el código
de usuario de Slack donde va el nombre.

Aritmética del peor caso (tope de Slack: 3000 por bloque `section`, 2000 por
bloque `context`):
  cabecera:  marca de prioridad (texto fijo de prioridad.py, <= 18) +
             "🗣️ *THEY ASKED · " + etiqueta fija (<= 16) + "*"                  ~  58
  nombre:    "\n*" + NAME_CHARS + "*" + " — " + COMPANY_CHARS                    ~ 330
  cita:      "> `" + QUOTE_CHARS (300) caracteres escapados (5x al escapar '&') + "`"
             (código en línea para que ninguna URL se autoenlace, ver card._quote) ~ 1505
  dossier:   "Dossier: fit " + NUM_CHARS + "/3 · " + etiqueta fija              ~  60
  historia:  la línea de `reaviso.linea` (texto fijo y dos fechas), en su propio
             bloque `context`, o tras el nombre en la alerta de un hilo           ~ 140
Todo muy por debajo de los topes.

Quien vuelve después de haber sido contactado (`delivery/reaviso.py`, punto 10) lleva
su historia justo debajo de la cabecera, antes de la cita: "Contacted before", cuándo y
el último resultado. La línea llega ya escrita (`historia`); aquí solo se coloca.

La alerta de un hilo (`build_hilo`) junta en una tarjeta a todas las personas
que, en un mismo hilo, dijeron tener la necesidad: "In a thread:" con el
mensaje principal citado y recortado, y por cada persona su nombre, su cita y un
enlace a su respuesta. Cada persona lleva su propia fila de botones, la misma que
en cualquier otro aviso; el `block_id` de la fila dice de quién es, y con él el
receptor (`web/app.py::_repaint`) cambia por la nota solo la fila pulsada y deja
las de las demás. Peor caso por bloque: el principal es "*In a thread:*\n" + una
cita como la de arriba (~1520), y cada persona repite los bloques de nombre, cita,
botones y enlace a la app; con `MAX_PERSONAS_HILO` personas son 2 + 4 x 5 = 22
bloques, lejos del tope de 50.
"""

from __future__ import annotations

from . import enlace_app
from . import prioridad as niveles
from .card import (
    COMPANY_CHARS,
    NUM_CHARS,
    _escape_and_cap,
    _quote,
    _safe_number,
    bloque_botones,
    nombre_visible,
)

# Etiqueta en inglés de cada tipo de señal (los valores internos son los de
# signals/detector.py). Un tipo desconocido cae a "other": nunca se reproduce
# el valor crudo en la cabecera.
TIPO_LABELS = {
    "contratacion": "hiring",
    "soporte": "support",
    "operaciones": "operations",
    "asistente": "assistant",
    "back_office": "back office",
    "ventas": "sales",
    "reclutamiento": "recruiting",
    "contabilidad": "accounting",
    "desarrollo": "development",
}
# Estado del prospect tal como se ve en Slack. "descartado" no está: a un
# descartado no se le avisa nunca (ver signals/alertas.py).
ESTADO_LABELS = {
    "nuevo": "New",
    "investigado": "Researched",
    "contactado": "Contacted",
    "cliente": "Client",
    "incompleto": "Incomplete",
}


def tipo_label(tipo: object) -> str:
    return TIPO_LABELS.get(tipo, "other") if isinstance(tipo, str) else "other"


def summary(senal: dict, person: dict | None) -> str:
    """Texto de la notificación push (el `text` de chat.postMessage)."""
    who = nombre_visible((person or {}).get("full_name"))
    return f"They asked: {tipo_label(senal.get('tipo'))} · {who}"


def _who(senal: dict, person: dict | None, dossier: dict | None) -> str:
    person = person or {}
    empresa = (dossier or {}).get("empresa") or {}
    persona = (dossier or {}).get("persona") or {}
    # Nunca el código de usuario de Slack: sin nombre, `card.SIN_NOMBRE`.
    name = nombre_visible(persona.get("nombre"), person.get("full_name"))
    company = _escape_and_cap(person.get("company_name") or empresa.get("nombre"), COMPANY_CHARS)
    return f"*{name}*" + (f" — {company}" if company else "")


def _status_line(person: dict | None, dossier: dict | None) -> str:
    if not isinstance(dossier, dict):
        return "🔎 Research is on its way: the full dossier will follow."
    fit = dossier.get("encaje_handoff")
    score = _safe_number(fit.get("puntuacion") if isinstance(fit, dict) else None, NUM_CHARS)
    estado = ESTADO_LABELS.get((person or {}).get("state"), "")
    bits = [f"fit {score}/3" if score else "no fit score"]
    if estado:
        bits.append(estado)
    return "Dossier: " + " · ".join(bits)


def build(
    senal: dict,
    person: dict | None,
    dossier: dict | None,
    permalink: str | None,
    prioridad: str | None = None,
    historia: str | None = None,
) -> list[dict]:
    """`senal`: dict de signals/procesar (tipo, cita, slack_user_id...). `person`:
    fila de `prospects` (quien publica se asegura de que exista; con None la tarjeta
    sale sin "Contacted"/"Discard", que no tendrían a quién aplicarse). `dossier`:
    el `content` del último dossier, o None si todavía no hay. `prioridad`: el nivel
    que decidió `prioridad.py`, que va delante de la cabecera; sin él, la de siempre.
    `historia`: la línea de `reaviso.linea` si es alguien ya contactado que vuelve."""
    titulo = niveles.cabecera(f"🗣️ *THEY ASKED · {tipo_label(senal.get('tipo'))}*", prioridad)
    header = titulo + "\n" + _who(senal, person, dossier)
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}]
    if historia:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": historia}]})

    cita = senal.get("cita")
    if isinstance(cita, str) and cita.strip():
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _quote(cita)}})

    status = _status_line(person, dossier)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": status}]})

    # Slack rechaza un bloque de acciones vacío: sin ficha y sin enlace no hay fila.
    botones = bloque_botones((person or {}).get("id"), permalink)
    if botones:
        blocks.append(botones)
    # El mismo mensaje, para el teléfono (0041): el botón de arriba abre el navegador.
    en_la_app = enlace_app.bloque(enlace_app.de_mensaje(permalink))
    if en_la_app:
        blocks.append(en_la_app)
    return blocks


# Cuántas personas caben en una alerta de hilo. `signals/alertas.py` usa el mismo
# número para decidir cuántas entran; las demás esperan a la vuelta siguiente.
MAX_PERSONAS_HILO = 5
# El principal es contexto: lo justo para entender a qué contestan. `_quote` ya
# corta en QUOTE_CHARS, pero sin avisar; aquí se recorta antes y con "...".
POST_CHARS = 280


def _recorte(texto: str, tope: int) -> str:
    texto = " ".join(texto.split())
    return texto if len(texto) <= tope else texto[: tope - 3].rstrip() + "..."


def summary_hilo(entradas: list[dict]) -> str:
    """Texto de la notificación push de una alerta de hilo."""
    primera = entradas[0] if entradas else {}
    senal, person = primera.get("senal") or {}, primera.get("person")
    who = nombre_visible((person or {}).get("full_name"))
    resto = f" +{len(entradas) - 1}" if len(entradas) > 1 else ""
    return f"They asked in a thread: {tipo_label(senal.get('tipo'))} · {who}{resto}"


def build_hilo(post: str | None, entradas: list[dict], prioridad: str | None = None) -> list[dict]:
    """`post`: texto del mensaje principal del hilo, o None si no está guardado.
    `entradas`: una por persona, en orden, como dicts con `senal` (la de
    signals/alertas: tipo, cita, slack_user_id...), `person` (fila de `prospects`
    o None), `permalink` (de su respuesta, o None) y, si esa persona vuelve después de
    haber sido contactada, `historia` (la línea de `reaviso.linea`). Se pintan como mucho
    `MAX_PERSONAS_HILO`; quien llama ya no debería mandar más."""
    entradas = entradas[:MAX_PERSONAS_HILO]
    tipo = tipo_label(((entradas[0] if entradas else {}).get("senal") or {}).get("tipo"))
    n = len(entradas)
    gente = "1 person" if n == 1 else f"{n} people"
    titulo = niveles.cabecera(f"🗣️ *THEY ASKED · {tipo}*", prioridad)
    header = f"{titulo}\n{gente} in the same thread said they need it."
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": header}}]

    if isinstance(post, str) and post.strip():
        contexto = "*In a thread:*\n" + _quote(_recorte(post, POST_CHARS))
    else:
        contexto = "*In a thread* (the original post is not available)."
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": contexto}})

    for entrada in entradas:
        senal = entrada.get("senal") or {}
        person = entrada.get("person")
        linea = _who(senal, person, None)
        propio = tipo_label(senal.get("tipo"))
        if propio != tipo:
            # Cada uno puede necesitar algo distinto aunque estén en el mismo hilo.
            linea += f" · {propio}"
        if entrada.get("historia"):
            linea += "\n" + entrada["historia"]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": linea}})
        cita = senal.get("cita")
        if isinstance(cita, str) and cita.strip():
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _quote(cita)}})
        botones = bloque_botones((person or {}).get("id"), entrada.get("permalink"))
        if botones:
            blocks.append(botones)
        # Su respuesta dentro del hilo, para el teléfono (0041).
        en_la_app = enlace_app.bloque(enlace_app.de_mensaje(entrada.get("permalink")))
        if en_la_app:
            blocks.append(en_la_app)
    return blocks
