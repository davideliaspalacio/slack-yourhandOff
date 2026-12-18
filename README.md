# Founders Club Sales Agent

Agente que vigila el Slack del Founders Club, investiga a quien participa y
entrega a Anthony dossiers accionables con un ángulo de acercamiento.
**El agente recomienda; Anthony actúa.**

- Diseño: [`docs/superpowers/specs/2026-09-09-founders-club-sales-agent-design.md`](docs/superpowers/specs/2026-09-09-founders-club-sales-agent-design.md)
- Plan 1: [`docs/superpowers/plans/2026-09-09-fundacion-toolbox-mcp.md`](docs/superpowers/plans/2026-09-09-fundacion-toolbox-mcp.md)
- Plan 2a: [`docs/superpowers/plans/2026-09-10-research-worker.md`](docs/superpowers/plans/2026-09-10-research-worker.md)

## Estado

| Plan | Alcance | Estado |
|---|---|---|
| 1. Fundación | Supabase, ledger de costes, guardarraíles, toolbox MCP | **Hecho** |
| 2a. Research worker | recolección, síntesis GPT-4.1, seguimiento, CLI `handoff`, `investigar_persona` | **Hecho** |
| 2b. Ingesta | slack-watcher, resolver, cola en Postgres, research runner, bucle `handoff worker`, Serper (resultados de Google) por delante de SearXNG | **Hecho** |
| 3. Scoring y entrega | scoring, tarjeta de Slack, SMS, email, botones | **Código hecho**; falta conectar la app de Slack, Twilio y Resend |
| 4. Panel web | Login, listado, ficha con dossier, costes, ajustes y las tres acciones | **Hecho** en local; falta desplegarlo en Vercel |
| Radar de cuentas | Cuentas objetivo, vacantes con score, cliente de Unipile ([spec](docs/superpowers/specs/2026-09-22-radar-cuentas-objetivo-design.md)) | **Fases 1 y 2 hechas** (radar y decisor: CLI, worker, MCP, esquema del panel); contacto (fase 3) pendiente del token de HubSpot |

## Arrancar en local

Requisitos: Docker, [uv](https://docs.astral.sh/uv/), [Supabase CLI](https://supabase.com/docs/guides/cli).

```bash
uv sync
cp .env.example .env          # rellenar; ver la sección de credenciales
supabase start                # Postgres, Auth, PostgREST, Studio
supabase db reset             # aplica las migraciones desde cero
docker compose -f docker-compose.searxng.yml up -d
uv run pytest
```

Los puertos de Supabase están desplazados a `5433x` para no chocar con otros
proyectos Supabase de la misma máquina. `supabase status` da las URLs reales.

## Credenciales

Solo `DATABASE_URL` bloquea el arranque. El resto se validan donde se usan, así
que las herramientas que no tocan un LLM funcionan mientras se conecta lo demás.

| Variable | Hace falta para | Dónde se saca |
|---|---|---|
| `DATABASE_URL` | Todo | `supabase status` |
| `SEARXNG_SECRET` | Levantar SearXNG | `openssl rand -hex 32` |
| `OPENAI_API_KEY` | Cualquier herramienta con LLM | platform.openai.com |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | Trazas (opcional) | cloud.langfuse.com |
| `LANGFUSE_BASE_URL` | Región del proyecto de Langfuse (opcional) | `https://cloud.langfuse.com` (Europa, por defecto) o `https://us.cloud.langfuse.com` (EE. UU.) |

Sin claves de Langfuse el trazado es un no-op silencioso: el ledger de costes
vive en Supabase y no depende de ningún tercero.

Los precios de `PRICE_INPUT_PER_M`, `PRICE_CACHED_INPUT_PER_M` y
`PRICE_OUTPUT_PER_M` se verificaron contra la página de OpenAI el 2026-09-10
($2,00 / $0,50 / $8,00 por millón en gpt-4.1). Toda la contabilidad sale de ellos:
si OpenAI los cambia o se cambia de modelo, hay que actualizarlos aquí.

## Usar el toolbox desde Claude Code

`.mcp.json` ya registra el servidor. Seis herramientas:

| Herramienta | Qué hace |
|---|---|
| `buscar_web` | Búsqueda web vía SearXNG self-hosted |
| `leer_sitio` | Descarga una página y devuelve texto limpio |
| `buscar_ofertas` | Vacantes abiertas de una empresa, vía JobSpy |
| `historial_prospecto` | Qué sabemos ya de una persona |
| `resumen_costes` | Gasto de los últimos N días |
| `investigar_persona` | Investiga a una persona y guarda el dossier (**cuesta dinero**) |

### Para todo el equipo: MCP remoto

Además del servidor local (arriba, solo para quien tiene el repo), el servicio web
sirve un MCP en `/mcp` para que el asistente de IA de una persona (Claude, ChatGPT, Grok
o cualquier cliente MCP) le pregunte al agente y actúe sobre lo que encontró. Todo lo que
ve el asistente y la persona está en inglés: nombres de herramientas, parámetros,
respuestas, errores y la página de entrada.

- **Quién entra:** solo las cuentas de la lista de acceso del MCP (hoy dos: AG y quien
  desarrolla). Tener usuario del panel ya no basta. La lista es la clave `mcp_emails` de
  `config` (migración `0061`): nace vacía, vacía es nadie, se pone a mano en producción
  y no hay ningún correo real en el repo.
- **Cómo se conecta:** se añade un conector con la URL (Settings → *Connect your AI
  assistant* → *Copy URL*) y se entra con el correo y la contraseña del panel (OAuth 2.1,
  migración `0026`). Para los clientes que piden un token en vez de abrir una página,
  *Connect by hand instead* → *Create token* (`0023`) y la cabecera
  `Authorization: Bearer`.
- **Nueve herramientas leen:** `get_attention_list` (qué hay pendiente: avisos rojos,
  respuestas, leads, presentaciones), `find_people`, `get_person`, `list_signals`,
  `list_hiring_companies`, `get_weekly_scoreboard`, `get_event_shortlist`,
  `list_channels` y `get_agent_status`.
- **Diez cambian algo**, lo mismo que los botones de Slack y el panel:
  `mark_contacted`, `mark_replied`, `discard_person`, `snooze_alert`, `add_note`,
  `update_research_info`, `research_person_again`, `set_person_status`,
  `set_channel_watch` y `log_event_meeting`. Cada cambio queda firmado con el correo de
  quien lo pidió y hay un tope diario.
  Para cambiar a alguien hace falta su nombre completo (o una palabra entera de él):
  un trozo de palabra o solo la empresa devuelven la candidata para confirmar. Deshacer
  con `set_person_status` cambia solo el estado: no reabre avisos ni quita el contacto
  apuntado, y la respuesta lo dice.
- **Lo que no hace nunca:** enviar un mensaje o publicar en ningún Slack, borrar, tocar
  los topes de gasto o la parada de emergencia, ni cambiar ajustes (eso es Settings).
- **Mensajes directos:** lo que sale de los DMs solo lo ven los correos de
  `dm_historial_emails`; el texto de un DM no sale nunca. Las respuestas viajan al
  proveedor de la IA que cada uno conecta.

Las conexiones se ven y se cortan en Settings → *Connect your AI assistant*
(*Disconnect*, *Revoke*). Guía para el equipo, en inglés:
[`docs/mcp-remoto.md`](docs/mcp-remoto.md).

## Research desde la terminal

```bash
uv run handoff research "Ada Ruiz" --empresa Acme [--dominio acme.com] [--forzar]
uv run handoff research-batch empresas.csv --salida informe.md [--pausa 15]
uv run handoff dossier manual:ada-ruiz-acme     # último dossier guardado
uv run handoff costes --dias 30                 # gasto de los últimos N días
```

`research` y `research-batch` llaman a GPT-4.1 y gastan dinero. No se repite a
nadie con un dossier de menos de 6 meses salvo con `--forzar`; quien quedó
`incompleto`, o tiene como último un dossier degradado (ver abajo), se vuelve a
investigar, pero con freno: no antes de `research_reintento_horas` (24) desde el
último intento y como mucho `research_reintentos_max` (2) veces; después, solo
con `--forzar`. El CSV del lote lleva las
columnas `nombre,empresa,dominio`; `--pausa` son los segundos de espera entre
filas (15 por defecto), para no disparar el CAPTCHA de los buscadores.

**Antes de un lote pagado, comprobar la salud de SearXNG.** Los motores que usa
pueden quedar vetados por CAPTCHA, y entonces cualquier búsqueda vuelve vacía.
El research lo detecta —el motivo empieza por "búsqueda degradada"— pero el
dossier sale pobre y el dinero ya se ha gastado. Una consulta de prueba lo dice
en segundos (el comando va más abajo).

Qué pasa con un dossier degradado (la recolección inicial intentó buscar y
ninguna búsqueda —dominio, linkedin, prensa— trajo resultados):

- Se guarda igual, con `"degradado": true` en su contenido. Los dossiers sanos
  no llevan esa clave.
- La regla de los 6 meses no lo protege: se vuelve a investigar sin
  `--forzar`, pasado el plazo entre intentos y hasta agotar los reintentos
  automáticos (`research/reintentos.py`).
- Quien era `nuevo` o `incompleto` queda `incompleto`. Quien ya estaba
  `investigado`, `contactado` o `cliente` conserva su estado; el motivo lo dice
  ("se conserva el estado …").
- Ojo con el coste: una empresa poco conocida con dominio conocido cuyas
  búsquedas vuelven vacías sin error de ningún motor también cuenta como
  degradada. Antes se volvía a investigar —y a pagar— cada vez; ahora son como
  mucho tres research (el primero y dos reintentos), separados por un día.

Comprobación de salud de SearXNG:

```bash
curl -s "http://127.0.0.1:8080/search?q=test&format=json" | jq '.results | length, .unresponsive_engines'
```

## Ingesta desde Slack (Plan 2b)

Cada hora (o al llamar a mano) el agente lee los canales del Founders Club,
detecta quién escribió o quién es nuevo en el padrón, y encola su research. Una
cola en Postgres (`research_jobs`, una tarea abierta por persona) evita pagar
dos veces por la misma persona cuando dos disparadores coinciden.

```bash
uv run handoff vigilar   # una lectura de Slack + resolución de la cola
uv run handoff cola      # estado de la cola: pendientes, en curso, hechos, fallidos
uv run handoff worker    # vigila y procesa sin parar; Ctrl+C para detener
```

`vigilar` y `worker` fallan con un aviso claro y código 1 si falta
`SLACK_USER_TOKEN` o los canales (panel o `SLACK_CHANNEL_IDS`), sin tocar la red.

### Variables nuevas

| Variable | Hace falta para | Dónde se saca |
|---|---|---|
| `SLACK_USER_TOKEN` | Leer el Slack del Founders Club (opcional: el panel puede guardarlo, y el valor del panel gana) | api.slack.com/apps → OAuth & Permissions, User OAuth Token |
| `SLACK_CHANNEL_IDS` | Qué canales vigilar (IDs separados por comas). Opcional: se editan en Settings del panel (Watched channels), y el valor del panel gana | el ID de cada canal, empieza por `C` |
| `SLACK_LOOKBACK_HOURS` | Cuánto mira hacia atrás la primera lectura de un canal | por defecto 1 |
| `SLACK_POLL_SECONDS` | Cada cuánto vuelve a leer `handoff worker` | por defecto 3600 |
| `HANDOFF_ALERT_WEBHOOK_URL` | Avisos operativos (fallo de auth de Slack, ciclo del worker caído) | un webhook del Slack de Handoff, nunca el del Founders Club |
| `SERPER_API_KEY` | Búsqueda web con resultados de Google, sin CAPTCHA (Serper antes que SearXNG) | serper.dev → *API Key* |
| `PRICE_SERPER_PER_QUERY` | Contabilizar el coste de Serper en `cost_events` | factura de Serper; por defecto $0,001 |

Además, en la tabla `config` hay un tope nuevo:

```sql
insert into config (key, value) values ('research_por_hora', '20'::jsonb)
    on conflict (key) do update set value = excluded.value;
```

`research_por_hora` limita cuántas tareas puede terminar `handoff worker` en
una hora (20 si la fila no existe). Un valor que no sea un entero no negativo
se ignora, con un aviso en el log, y se usa el valor por defecto.

### Dos formas de dar acceso al Slack

En Settings del panel (o en `SLACK_USER_TOKEN` y `SLACK_D_COOKIE`) caben dos
credenciales. El **token de app** (`xoxp-…`, de una app instalada en el
workspace) es el estable y el que conviene. La **sesión del navegador** (un
token `xoxc-…` más el valor de la cookie `d`, `xoxd-…`) es el respaldo para
cuando el workspace no deja instalar una app: caduca cada pocos días, y
cuando Slack la rechaza el worker avisa con una alerta `slack_auth` para que se
pegue una nueva. Con `xoxc-` la cookie es obligatoria; con `xoxp-` sobra.

### Montar un Slack de pruebas

1. Crear un workspace de Slack de pruebas.
2. En api.slack.com/apps → *Create New App* → *From scratch*, y en *OAuth &
   Permissions* añadir los **User Token Scopes** `channels:history`,
   `channels:read`, `groups:history`, `groups:read`, `users:read` y
   `users:read.email`. Ningún scope de escritura.
3. *Install to Workspace* y copiar el *User OAuth Token* (`xoxp-…`) a
   `SLACK_USER_TOKEN`.
4. Copiar el ID de cada canal (empieza por `C`) a `SLACK_CHANNEL_IDS`.
5. `uv run handoff vigilar` (la primera lectura es solo línea base), escribir
   un mensaje con otra cuenta, `uv run handoff vigilar` otra vez para ver el
   encolado, y `uv run handoff worker` para investigarlo.

### Límites conocidos

- Todavía no se leen las respuestas dentro de hilos (`conversations.replies`).
- Sin backfill a propósito: la primera lectura de un canal nunca encola a todo
  el padrón (ver Invariantes, más abajo).
- El lock por persona (una tarea de research abierta por persona) solo cubre
  el camino automático, la cola. Las ejecuciones manuales de
  `handoff research` no lo comprueban: dos a la vez sobre la misma persona
  pagan el research dos veces.

## Desplegar el worker en Railway

El worker (`handoff worker`) corre como un servicio siempre encendido, sin
puerto ni web. Railway lee `railway.json` y construye el `Dockerfile` del repo.

### Pasos

1. En Railway: *New Project* → *Deploy from GitHub repo* → este repositorio.
2. Cargar las variables de la tabla de abajo en el servicio.
3. Desplegar y revisar los logs: tiene que aparecer una línea `slack: N mensajes
   nuevos...` por cada lectura.
4. Comprobar en *Settings* que el servicio tiene **una sola réplica**.

Las migraciones no se aplican al desplegar: se suben con `supabase db push`.

### Variables

| Variable | Obligatoria | Nota |
|---|---|---|
| `DATABASE_URL` | Sí | Cadena **Session pooler** de Supabase Cloud (*Connect* en el panel). La conexión directa no funciona en redes solo IPv4. |
| `OPENAI_API_KEY` | Sí | Clave de producción, no la de desarrollo. |
| `SLACK_USER_TOKEN` | No | Token `xoxp` de solo lectura. Opcional: se puede pegar en Settings del panel, y el valor del panel gana sobre este. Sin ninguno de los dos, el worker explica qué falta y sale. |
| `SLACK_CHANNEL_IDS` | No | IDs de canal separados por comas. Opcional: se editan en Settings del panel (Watched channels) -- o desde el asistente de IA, con `set_channel_watch` -- y el valor de la base gana; sin ninguno de los dos, el worker explica qué falta y sale. |
| `SERPER_API_KEY` | Sí, salvo que se despliegue SearXNG | `SEARXNG_URL` apunta por defecto a `127.0.0.1`, que en Railway no existe: sin Serper no hay búsqueda. |
| `HANDOFF_ALERT_WEBHOOK_URL` | Recomendada | Sin ella los avisos solo quedan en los logs. |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | No | Sin ellas no hay trazas; el gasto se registra igual. |
| `LANGFUSE_BASE_URL` | Solo con Langfuse | Tiene que coincidir con la región del proyecto. Por defecto es Europa: un proyecto de EE. UU. necesita `https://us.cloud.langfuse.com` o las trazas no llegan. |
| `SLACK_POLL_SECONDS`, `SLACK_LOOKBACK_HOURS` | No | 3600 y 1 por defecto. |
| `OPENAI_MODEL`, `PRICE_*`, `HTTP_TIMEOUT_SECONDS` | No | Tienen valores por defecto (ver `.env.example`). |
| `PANEL_URL` | Recomendada | URL pública del panel, sin barra final. Sin ella, la tarjeta de Slack no lleva el botón "Open in panel". |

### Por qué `railway.json` está así

- **`numReplicas: 1`.** La cola reclama por reloj las tareas de más de 30 minutos
  y no distingue un worker muerto de uno lento: con dos réplicas, una
  investigación lenta puede pagarse dos veces.
- **`overlapSeconds: 0`.** Es el tiempo que el despliegue viejo convive con el
  nuevo *antes* de recibir la señal de parada. Durante ese solape los dos cogen
  tareas, que es el mismo riesgo que tener dos réplicas.
- **`drainingSeconds: 300`.** Margen entre el SIGTERM y el SIGKILL. Aquí sí
  pueden convivir dos: el viejo, al recibir la señal, deja de coger tareas y
  solo termina la que tiene entre manos. Si una investigación dura más, la tarea
  se recupera sola a los 30 minutos. Con la base caída, el apagado puede tardar
  hasta 30 segundos más: la espera de una conexión no se entera de la señal.
  Comprobado en local, con el contenedor sin red: mientras el worker está en una
  de sus esperas, `docker stop` sale limpio (código 0) en menos de un segundo.
- **Sin `startCommand`.** Arranca el `CMD` del `Dockerfile`, en forma exec, para
  que Python sea el PID 1 y reciba la señal de parada. Un shell delante se la
  tragaría.
- **`watchPatterns`.** Solo redespliega si cambia el código, las dependencias o
  la propia configuración. Cada redespliegue corta una investigación en curso,
  así que un cambio en `docs/` no debe provocar uno.
- **`sleepApplication: false`.** El worker no recibe tráfico; Railway no debe
  dormirlo por inactividad.

### Probar la imagen en local

```bash
docker build -t handoff-worker:local .
docker run --rm --env-file .env handoff-worker:local handoff cola
```

Con `--env-file .env`, `DATABASE_URL` apunta a `127.0.0.1`, que dentro del
contenedor es el propio contenedor: para llegar a la base local hay que
cambiarlo por `host.docker.internal`.

El primer build tarda unos minutos: `python-jobspy` fija `numpy==1.26.3`, que
no tiene wheel para Python 3.13 y se compila. Los siguientes reutilizan esa capa
mientras no cambie `uv.lock`.

### Segundo servicio: el resumen diario

El email diario (`handoff digest`) no comparte servicio con el worker: es un
segundo servicio de Railway sobre el mismo repositorio, con su propia
configuración (`railway.digest.json` en vez de `railway.json`).

1. En el mismo proyecto de Railway: *New* → *GitHub Repo* → el mismo
   repositorio.
2. En *Settings* → *Config-as-code*, apuntar el servicio a
   `railway.digest.json`.
3. Cargar `DATABASE_URL` (la misma que el worker) más `RESEND_API_KEY`,
   `DIGEST_FROM` y `DIGEST_TO` (ver `.env.example`).
4. Railway ejecuta `handoff digest` con el cron `0 13 * * *` (9:00 en Nueva
   York) y sale solo. `restartPolicyType: "NEVER"`: a diferencia del worker,
   un cron no debe reintentarse solo porque el proceso saliera con código
   distinto de cero -- un email que ya salió no puede reenviarse por un
   reintento ciego (`digest.send_daily` ya se protege de esto por su cuenta,
   pero tampoco hace falta que Railway lo intente).

### Tercer servicio: el receptor de los botones

Los botones de la tarjeta ("Contactado", "Descartar", "Investigar más")
mandan un `block_actions` a `POST /slack/acciones`. Es un tercer servicio de
Railway (`handoff web`, FastAPI servido con Uvicorn) sobre el mismo
repositorio, con su propia configuración (`railway.web.json`).

1. En el mismo proyecto de Railway: *New* → *GitHub Repo* → el mismo
   repositorio.
2. En *Settings* → *Config-as-code*, apuntar el servicio a
   `railway.web.json`.
3. En *Settings* → *Networking*, pulsar **Generate Domain** para obtener un
   dominio público -- este servicio, a diferencia del worker y del digest, sí
   recibe tráfico de fuera.
4. En la app de Slack: *Interactivity & Shortcuts* → **Request URL**:
   `https://<dominio>/slack/acciones`.
5. Cargar las variables de la tabla de abajo.

### Variables

| Variable | Obligatoria | Nota |
|---|---|---|
| `DATABASE_URL` | Sí | La misma que el worker. |
| `HANDOFF_SLACK_BOT_TOKEN` | Sí | El mismo token de bot que usa `slack_writer` para publicar y repintar la tarjeta. |
| `HANDOFF_SLACK_CHANNEL_ID` | Sí | El canal de Handoff; cualquier `channel.id` que llegue distinto se rechaza (200, sin tocar la base). |
| `SLACK_SIGNING_SECRET` | Sí | En la app de Slack: *Settings* → *Basic Information* → **Signing Secret**. Sin ella, el servicio rechaza toda petición con 401 -- falla cerrado. |

`handoff web` lee `$PORT` del entorno en tiempo de ejecución, así que el
`startCommand` de `railway.web.json` puede ser `"handoff web"` sin shell de
por medio: Railway no expande `$PORT` en un comando así, pero el proceso
Python sí lo lee él mismo.

## Entrega (Plan 3)

Del dossier guardado a un clic de Anthony: scoring por banda, tarjeta de Slack
con botones, SMS para lo más caliente y un resumen diario de lo que no
interrumpió. Corre en tres servicios de Railway, cada uno con su propia
configuración (ver "Desplegar el worker en Railway", arriba, para los pasos y
las variables completas de cada uno):

| Servicio | Config | Qué hace | Variables clave |
|---|---|---|---|
| Worker | `railway.json` | Vigila el Slack del Founders Club, investiga y entrega: publica la tarjeta y, si la banda es alta, el SMS | `HANDOFF_SLACK_BOT_TOKEN`, `HANDOFF_SLACK_CHANNEL_ID`, `TWILIO_*` |
| Receptor | `railway.web.json` | Recibe los clics de la tarjeta (`POST /slack/acciones`) y cambia el estado de la persona | `HANDOFF_SLACK_CHANNEL_ID`, `SLACK_SIGNING_SECRET` |
| Resumen diario | `railway.digest.json` | Cron que manda el email de la mañana (señales bajas, miembros nuevos, gasto) | `RESEND_API_KEY`, `DIGEST_FROM`, `DIGEST_TO` |

### La app de Slack de Handoff

Es una app **distinta** de la que lee el Founders Club: esta escribe, aquella
solo lee, y no comparten token a propósito (ver la Invariante 3, más abajo).

1. En api.slack.com/apps → *Create New App* → *From scratch*, en el workspace
   de Handoff (nunca en el del Founders Club).
2. En *OAuth & Permissions* → **Bot Token Scopes**, añadir `chat:write`. Basta
   con ese: `chat.getPermalink` (el enlace real que lleva el SMS) no pide
   ningún scope adicional.
3. *Install to Workspace* y copiar el **Bot User OAuth Token** (`xoxb-…`) a
   `HANDOFF_SLACK_BOT_TOKEN`.
4. Crear el canal donde van a caer las tarjetas y `/invite` al bot ahí dentro.
5. Copiar el ID de ese canal a `HANDOFF_SLACK_CHANNEL_ID`.
6. En *Settings* → *Basic Information*, copiar el **Signing Secret** a
   `SLACK_SIGNING_SECRET`.
7. En *Features* → **Interactivity & Shortcuts**, activarlo y poner como
   **Request URL** la del receptor: `https://<dominio-de-railway>/slack/acciones`.

### Twilio

`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` y `TWILIO_TO` (ver
`.env.example`). Mientras falte cualquiera de las cuatro, el SMS simplemente
no existe: ni se intenta, ni queda un fallo registrado por cada señal alta.

### Resend

`RESEND_API_KEY`, `DIGEST_FROM` (remitente en un **dominio verificado** en
Resend -- de lo contrario el envío falla) y `DIGEST_TO` (destinatarios
separados por comas). Igual que con Twilio, sin las tres el resumen diario no
hace nada, en vez de fallar cada mañana.

### Límites conocidos

- Una entrega cortada por el kill switch o el tope mensual no se reintenta
  sola: queda anotada en `agent_actions`, pero hace falta un `handoff` manual
  o una nueva señal para que esa persona vuelva a tener tarjeta.
- El tope diario del SMS (`sms_por_dia`, 3 por defecto) se cuenta leyendo
  `deliveries`, sin ningún candado entre procesos -- correcto solo porque el
  worker corre con una única réplica (ver `railway.json`, arriba).
- El resumen diario se protege de reenviarse a sí mismo (marca en
  `agent_actions` antes de mandar el email), pero no de dos ejecuciones
  simultáneas: dos crons corriendo a la vez podrían mandar el mismo resumen
  dos veces. El cron de Railway es uno solo, así que no ocurre en la práctica.
- El receptor confía en la ventana de reintento de 5 minutos de la firma de
  Slack (`slack_signature.MAX_AGE_SECONDS`): una petición firmada e
  interceptada dentro de esos 5 minutos podría repetirse.

## Panel web (Plan 4)

Next.js en `panel/`. Lee Supabase directamente con la sesión del usuario: no hay
API propia, y quien decide qué se ve y qué se puede cambiar son las políticas
RLS de `supabase/migrations/0006_panel.sql`.

```bash
cd panel && npm install
npm run dev          # http://localhost:3000
```

Necesita `panel/.env.local` con `NEXT_PUBLIC_SUPABASE_URL` y
`NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` (la clave pública, nunca la de servicio).

**Quién entra.** Supabase deja registrarse a cualquiera, así que iniciar sesión
no basta: solo ven datos los correos de la tabla `panel_users`. No están en el
repositorio porque es público; se añaden a mano:

```sql
insert into panel_users (email) values ('nombre@yourhandoff.com');
```

**Qué puede hacer.** Leer personas, dossiers, mensajes, entregas y costes, y
tres acciones: cambiar el estado de una persona, volver a investigarla y ajustar
umbrales. No puede borrar, ni escribir dossiers, ni tocar el apagado de
emergencia o los topes de dinero. Todo eso lo comprueba `tests/test_panel_rls.py`.

## Radar de cuentas objetivo

Handoff vigila una lista de empresas prospecto y detecta cuándo abren vacantes
(spec: [`2026-09-22-radar-cuentas-objetivo-design.md`](docs/superpowers/specs/2026-09-22-radar-cuentas-objetivo-design.md)).
Las vacantes salen de JobSpy, sin cuenta; LinkedIn con cuenta (la de Sales
Navigator de Anthony, vía Unipile) solo se usa para resolver una vez el id de
cada empresa y para buscar a quien decide cada vacante que se persigue.

```bash
uv run handoff cuentas agregar "Codelco" --dominio codelco.cl [--linkedin-id 16300]
uv run handoff cuentas importar cuentas.csv      # columnas nombre,dominio[,linkedin_id]
uv run handoff cuentas listar                    # vacantes abiertas, mejor score, último error
uv run handoff radar                             # escanea las que toca (más de 20 h)
uv run handoff radar --forzar                    # todas las vigiladas, ya
uv run handoff radar --cuenta <id>               # una sola, le toque o no
uv run handoff senales [--cuenta <id>] [--estado pursued]  # vacantes abiertas por score
uv run handoff decisor <signal_id>               # busca ya al decisor (LinkedIn + GPT-4.1, cuesta)
uv run handoff unipile estado                    # cuenta, uso de hoy frente a topes y horario
```

`handoff worker` pasa el radar en cada ciclo (hasta 5 cuentas por vuelta, para
no parar la cola de research). Cada vacante es una fila de `hiring_signals`
con un score de 0 a 10 calculado por código: nueva 3, abierta 30 días o más +2,
re-publicada +2, tres o más vacantes en la cuenta en 30 días +2, vista en dos
fuentes +1. Las que llevan `radar_dias_para_cerrar` (3) días sin verse se
cierran, salvo si ese día falló algún board. Con score ≥ `radar_auto_min` (7)
pasan solas a `pursued`. Un fallo en una cuenta queda en su `last_scan_error` y
el radar sigue con la siguiente. La herramienta MCP `senales_empresa` devuelve
las vacantes guardadas de una cuenta.

**Decisor (fase 2).** Tras el radar, el worker toma hasta 3 señales `pursued`
por ciclo (las de más score primero) cuya cuenta tiene `linkedin_company_id`:

1. GPT-4.1 con salida estructurada propone 2–4 cargos que deciden esa
   contratación, en el idioma probable de la empresa (stage `decisor_cargos`
   en `llm_calls`; respeta kill switch y tope mensual).
2. Una búsqueda de Sales Navigator por cargo, filtrada por la empresa, 5
   resultados cada una, con los topes y el horario de Unipile.
3. Se deduplican por id de LinkedIn y se ordenan por código: coincidencia de
   las palabras del cargo en el headline o el rol actual, bonus de seniority
   (director, head, VP, gerente, jefe, superintendente, manager, chief…) y
   penalización si su posición actual no es en la empresa. Quedan en
   `decision_candidates` con un `reason` en inglés para el panel; el primero,
   elegido.
4. El elegido entra en `prospects` como `li:<linkedin_id>` (empresa y dominio
   de la cuenta) y en `research_jobs` con motivo `radar` (migración 0013). El
   research no pregunta a Slack por esas personas y usa el dominio de la cuenta
   como si fuera un override. La señal pasa a `researching`, y a `ready` cuando
   el elegido tiene dossier y ningún research abierto.

Sin id de LinkedIn en la cuenta, o con Unipile pausado, fuera de horario, en
su tope o sin claves, la señal se queda `pursued` para otro ciclo; eso se mira
antes de pagar el LLM. Un intento fallido espera 1 h antes de repetirse, y uno
sin candidatos, 24 h (acción `decisor_senal` en `agent_actions`). Si el panel
elige otro candidato (`panel_elegir_candidato`), el siguiente ciclo investiga
al nuevo. La herramienta MCP `buscar_decisor` hace lo mismo que
`handoff decisor` y devuelve los candidatos: usa el LinkedIn de Anthony y
cuesta dinero.

**Topes de Unipile** (tabla `config`, muy por debajo de lo que recomienda
Unipile): `unipile_busquedas_por_dia` 25, `unipile_perfiles_por_dia` 40, solo
de lunes a viernes entre `unipile_hora_inicio` (8) y `unipile_hora_fin` (19)
en `unipile_zona` (`America/New_York`), con una pausa aleatoria de 4 a 15 s
entre llamadas. El conteo diario sale de `agent_actions` (`unipile_busqueda`).
El cliente es de solo lectura: no hay método para invitar, escribir ni mandar
InMail. Si Unipile dice que la cuenta no está OK (401/403, desconectada,
checkpoint), se escribe `unipile_pausado = true`, se avisa por el webhook de
alertas y nada toca LinkedIn hasta que una persona lo reactive (Settings del
panel o `update config set value = 'false'::jsonb where key = 'unipile_pausado'`).
Variables: `UNIPILE_API_KEY`, `UNIPILE_DSN`, `UNIPILE_ACCOUNT_ID`.

## Recordatorios de los mensajes directos

Anthony escribió a un lead por DM, el lead contestó, y se le pasó responder.
El agente lleva la cuenta de qué conversaciones directas están esperando y le
avisa; nunca escribe ni contesta por él.

**Qué se guarda, y nada más** (`dm_rastro`, migración `0027`): el id del DM, el
código del workspace (para el enlace), con quién es, la marca de tiempo del
último mensaje y si lo escribió él o la otra persona. **El texto de un DM no se
guarda en ninguna parte.** De cada conversación se lee un solo mensaje
(`conversations.history` con `limit=1`) y solo se mira su `ts` y su autor. Fuera
quedan los grupos (`mpim`), los canales privados, los bots y Slackbot. El rastro
de una conversación cuyo último mensaje pase de `seguimiento_retencion_dias`
(90) se borra solo. `conversations.mark` no está ni puede estar en la lista
blanca de métodos: leer el rastro no puede marcarle sus DMs como leídos.

El worker da una pasada cada 15 minutos (`ingest/dms.py`, enganchado al bucle
con la misma protección que el radar) y publica **un solo resumen al día** en el
canal de tarjetas, con el bot de Handoff (`delivery/seguimiento.py`). Tres tipos
de caso: *They replied, you haven't* (contestaron hace más de
`seguimiento_horas_para_responder`, 24), *No answer yet* (escribió él hace más
de `seguimiento_dias_sin_respuesta`, 3) y *Marked contacted, no conversation*
(alguien en `contactado` sin ningún DM). Como mucho
`seguimiento_max_por_resumen` (10) líneas, las que esperan su respuesta
primero. Cada línea dice nombre, empresa, cuántos días lleva y el enlace para
abrir la conversación — nunca qué se dijo. Un caso avisado no vuelve hasta que
la conversación cambia (`dm_rastro.avisado_ts`). Respeta `seguimiento_activo`,
el kill switch y el tope mensual, y nunca propaga un error al bucle.

**Hilos, menciones y gente sin ficha** (migración `0038`,
`delivery/seguimiento_canal.py`). Los mismos avisos — mismas cabeceras, mismo
cupo diario, cada caso con su subtítulo — cubren además lo que se escapaba:

- *Thread replies you haven't answered*: alguien respondió en un hilo que abrió
  él, o quien abrió un hilo le contestó a él ahí, y no ha vuelto a escribir en
  ese hilo pasadas `seguimiento_hilo_horas` (24). Necesita `leer_hilos`.
- *Mentions you haven't answered*: lo mencionaron hace más de
  `seguimiento_mencion_horas` (4) y desde entonces ni escribió en ese hilo (o en
  ese canal, si la mención no está en un hilo) ni reaccionó a ella.
- *Direct messages from people who aren't leads yet*: el "They replied" para
  gente sin ficha. Nace apagado (`seguimiento_sin_ficha_activo`), porque
  enseña en el canal del equipo con quién habla él fuera de sus leads. Sigue
  sin guardarse texto, y el nombre se le pregunta a Slack al avisar, sin
  guardarlo.

Un recordatorio de algo que ya contestó es peor que no recordar, y la base va
por detrás de Slack (los hilos llegan por barridos, las reacciones no se
guardan). Por eso lo que sale de la base son candidatos, y cada uno se comprueba
en vivo contra Slack justo antes de publicarse, solo con métodos de lectura: si
ya contestó se apunta y no vuelve; si Slack no contesta o hay duda, no se avisa.
Con `leer_hilos` apagado no hay casos de hilo ni se llama a
`conversations.replies`. Solo cuenta lo que llegó después de la última vez que
se tocó cada interruptor (`config.updated_at`): encenderlo no vacía en el canal
lo que llevaba días esperando. Un mismo hilo o mención interrumpe como mucho
`seguimiento_canal_max_avisos` (3) veces y todo caduca a los
`seguimiento_caduca_dias` (7). Todo es por reglas: ni un modelo ni una cita.

El panel lo muestra en la ficha de la persona (sección **Conversation**) y marca
en **Today** a quien espera respuesta; los umbrales y el interruptor se editan en
Settings. La herramienta MCP de lectura `get_attention_list` (con
`section="replies"`) responde "¿a quién le debo respuesta?"; lo que sale de los mensajes
directos solo lo ven los correos de `dm_historial_emails`.

## Prioridad de los avisos y resumen del día

Todo cae en un mismo canal, así que cada aviso dice cuánto corre (migración
`0039`). Tres niveles — **ACT NOW**, **TODAY**, **FYI** — decididos por reglas
fijas, sin modelo, en un solo sitio: `delivery/prioridad.py` (la tabla entera
está en el docstring de `nivel`). El nivel depende del tipo de aviso y de datos
que ya existían: la banda del dossier, la confianza de la señal y si quien
espera es un lead caliente (encaje alto o medio, o ya `contactado`/`cliente`).
La marca va delante de la cabecera (`🔴 *ACT NOW* · 🔥 *HIGH SIGNAL* · fit 3/3`)
y delante del texto de la notificación del móvil; lo que distingue a cada tipo
sigue intacto detrás. Al pulsar "Contacted" o "Discard" la tarjeta pierde la
marca. El SMS no cambia: solo existe para la señal alta. `prioridad_activa`
apaga las marcas. Esto es orden y presentación: ningún tope ni disparador cambia.

**El resumen del día** (`delivery/resumen_prioridad.py`): un mensaje al día a
partir de `resumen_prioridad_hora` (8) en `zona_horaria`, con lo que sigue
pendiente agrupado por nivel, como mucho `resumen_prioridad_max_por_nivel` (5)
líneas por nivel y un enlace en cada una. Entran las personas con tarjeta o con
un "they asked" de los últimos `resumen_prioridad_dias` (7) que nadie ha marcado
`contactado` ni `descartado`, los casos del seguimiento (ya comprobados en vivo
contra Slack), las presentaciones de las últimas 48 horas sin saludar (también
comprobadas en vivo) y la credencial del lector si está caducada. **Absorbe el
resumen diario de seguimiento ("FOLLOW-UPS")**: con `resumen_prioridad_activo`
encendido aquel no se publica y sus casos salen aquí, marcados como avisados
con la misma función; apagado, vuelve el de siempre. Nunca los dos el mismo
día. Se reserva antes de publicar (`resumenes_prioridad`, una fila por día); si
a la hora no hay nada pendiente no se publica y el día queda cerrado; si Slack
falla se reintenta hasta tres veces.

El panel ordena **Today** con las mismas reglas (`panel/lib/prioridad.ts`), y
los dos interruptores y los tres números se editan en Settings.

## Una tarjeta por persona, y el reporte semanal de empresas contratando

Migración `0040`. Dos cosas que AG señaló el 2026-11-20.

**Tarjetas repetidas (un fallo).** Una persona llegó a recibir 12 tarjetas en
tres días. La cadena tenía tres eslabones y se arregla en los tres, porque
cualquiera solo deja el agujero abierto:

1. *Una persona se encola como miembro nuevo una vez.* El diff de padrones
   (`ingest/watcher.py`) lleva una foto por canal, así que quien entraba al club
   era "nuevo" en cada canal donde aparecía, cada vez con la tarea anterior ya
   terminada. Ahora quien ya figura en el padrón de otro canal no es nuevo, y
   `queue.enqueue_miembro_nuevo` no encola a quien ya tuvo una tarea
   `miembro_nuevo` o ya tiene ficha.
2. *Un research que salió mal no se rehace sin freno* (`research/reintentos.py`):
   24 horas entre intentos y dos reintentos automáticos; el resolver tampoco
   reencola a un `incompleto` que está esperando. El research manual ("Help the
   research", `--forzar`) no pasa por ese freno.
3. *Una tarjeta por persona y plazo* (`delivery/deliver.py`): dentro de
   `tarjeta_dias_misma_persona` (7) días solo sale otra si la banda subió o el
   research se pidió a mano. La versión nueva del dossier queda en `deliveries`
   apuntando a la tarjeta que ya salió (`detail.repite_de`), para que el resumen
   del día y Today sigan viendo a la persona. El SMS sigue la misma regla.

**"Tiene vacantes abiertas" no es una señal alta (una petición).** Cuando la
única prueba del encaje son vacantes publicadas (`encaje_handoff.evidencia =
"vacantes"`) la persona no pidió nada, y AG no puede hacer nada con el aviso.
La regla vive en `delivery/bands.py` (`va_al_reporte`): esas fichas quedan en
banda baja —sin tarjeta ni SMS, sea cual sea la nota— y tampoco salen como
"señal baja" en el email diario. Dos excepciones: `vacantes_solo_reporte`
apagado, y las personas del radar de cuentas (`li:`), donde la vacante es el
motivo del encargo. Quien dice con sus palabras que necesita algo
(`necesidad_declarada`, o un "they asked") sigue saliendo en el momento.

A cambio hay **un reporte semanal** (`delivery/reporte_contratando.py`): un
mensaje el día `reporte_contratando_dia` (1, lunes) a partir de
`reporte_contratando_hora` (9) en `zona_horaria`, con las empresas vistas con
vacantes en los últimos `reporte_contratando_dias` (7) días. Una línea por
empresa —empresa, el miembro y su cargo, cuántas vacantes y de qué (primero los
roles que Handoff cubre), su LinkedIn y su ficha—, lo más accionable arriba y
como mucho `reporte_contratando_max` (15). Lleva la marca **FYI**: nadie de esa
lista espera nada. Se reserva antes de publicar (`reportes_contratando`, una
fila por semana), solo sale el día que toca (encenderlo a media semana no
publica nada), el primero solo mira su ventana, una empresa no se repite en un
mes, y sin nada que listar no se publica. Todo se ajusta en Settings.

## El enlace "Open in app" y el tope de los avisos de canal

Migración `0041`. Dos arreglos:

**El enlace para el teléfono** (`delivery/enlace_app.py`). El enlace web al
mensaje original (`chat.getPermalink`) va bien en el ordenador; en el teléfono
deja a AG en la app sin llegar al mensaje. Cada aviso que enlaza a un mensaje
del Founders Club lleva ahora, junto al enlace web, un segundo enlace **"Open in
app"** con el esquema `slack://`:

```
slack://channel?team=<T…>&id=<C…>&message=<ts>[&thread_ts=<ts del principal>]
```

`team` e `id` son el formato documentado por Slack; `message` y `thread_ts` no
están documentados (si la app los ignora, abre igual el canal correcto). El
formato vive en una sola función (`enlace_app._url`), va siempre como enlace de
texto y nunca en un botón, y un test impide que nadie más escriba `slack://`. El
código del workspace sale de `auth.test` (ningún método nuevo de Slack) y el
worker lo guarda en `config` (`founders_club_team_id`). Sin él, o con
`enlace_app_activo` apagado, los avisos salen solo con el enlace web.

**El tope de menciones y presentaciones** (`signals/eventos.py`). El tope cuenta
los avisos que SALIERON hoy (`eventos_canal.publicado_at`), no los eventos
apuntados hoy. Y un evento pendiente cuyo mensaje tiene más de
`eventos_edad_maxima_horas` (24) no se publica nunca: se cierra como `omitida`,
también con el tope en 0. Subir un tope o encender un interruptor no puede
soltar un atraso.

## Invariantes del proyecto

Romper cualquiera de estas es un bug, no una preferencia:

1. **Todo cambio de esquema es un archivo en `supabase/migrations/`.** Lo que se
   crea clicando en Studio no viaja a Supabase Cloud.
2. **Ninguna llamada de pago sin pasar por el ledger.** El LLM se toca solo a
   través de `llm.complete()`; usar el SDK de OpenAI directamente se salta el
   kill switch y el registro de coste.
3. **El agente nunca escribe en el Slack del Founders Club.** Ni mensajes, ni
   reacciones, ni DMs, ni marcar nada como leído.
4. **Todo lo que se descarga de la web es entrada hostil.** Las URLs vienen de
   buscadores y de links que pega gente en un Slack ajeno.
5. **RLS activado en toda tabla nueva.** Al migrar a Cloud la anon key es
   pública; denegar por defecto es lo único que separa internet de los dossiers.
6. **Del contenido de un mensaje directo no se guarda nada.** Del rastro de sus
   DMs solo salen el cuándo y el con quién (ver arriba).

## Comandos

```bash
uv run pytest                                   # 1076 tests
supabase db reset                               # rehace el esquema desde cero
docker compose -f docker-compose.searxng.yml logs -f
```

La suite nunca toca los datos de desarrollo: en cada sesión borra y recrea la
base `handoff_test` desde las migraciones, conectándose como administrador por
`TEST_ADMIN_DATABASE_URL` (por defecto el Postgres local de Supabase en el
puerto 54332).

Para probar los flujos completos a mano (mensaje entrante, botones de la
tarjeta, SMS, resumen diario) sin depender del Slack del Founders Club, ver
[`docs/pruebas-manuales.md`](docs/pruebas-manuales.md) y `scripts/simular.py`.

Parar todo el gasto sin redeploy:

```sql
update config set value = 'true'::jsonb where key = 'kill_switch';
```

## Pendiente

- **Dominio adivinado**: `resolve_domain` toma el primer resultado que no es un
  directorio o una red social; sigue pudiendo equivocarse de empresa (más
  estricto desde el Plan 2b, pero no infalible).
- **Lock por persona en la CLI manual**: `handoff research`/`research-batch` no
  pasan por la cola, así que su propio candado sigue pendiente (ver "Límites
  conocidos" de la ingesta, arriba).
- **Respuestas en hilos**: `conversations.replies` sigue sin leerse (ver
  "Límites conocidos" de la ingesta, arriba); scoring y permalinks ya se
  resolvieron en el Plan 3 (ver "Entrega (Plan 3)", arriba).
