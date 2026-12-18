"""Verificar el correo y la contraseña del panel, sin guardar ni registrar nada de ellos.

Quién decide que alguien puede entrar: Supabase Auth (GoTrue), el MISMO sitio contra el
que entra el panel (`panel/app/login/LoginForm.tsx` llama a `signInWithPassword`). Aquí
no hay una segunda base de contraseñas, ni se guarda ninguna: la contraseña llega en el
formulario, se manda por HTTPS a Supabase y se olvida al acabar la petición.

Se llama al endpoint por HTTP en vez de usar un SDK porque hace falta una sola cosa
(`POST {SUPABASE_URL}/auth/v1/token?grant_type=password`) y el servicio web no tiene
ninguna dependencia de Supabase. La clave que lo autoriza es la publishable, la misma
que lleva el navegador en el panel: no concede nada por sí misma.

Dos comprobaciones, en este orden y siempre las dos:

1. La contraseña, contra Supabase. Supabase deja registrarse a cualquiera, así que esto
   solo prueba que el correo es de quien lo escribe.
2. Que ese correo pueda usar el MCP: estar en `panel_users` Y en la lista `mcp_emails`
   (migración 0061, función `mcp_permitido`). Una contraseña correcta de alguien que no
   está en la lista no obtiene nada: ni código, ni sesión.

El orden importa para no filtrar quién existe: se pregunta siempre a Supabase, aunque el
correo no esté en la lista. Con la contraseña MAL (o un correo que no existe) el mensaje
es uno solo y no dice cuál de las dos cosas pasó. Con la contraseña BIEN y el correo
fuera de la lista el resultado es `NO_PERMITIDO` y la página lo dice claro: quien llega
ahí ya demostró que el correo es suyo, así que no se le cuenta nada de nadie más, y sin
esa frase una persona del equipo se quedaría probando contraseñas que ya eran correctas.
Lo que el token de Supabase trae (su `user.email`) es lo que se usa como identidad, no
lo que venía en el formulario.

Nada de esto entra en un log, en el ledger ni en un mensaje de error: ni la contraseña,
ni el access token que devuelve Supabase (que se descarta: aquí solo interesa el correo).
"""

from __future__ import annotations

import logging

import httpx

from .. import db
from ..config import Settings

logger = logging.getLogger(__name__)

# El login de una persona delante de un formulario: si Supabase tarda más que esto, es
# mejor decir "inténtalo de nuevo" que dejar la pestaña colgada.
TIMEOUT_SEGUNDOS = 10.0

OK, RECHAZADO, NO_DISPONIBLE = "ok", "rechazado", "no_disponible"
# La contraseña era correcta, pero la persona no está en la lista de quienes usan el MCP.
NO_PERMITIDO = "no_permitido"


def verificar(settings: Settings, email: str, password: str) -> tuple[str, str | None]:
    """`(resultado, correo)`. El correo es el que confirma Supabase, en minúsculas.

    "rechazado" tapa los dos casos que no deben distinguirse desde fuera: la contraseña
    no es, o el correo no existe en Supabase. "no_permitido" es la contraseña correcta de
    alguien fuera de la lista del MCP (ver la cabecera). "no_disponible" es un fallo de
    Supabase (red, 5xx) o de la base al leer la lista: eso sí se distingue, porque
    decirle "contraseña incorrecta" a quien la escribió bien manda a nadie a ningún
    sitio, y porque sin poder leer la lista no entra nadie.
    """
    if not settings.supabase_url or not settings.supabase_publishable_key:
        logger.error("oauth: falta SUPABASE_URL o SUPABASE_PUBLISHABLE_KEY")
        return NO_DISPONIBLE, None

    try:
        respuesta = httpx.post(
            f"{settings.supabase_url}/auth/v1/token",
            params={"grant_type": "password"},
            json={"email": email, "password": password},
            headers={
                "apikey": settings.supabase_publishable_key,
                "Authorization": f"Bearer {settings.supabase_publishable_key}",
            },
            timeout=TIMEOUT_SEGUNDOS,
        )
    except httpx.HTTPError as exc:
        # Nunca el cuerpo ni la URL con parámetros: solo el tipo de fallo.
        logger.error("oauth: Supabase Auth no responde: %s", type(exc).__name__)
        return NO_DISPONIBLE, None

    if respuesta.status_code in (400, 401, 403):
        # Credenciales que Supabase no acepta. El cuerpo lleva el motivo exacto
        # ("invalid_credentials", "email_not_confirmed"...): no se registra ni se enseña,
        # porque distinguirlos es decir si el correo existe.
        return RECHAZADO, None
    if respuesta.status_code != 200:
        logger.error("oauth: Supabase Auth devolvió %s", respuesta.status_code)
        return NO_DISPONIBLE, None

    try:
        datos = respuesta.json()
    except ValueError:
        logger.error("oauth: Supabase Auth devolvió algo que no es JSON")
        return NO_DISPONIBLE, None

    usuario = datos.get("user") if isinstance(datos, dict) else None
    confirmado = (usuario or {}).get("email") if isinstance(usuario, dict) else None
    if not isinstance(confirmado, str) or "@" not in confirmado:
        # Sin correo confirmado por Supabase no hay identidad que usar.
        logger.error("oauth: Supabase Auth no devolvió el correo del usuario")
        return NO_DISPONIBLE, None

    correo = confirmado.strip().lower()
    try:
        pasa = puede_usar_mcp(correo)
    except Exception as exc:  # noqa: BLE001 - sin poder leer la lista, no entra nadie
        logger.error("oauth: no se pudo leer la lista de permitidos: %s", type(exc).__name__)
        return NO_DISPONIBLE, None
    if not pasa:
        logger.warning("oauth: login correcto de un correo fuera de la lista del MCP")
        return NO_PERMITIDO, None
    return OK, correo


def puede_usar_mcp(email: str) -> bool:
    """Si este correo puede usar el MCP remoto: está en `panel_users` Y en la lista
    `mcp_emails` de `config` (función `mcp_permitido`, migración 0061).

    La lista vacía es nadie. No hay caché: se pregunta cada vez, así que quitar un correo
    surte efecto en la petición siguiente. Si la base falla, la excepción sube: quien
    llama tiene que negar, nunca dejar pasar."""
    if not email:
        return False
    fila = db.fetch_one("select public.mcp_permitido(%s) as ok", (email,))
    return bool(fila and fila["ok"])
