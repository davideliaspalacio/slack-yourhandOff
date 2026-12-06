"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { createClient } from "@/lib/supabase/server";
import { ESTADOS_EDITABLES } from "@/lib/format";

// Las acciones del panel. RLS rechaza cualquier cosa fuera de ellas; estas
// comprobaciones solo evitan viajes inútiles y dan mensajes claros.

export async function cambiarEstado(formData: FormData) {
  const id = String(formData.get("id"));
  const estado = String(formData.get("estado"));
  if (!ESTADOS_EDITABLES.includes(estado)) return;
  const supabase = await createClient();
  await supabase.from("prospects")
    .update({ state: estado, updated_at: new Date().toISOString() })
    .eq("id", id);
  revalidatePath(`/personas/${id}`);
  revalidatePath("/personas");
  revalidatePath("/");
}

export async function volverAInvestigar(formData: FormData) {
  const id = String(formData.get("id"));
  const supabase = await createClient();
  // El slack_user_id se lee de la base por el id de la persona, no del
  // formulario: si viniera del navegador, alguien con acceso podría encolar
  // research de cualquier id inventado y gastar dinero del presupuesto.
  const { data: persona } = await supabase
    .from("prospects")
    .select("slack_user_id")
    .eq("id", id)
    .single();
  if (!persona) return;
  // La cola solo admite una tarea abierta por persona: un segundo clic choca
  // contra el índice y no encola nada.
  await supabase
    .from("research_jobs")
    .insert({ slack_user_id: persona.slack_user_id, reason: "manual" });
  revalidatePath(`/personas/${id}`);
}

export type AyudarResearchState = { error?: string };

// Lo que el equipo ya sabe y el agente no: el nombre real de la empresa
// cuando el título de Slack lo dice mal o no lo dice, la web, enlaces sueltos
// (noticias, blog, la página de equipo, hasta un perfil de LinkedIn que nunca
// se descarga pero sí se lista) y notas libres para orientar el encaje.
// panel_ayudar_research (RLS, 0008_ayuda_research.sql) normaliza y valida
// las cuatro cosas, guarda el override y -- si la persona no está descartada
// -- encola un research manual, igual que panel_corregir_web (que sigue
// existiendo tal cual, por si algo de producción todavía la llama). Todo lo
// que este action hace es partir los enlaces por línea y pasar el error de
// la función a la pantalla: la validación de verdad vive en la base.
export async function ayudarResearch(
  _previo: AyudarResearchState,
  formData: FormData,
): Promise<AyudarResearchState> {
  const id = String(formData.get("id"));
  const empresa = String(formData.get("empresa") ?? "");
  const dominio = String(formData.get("dominio") ?? "");
  const notas = String(formData.get("notas") ?? "");
  const links = String(formData.get("links") ?? "")
    .split("\n")
    .map((link) => link.trim())
    .filter(Boolean);
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_ayudar_research", {
    p_prospect: id,
    p_empresa: empresa,
    p_dominio: dominio,
    p_links: links,
    p_notas: notas,
  });
  if (error) return { error: error.message };
  revalidatePath(`/personas/${id}`);
  return {};
}

export type SimularPersonaState = { error?: string; id?: string };

// Modo de pruebas: lo mismo que scripts/simular.py mensaje, pero desde el
// panel y sin tocar Python. panel_simular_persona (RLS, 0010_modo_pruebas.sql)
// calcula el slack_user_id falso, guarda la persona y su mensaje (si lo hay,
// tal como lo dejaría el vigilante de Slack) y encola un research manual. El
// panel nunca corre el research en sí: eso lo hace el worker de Railway, que
// ya sabe drenar research_jobs.
export async function simularPersona(
  _previo: SimularPersonaState,
  formData: FormData,
): Promise<SimularPersonaState> {
  const nombre = String(formData.get("nombre") ?? "");
  const empresa = String(formData.get("empresa") ?? "");
  const web = String(formData.get("web") ?? "");
  const mensaje = String(formData.get("mensaje") ?? "");
  const notas = String(formData.get("notas") ?? "");
  const links = String(formData.get("links") ?? "")
    .split("\n")
    .map((link) => link.trim())
    .filter(Boolean);
  // Un checkbox sin marcar no manda ningún campo: su ausencia es "no publicar".
  const publicarTarjeta = formData.get("publicar_tarjeta") != null;
  const supabase = await createClient();
  const { data, error } = await supabase.rpc("panel_simular_persona", {
    p_nombre: nombre,
    p_empresa: empresa,
    p_web: web,
    p_mensaje: mensaje,
    p_links: links,
    p_notas: notas,
    p_sin_tarjeta: !publicarTarjeta,
  });
  if (error) return { error: error.message };
  revalidatePath("/pruebas");
  return { id: data as string };
}

export type BorrarSimuladosResult = { borrados: number } | { error: string };

// Borra solo lo que este modo (o scripts/simular.py, o tarjeta_prueba.py) creó
// -- panel_borrar_simulados nunca toca a nadie más. No es un <form action>
// normal porque el botón necesita el número de personas borradas para
// mostrarlo, así que un componente cliente la llama directamente.
export async function borrarSimulados(): Promise<BorrarSimuladosResult> {
  const supabase = await createClient();
  const { data, error } = await supabase.rpc("panel_borrar_simulados");
  if (error) return { error: error.message };
  revalidatePath("/pruebas");
  return { borrados: data as number };
}

export async function refrescarPruebas() {
  revalidatePath("/pruebas");
}

export async function guardarUmbral(formData: FormData) {
  const key = String(formData.get("key"));
  const value = Number(formData.get("value"));
  if (!Number.isInteger(value) || value < 0) return;
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value, updated_at: new Date().toISOString() })
    .eq("key", key);
  revalidatePath("/ajustes");
}

// Radar de cuentas objetivo. Todo pasa por las funciones de
// 0012_radar_cuentas.sql, que validan y deciden; aquí solo se lee el
// formulario y se devuelve el error de la base a la pantalla.

// Vuelta a la página desde la que se pulsó el botón, con el aviso o el error
// en la query. Solo se admiten rutas propias del radar: el campo viene del
// navegador y no puede convertirse en un redirect a cualquier sitio.
function volverA(formData: FormData, params: Record<string, string>): never {
  const volver = String(formData.get("volver") ?? "");
  const [ruta, query] = volver.split("?");
  const base = /^\/(cuentas|senales)(\/[0-9a-f-]{36})?$/.test(ruta) ? ruta : "/cuentas";
  const q = new URLSearchParams(query ?? "");
  q.delete("error");
  q.delete("aviso");
  for (const [k, v] of Object.entries(params)) q.set(k, v);
  redirect(`${base}${q.size ? `?${q}` : ""}`);
}

// Con el error vuelven los campos: React vacía el formulario tras la acción
// y así no hay que reescribirlo todo por un dominio mal puesto.
export type AgregarCuentaState = { error?: string; nombre?: string; dominio?: string; linkedin?: string };

// Add account: panel_agregar_cuenta normaliza el dominio y reutiliza la
// cuenta si ya existía; con el id que devuelve se abre su ficha.
export async function agregarCuenta(
  _previo: AgregarCuentaState,
  formData: FormData,
): Promise<AgregarCuentaState> {
  const nombre = String(formData.get("nombre") ?? "");
  const dominio = String(formData.get("dominio") ?? "");
  const linkedin = String(formData.get("linkedin") ?? "");
  const supabase = await createClient();
  const { data, error } = await supabase.rpc("panel_agregar_cuenta", {
    p_nombre: nombre,
    p_dominio: dominio,
    p_linkedin_company_id: linkedin,
  });
  if (error) return { error: error.message, nombre, dominio, linkedin };
  revalidatePath("/cuentas");
  redirect(`/cuentas/${data as string}`);
}

// Pause / Resume.
export async function estadoCuenta(formData: FormData) {
  const id = String(formData.get("id"));
  const estado = String(formData.get("estado"));
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_estado_cuenta", { p_id: id, p_estado: estado });
  if (error) volverA(formData, { error: `Couldn't change the account status: ${error.message}` });
  revalidatePath("/cuentas");
  revalidatePath(`/cuentas/${id}`);
  volverA(formData, {});
}

// Scan now: la base olvida el último escaneo y el siguiente ciclo del worker
// la escanea. El panel nunca corre el radar.
export async function escanearCuenta(formData: FormData) {
  const id = String(formData.get("id"));
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_escanear_cuenta", { p_id: id });
  if (error) volverA(formData, { error: `Couldn't queue the scan: ${error.message}` });
  revalidatePath("/cuentas");
  revalidatePath(`/cuentas/${id}`);
  volverA(formData, { aviso: "Queued for the next cycle" });
}

const ACCIONES_SENAL_VALIDAS = ["pursue", "dismiss", "snooze"];

// Pursue / Dismiss / Snooze. panel_accion_senal decide desde qué estados se
// puede: si la señal cambió entre que se pintó la página y el clic, su error
// llega a la pantalla.
export async function accionSenal(formData: FormData) {
  const id = String(formData.get("id"));
  const accion = String(formData.get("accion"));
  if (!ACCIONES_SENAL_VALIDAS.includes(accion)) {
    volverA(formData, { error: `Unknown action: ${accion}` });
  }
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_accion_senal", { p_id: id, p_accion: accion });
  if (error) volverA(formData, { error: `Couldn't update the role: ${error.message}` });
  revalidatePath("/senales");
  revalidatePath("/cuentas", "layout");
  volverA(formData, {});
}

// Choose: marca a este candidato como el decisor de su vacante y desmarca al
// anterior.
export async function elegirCandidato(formData: FormData) {
  const id = String(formData.get("id"));
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_elegir_candidato", { p_id: id });
  if (error) volverA(formData, { error: `Couldn't choose this person: ${error.message}` });
  revalidatePath("/cuentas", "layout");
  volverA(formData, {});
}

// unipile_pausado es un booleano, no un número: guardarUmbral no sirve. La
// política panel_ajusta_radar (0012) es la que permite tocar esta clave.
export async function guardarPausaUnipile(formData: FormData) {
  const pausado = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: pausado, updated_at: new Date().toISOString() })
    .eq("key", "unipile_pausado");
  revalidatePath("/ajustes");
}

// exigir_evidencia también es un booleano. La política panel_ajusta_evidencia
// (0020) es la que permite tocar esta clave, y solo con true o false.
export async function guardarExigirEvidencia(formData: FormData) {
  const exigir = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: exigir, updated_at: new Date().toISOString() })
    .eq("key", "exigir_evidencia");
  revalidatePath("/ajustes");
}

// seguimiento_activo también es un booleano: el interruptor del rastro de los
// mensajes directos y de sus recordatorios. La política panel_ajusta_seguimiento
// (0027) es la que permite tocar esta clave, y solo con true o false. Apagarlo
// para el rastro entero: el worker deja de leer los DMs.
export async function guardarSeguimientoActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "seguimiento_activo");
  revalidatePath("/ajustes");
}

// Los tres interruptores de 0038 (hilos, menciones y gente sin ficha) son booleanos y
// comparten acción: la clave viene del formulario, así que se comprueba contra la lista
// antes de tocar nada. La política panel_ajusta_seguimiento_canal es la que permite
// estas tres claves, y solo con true o false. `updated_at` importa aquí más que en los
// demás: el worker solo recuerda lo que llegó DESPUÉS de la última vez que se tocó el
// interruptor, para que encenderlo no vacíe en el canal lo que llevaba días esperando.
const INTERRUPTORES_SEGUIMIENTO = [
  "seguimiento_hilos_activo", "seguimiento_menciones_activo", "seguimiento_sin_ficha_activo",
];

export async function guardarSeguimientoInterruptor(formData: FormData) {
  const key = String(formData.get("key"));
  if (!INTERRUPTORES_SEGUIMIENTO.includes(key)) return;
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", key);
  revalidatePath("/ajustes");
}

// Los dos interruptores de 0039 (la marca de prioridad de cada aviso y el resumen del
// día) son booleanos y comparten acción, igual que los de 0038: la clave viene del
// formulario y se comprueba contra la lista antes de tocar nada. La política
// panel_ajusta_prioridad es la que permite estas dos claves, y solo con true o false.
// Las tres numéricas (hora, tope por nivel y días) pasan por guardarUmbral.
// resumen_evento_activo (0049, política panel_ajusta_resumen_evento) va con ellos: es
// otro resumen, booleano igual; su hora también pasa por guardarUmbral.
const INTERRUPTORES_PRIORIDAD = [
  "prioridad_activa", "resumen_prioridad_activo", "resumen_evento_activo",
];

export async function guardarPrioridadInterruptor(formData: FormData) {
  const key = String(formData.get("key"));
  if (!INTERRUPTORES_PRIORIDAD.includes(key)) return;
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", key);
  revalidatePath("/ajustes");
}

// enlace_app_activo también es un booleano: el interruptor del enlace "Open in app" que
// los avisos llevan junto al enlace web, para abrir el mensaje en el teléfono
// (delivery/enlace_app.py). La política panel_ajusta_enlace_app (0041) es la que permite
// tocar esta clave, y solo con true o false. eventos_edad_maxima_horas pasa por
// guardarUmbral.
export async function guardarEnlaceAppActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "enlace_app_activo");
  revalidatePath("/ajustes");
}

// Los dos interruptores de 0040 (la regla de "solo vacantes" y el reporte semanal de
// empresas contratando) son booleanos y comparten acción, igual que los de 0039: la
// clave viene del formulario y se comprueba contra la lista antes de tocar nada. La
// política panel_ajusta_repetidas_y_reporte es la que permite estas dos claves, y solo
// con true o false. Las numéricas (plazos, día, hora, ventana y tope) pasan por
// guardarUmbral.
const INTERRUPTORES_REPORTE = ["vacantes_solo_reporte", "reporte_contratando_activo"];

export async function guardarReporteInterruptor(formData: FormData) {
  const key = String(formData.get("key"));
  if (!INTERRUPTORES_REPORTE.includes(key)) return;
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", key);
  revalidatePath("/ajustes");
  revalidatePath("/");
}

// dm_texto_activo también es un booleano: el interruptor de leer el texto de los
// DMs de Anthony con sus leads para sugerirle respuestas. La política
// panel_ajusta_dm_texto (0031) es la que permite tocar esta clave, y solo con true
// o false. El panel no puede borrar el texto (dm_mensajes no tiene permisos para
// él): al apagarlo, lo borra el worker en su pasada siguiente (ingest/dm_texto.py).
export async function guardarDmTextoActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "dm_texto_activo");
  revalidatePath("/ajustes");
}

// chat_responder_activo también es un booleano: el interruptor de poder contestar en el
// Founders Club desde el panel, con el nombre de Anthony. La política panel_ajusta_chat
// (0034) es la que permite tocar esta clave, y solo con true o false. Apagado, el chat es
// de solo lectura y el worker rechaza cualquier envío (tools/respondedor). Nace apagado:
// escribir en un workspace ajeno no puede ser el valor por omisión de nada.
// chat_mensajes_por_dia pasa por guardarUmbral.
export async function guardarChatResponderActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "chat_responder_activo");
  revalidatePath("/ajustes");
}

// hubspot_activo también es un booleano: el interruptor de llevar los leads ya
// contactados al CRM. La política panel_ajusta_hubspot (0035) es la que permite
// tocar esta clave, y solo con true o false. hubspot_por_dia pasa por guardarUmbral.
// Nace apagado: escribir en el CRM del equipo comercial no se enciende solo, y
// encenderlo no sube el histórico (eso es `handoff hubspot-backfill`, a mano).
export async function guardarHubspotActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "hubspot_activo");
  revalidatePath("/ajustes");
}

export type TokenHubspotState = { error?: string; ok?: boolean };

// La llave de HubSpot, igual que la credencial del Founders Club: de solo
// escritura. El panel la manda a panel_guardar_token_hubspot (0035), que valida
// que no venga recortada, y nunca puede leerla de vuelta (solo si hay una y sus
// cuatro últimos, con el estado).
export async function guardarTokenHubspot(
  _previo: TokenHubspotState,
  formData: FormData,
): Promise<TokenHubspotState> {
  const token = String(formData.get("token") ?? "");
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_guardar_token_hubspot", { p_token: token });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return { ok: true };
}

export async function borrarTokenHubspot(): Promise<{ error?: string }> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_borrar_token_hubspot");
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return {};
}

// Dominio del worker (el servicio web de Railway: el mismo que recibe los botones de
// Slack y sirve el MCP). WORKER_URL si está puesto; si no, se deduce de MCP_PUBLIC_URL
// quitándole el /mcp, que es la misma URL con otra ruta.
const WORKER_URL = (
  process.env.WORKER_URL ??
  (process.env.MCP_PUBLIC_URL ?? "https://buttons-slack-production.up.railway.app/mcp")
).replace(/\/mcp\/?$/, "").replace(/\/$/, "");

export type EnviarMensajeState = { ok?: boolean; error?: string; ts?: string };

// Contestar en el Founders Club como Anthony (0034). El panel NO habla con Slack: la
// credencial de sesión de AG vive en el worker y no sale de él, así que esto solo lleva
// el texto hasta POST /panel/chat/enviar y trae su respuesta. Quien decide es el worker
// -- el permiso puede_responder, el interruptor, el tope diario, el destino -- y la
// comprobación de aquí abajo solo evita un viaje inútil cuando no hay sesión.
//
// El correo del autor NO se manda: el worker lo saca del access token contra Supabase
// Auth. Si viajara en el cuerpo, la fila de auditoría diría lo que dijera el formulario,
// y el mensaje sale en Slack firmado por Anthony: quién lo escribió de verdad es lo único
// que no puede ser un campo que alguien rellene.
export async function enviarMensaje(formData: FormData): Promise<EnviarMensajeState> {
  const destino = String(formData.get("destino") ?? "").trim();
  const texto = String(formData.get("texto") ?? "");
  const threadTs = String(formData.get("thread_ts") ?? "").trim();
  if (!texto.trim()) return { error: "Write something before sending." };

  const supabase = await createClient();
  // getUser() valida la sesión contra Supabase; getSession() da el access token que el
  // worker va a cambiar por este mismo correo.
  const [{ data: { user } }, { data: { session } }] = await Promise.all([
    supabase.auth.getUser(),
    supabase.auth.getSession(),
  ]);
  if (!user || !session) return { error: "Sign in again to send messages." };

  let respuesta: Response;
  try {
    respuesta = await fetch(`${WORKER_URL}/panel/chat/enviar`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${session.access_token}`,
      },
      body: JSON.stringify({ destino, texto, thread_ts: threadTs || null }),
      cache: "no-store",
    });
  } catch {
    // Nunca el error entero: lleva la URL y las cabeceras, y una de ellas es la sesión.
    return { error: "Could not reach the worker. Nothing was sent; try again." };
  }

  let datos: EnviarMensajeState | null = null;
  try {
    datos = (await respuesta.json()) as EnviarMensajeState;
  } catch {
    datos = null;
  }
  if (!respuesta.ok && !datos?.error) {
    return { error: "Could not send the message. Nothing was sent; try again." };
  }
  if (!datos?.ok) return { error: datos?.error ?? "Could not send the message." };

  // La vista del chat la pinta otro (app/(panel)/chat): lo que acaba de salir tiene que
  // aparecer en ella sin que nadie recargue a mano.
  revalidatePath("/chat");
  return { ok: true, ts: datos.ts };
}

export async function salir() {
  const supabase = await createClient();
  await supabase.auth.signOut();
  redirect("/login");
}

export type TokenSlackState = { error?: string; ok?: boolean };

// La credencial del Founders Club es de solo escritura: el panel la manda a
// panel_guardar_token_slack (0014 y 0015), que valida prefijos y largo, y nunca
// puede leerla de vuelta (solo el tipo y el sufijo, con el estado). Un token de
// app (xoxp-) va solo; uno de sesión (xoxc-) lleva la cookie d (xoxd-).
export async function guardarTokenSlack(
  _previo: TokenSlackState,
  formData: FormData,
): Promise<TokenSlackState> {
  const token = String(formData.get("token") ?? "");
  const cookie = String(formData.get("cookie") ?? "").trim();
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_guardar_token_slack", {
    p_token: token,
    p_cookie: cookie === "" ? null : cookie,
  });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return { ok: true };
}

export async function borrarTokenSlack(): Promise<{ error?: string }> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_borrar_token_slack");
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return {};
}

export type CanalesState = { error?: string; ok?: boolean };

// Los canales que vigila el agente (panel_guardar_canales, 0016): el formulario
// manda IDs separados por comas y la función normaliza (trim, mayúsculas,
// duplicados) y valida. Vacío es válido: quita el valor del panel.
export async function guardarCanales(
  _previo: CanalesState,
  formData: FormData,
): Promise<CanalesState> {
  const canales = String(formData.get("canales") ?? "").split(",");
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_guardar_canales", { p_canales: canales });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return { ok: true };
}

export type TokenMcpState = { error?: string; token?: string };

// Conectar el Claude de cada persona al MCP remoto (lectura y cambios acotados)
// (panel_crear_token_mcp, 0023). La función devuelve el token en claro UNA vez:
// aquí solo se pasa a la pantalla, no se guarda ni se registra en ningún sitio, y
// la base se queda con su hash. Los errores (máximo de tokens, nombre inválido)
// los pone la base y salen tal cual.
export async function crearTokenMcp(
  _previo: TokenMcpState,
  formData: FormData,
): Promise<TokenMcpState> {
  const nombre = String(formData.get("nombre") ?? "");
  const supabase = await createClient();
  const { data, error } = await supabase.rpc("panel_crear_token_mcp", { p_nombre: nombre });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return { token: String(data) };
}

// Revocar surte efecto al instante: el MCP mira revocado_at en cada petición.
export async function revocarTokenMcp(id: string): Promise<{ error?: string }> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_revocar_token_mcp", { p_id: id });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return {};
}

// Desconectar una sesión OAuth (panel_revocar_sesion_oauth, 0026): lo que se corta es la
// autorización entera, no un token, así que el Claude que la usaba deja de entrar en la
// petición siguiente y tampoco puede renovarse.
export async function revocarSesionOauth(id: string): Promise<{ error?: string }> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_revocar_sesion_oauth", { p_id: id });
  if (error) return { error: error.message };
  revalidatePath("/ajustes");
  return {};
}

// slack_canales_todos también es un booleano: el modo automático de canales. La política
// panel_ajusta_canales_todos (0028) es la que permite tocar esta clave, y solo con true o
// false. Encendido, el worker vigila todos los canales donde está la cuenta lectora y la
// lista de abajo deja de usarse (no se borra: vuelve a gobernar al apagarlo).
export async function guardarCanalesTodos(formData: FormData) {
  const todos = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: todos, updated_at: new Date().toISOString() })
    .eq("key", "slack_canales_todos");
  revalidatePath("/ajustes");
}

// leer_hilos también es un booleano: leer las respuestas de los hilos de los canales
// vigilados. La política panel_ajusta_hilos (0032) es la que permite tocar esta clave, y
// solo con true o false. Es de lectura (conversations.replies): encenderlo no escribe nada
// en el Founders Club. hilos_dias y hilos_por_vuelta pasan por guardarUmbral.
export async function guardarLeerHilos(formData: FormData) {
  const leer = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: leer, updated_at: new Date().toISOString() })
    .eq("key", "leer_hilos");
  revalidatePath("/ajustes");
}

// canal_presentaciones es una cadena (el id del canal) y no un número, así que no pasa
// por guardarUmbral. La política panel_ajusta_eventos (0030) es la que permite tocarla,
// y solo con una cadena. Vacío = no se avisa de presentaciones.
export async function guardarCanalPresentaciones(formData: FormData) {
  const canal = String(formData.get("value") ?? "").trim().toUpperCase();
  // Un id mal escrito se ignora en silencio, igual que en guardarUmbral: el campo
  // conserva lo que había y la ayuda de debajo dice el formato.
  if (canal && !/^[CG][A-Z0-9]{5,}$/.test(canal)) return;
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: canal, updated_at: new Date().toISOString() })
    .eq("key", "canal_presentaciones");
  revalidatePath("/ajustes");
}

// canal_introducciones y canal_dms (0051): a qué canal del Slack de Handoff van las
// presentaciones y lo que sale de los mensajes directos. Cadenas, como
// canal_presentaciones; la política panel_ajusta_canales_destino deja tocar estas dos
// claves y solo con un id de canal o vacío. Vacío = todo sigue en el canal principal.
// A diferencia de canal_presentaciones, aquí un valor que no vale se dice en pantalla:
// pegar por error un canal del Founders Club (los dos campos se parecen) tiene que
// verse, no quedarse guardado sin efecto.
const CANALES_DESTINO = ["canal_introducciones", "canal_dms"];

export type CanalDestinoState = { error?: string; ok?: boolean };

export async function guardarCanalDestino(
  _previo: CanalDestinoState,
  formData: FormData,
): Promise<CanalDestinoState> {
  const clave = String(formData.get("key") ?? "");
  if (!CANALES_DESTINO.includes(clave)) return { error: "Unknown setting." };
  const canal = String(formData.get("value") ?? "").trim().toUpperCase();
  if (canal && !/^[CG][A-Z0-9]{8,}$/.test(canal)) {
    return { error: "That is not a Slack channel ID. It looks like C0123456789." };
  }
  const supabase = await createClient();
  if (canal) {
    // La misma regla que aplica la base en la política y el worker al publicar.
    const { data: libre, error } = await supabase.rpc("canal_destino_libre", { p_canal: canal });
    if (error) return { error: error.message };
    if (libre !== true) {
      return {
        error: "That is a Founders Club channel. The agent never posts there: "
          + "use a channel in the Handoff workspace.",
      };
    }
  }
  const { data, error } = await supabase.from("config")
    .update({ value: canal, updated_at: new Date().toISOString() })
    .eq("key", clave)
    .select("key");
  if (error) return { error: error.message };
  if (!data || data.length === 0) return { error: "Could not save that channel." };
  revalidatePath("/ajustes");
  return { ok: true };
}

// saludo_sugerido_activo también es un booleano: el interruptor del saludo que el
// agente sugiere cuando alguien se presenta. La política panel_ajusta_saludos (0037) es
// la que permite tocar esta clave, y solo con true o false. Apagado, el aviso de
// presentación sale igual, sin la sugerencia y sin llamar al modelo
// (delivery/saludo.py). miembros_nuevos_por_dia y miembro_nuevo_espera_min pasan por
// guardarUmbral.
export async function guardarSaludoSugeridoActivo(formData: FormData) {
  const activo = String(formData.get("value")) === "true";
  const supabase = await createClient();
  await supabase.from("config")
    .update({ value: activo, updated_at: new Date().toISOString() })
    .eq("key", "saludo_sugerido_activo");
  revalidatePath("/ajustes");
}

// --- Events (0042): la gente de un canal, para buscarla en persona ---

export type CrearListaState = { error?: string; canal?: string; nombre?: string };

// New list: panel_lista_crear valida el canal y el nombre; el worker lee el padrón en
// su siguiente pasada. Con el id que devuelve se abre la lista.
export async function crearLista(
  _previo: CrearListaState,
  formData: FormData,
): Promise<CrearListaState> {
  const canal = String(formData.get("canal") ?? "");
  const nombre = String(formData.get("nombre") ?? "");
  const supabase = await createClient();
  const { data, error } = await supabase.rpc("panel_lista_crear", {
    p_canal: canal,
    p_nombre: nombre,
  });
  if (error) return { error: error.message, canal, nombre };
  revalidatePath("/eventos");
  redirect(`/eventos/${data as string}`);
}

export type AccionListaState = { error?: string };

// Talked / Undo. Se llama desde un componente de cliente, que ya pintó el cambio.
export async function marcarHablado(
  lista: string, usuario: string, hablado: boolean,
): Promise<AccionListaState> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_lista_hablado", {
    p_lista: lista,
    p_usuario: usuario,
    p_hablado: hablado,
  });
  if (error) return { error: error.message };
  revalidatePath(`/eventos/${lista}`);
  return {};
}

// Mark as competitor / club staff / prospect. null vuelve a lo que deduce la vista.
export async function marcarTipo(
  lista: string, usuario: string, marca: string | null,
): Promise<AccionListaState> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_lista_marca", {
    p_lista: lista,
    p_usuario: usuario,
    p_marca: marca,
  });
  if (error) return { error: error.message };
  revalidatePath(`/eventos/${lista}`);
  return {};
}

// Save note. La nota marca además a la persona como "talked to" (lo hace la función).
export async function agregarNota(
  lista: string, usuario: string, texto: string,
): Promise<AccionListaState> {
  const supabase = await createClient();
  const { error } = await supabase.rpc("panel_lista_nota", {
    p_lista: lista,
    p_usuario: usuario,
    p_texto: texto,
  });
  if (error) return { error: error.message };
  revalidatePath(`/eventos/${lista}`);
  return {};
}
