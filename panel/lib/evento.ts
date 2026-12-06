import { fecha, fechaDesdeTs, hace } from "@/lib/format";

// Lo que la lista de un evento dice de cada persona. La puntuación la calcula la vista
// `lista_asistentes_vista` (migración 0042); aquí solo se explica con palabras.

export type Asistente = {
  lista_id: string;
  slack_user_id: string;
  nombre: string | null;
  cargo_slack: string | null;
  empresa: string | null;
  prospect_id: string | null;
  estado: string | null;
  enlaces_equipo: string[] | null;
  dossier_version: number | null;
  cargo: string | null;
  persona_fuente: string | null;
  sector: string | null;
  ubicacion: string | null;
  empleados_aprox: string | null;
  resumen: string | null;
  encaje: number | null;
  evidencia: string | null;
  razon: string | null;
  vacantes_abiertas: number | null;
  roles: unknown;
  roles_deslocalizables: unknown;
  senal_cita: string | null;
  senal_tipo: string | null;
  senal_at: string | null;
  research_estado: string | null;
  hablado_at: string | null;
  hablado_por: string | null;
  notas: number;
  // Quién es para Handoff. Lo deduce la vista del dossier; `marca` es lo que alguien
  // decidió a mano y manda.
  tipo: Tipo;
  marca: Tipo | null;
  puntos: number;
  // Lo que dice HubSpot de su empresa (0044): cliente, o "conocido" si ya hubo un deal
  // que no cerró. `crm_empresa` es el nombre de esa empresa en HubSpot.
  crm: "cliente" | "conocido" | null;
  crm_empresa: string | null;
  // El tamaño de la empresa, solo cuando hay un número con fuente (0045): el contador
  // de LinkedIn o el que el research leyó en una página citada. Sin eso, null.
  empleados: number | null;
  empleados_fuente: "linkedin" | "research" | null;
  empleados_fecha: string | null;
  // Las páginas donde el research vio las vacantes abiertas.
  vacantes_enlaces: unknown;
  // Lo que salió al comprobarlas hoy contra los boards (0046). null: aún no le tocó.
  vacantes_estado: "abiertas" | "cerradas" | "ninguna" | "sin_comprobar" | null;
  vacantes_ok: unknown;
  vacantes_at: string | null;
};

// Las vacantes confirmadas abiertas, listas para pintar. Vienen de los boards, así que
// se validan igual que cualquier texto ajeno.
export type VacanteAbierta = { titulo: string; url: string; sitio: string; latam: boolean };
export function vacantesAbiertas(a: Asistente, max = 4): VacanteAbierta[] {
  if (a.vacantes_estado !== "abiertas" || !Array.isArray(a.vacantes_ok)) return [];
  const salida: VacanteAbierta[] = [];
  for (const v of a.vacantes_ok as Record<string, unknown>[]) {
    if (!v || typeof v.url !== "string" || typeof v.titulo !== "string") continue;
    if (v.url.length > 600 || /[\s<>"']/.test(v.url) || !/^https?:\/\//.test(v.url)) continue;
    let sitio: string;
    try {
      sitio = new URL(v.url).hostname.toLowerCase().replace(/^www\./, "");
    } catch {
      continue;
    }
    salida.push({ titulo: v.titulo.trim().slice(0, 160) || "Open role", url: v.url, sitio,
      latam: v.latam === true });
    if (salida.length >= max) break;
  }
  return salida;
}

// Si lo de contratar viene solo del dossier, sin comprobar todavía contra los boards.
export const vacantesSinComprobar = (a: Asistente) =>
  (a.vacantes_estado == null || a.vacantes_estado === "sin_comprobar")
  && (a.vacantes_abiertas ?? 0) > 0;

const MESES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// "31 employees", para la línea de la tarjeta. null si no hay un número fiable.
export const tamanoCorto = (a: Asistente): string | null =>
  a.empleados == null || a.empleados < 1
    ? null
    : `${a.empleados.toLocaleString("en-US")} employee${a.empleados === 1 ? "" : "s"}`;

// De dónde sale el número y de cuándo es: "LinkedIn, Nov 2026".
export function tamanoFuente(a: Asistente): string | null {
  if (tamanoCorto(a) == null) return null;
  const fuente = a.empleados_fuente === "linkedin" ? "LinkedIn" : "their website or a cited page";
  const m = /^(\d{4})-(\d{2})/.exec(a.empleados_fecha ?? "");
  const mes = m ? MESES[Number(m[2]) - 1] : null;
  return mes && m ? `${fuente}, ${mes} ${m[1]}` : fuente;
}

// Las publicaciones de las vacantes, listas para un href. Las escribió un modelo
// leyendo páginas ajenas: solo http(s), sin espacios, y como mucho tres.
export type EnlaceVacante = { url: string; sitio: string };
export function enlacesVacantes(a: Asistente, max = 3): EnlaceVacante[] {
  const salida: EnlaceVacante[] = [];
  for (const valor of Array.isArray(a.vacantes_enlaces) ? a.vacantes_enlaces : []) {
    if (typeof valor !== "string" || valor.length > 600 || /[\s<>"']/.test(valor)) continue;
    let partes: URL;
    try {
      partes = new URL(valor);
    } catch {
      continue;
    }
    if (partes.protocol !== "https:" && partes.protocol !== "http:") continue;
    if (partes.username || partes.password) continue;
    const sitio = partes.hostname.toLowerCase().replace(/^www\./, "");
    if (salida.some((e) => e.url === valor)) continue;
    salida.push({ url: valor, sitio });
    if (salida.length >= max) break;
  }
  return salida;
}

export type Tipo = "prospecto" | "competidor" | "club" | "cliente";
export const TIPO_LABELS: Record<Tipo, string> = {
  prospecto: "Prospect", competidor: "Possible competitor", club: "Club staff", cliente: "Client",
};

// Ya hubo una conversación con su empresa (un deal en HubSpot) y no es cliente.
export const yaConocido = (a: Asistente) => a.tipo === "prospecto" && a.crm === "conocido";

// El color del puntaje: verde es bueno. Los cortes siguen cómo suma la vista: 60 es
// "encaje alto y contratando" o "pidió ayuda y algo más".
export const nivelPuntos = (puntos: number) =>
  puntos >= 60 ? "alto" : puntos >= 30 ? "medio" : "bajo";

// Quién cuenta para el ranking: ni competidores, ni gente del club, ni descartados.
export const enRanking = (a: Asistente) => a.tipo === "prospecto" && a.estado !== "descartado";

export type Nota = {
  id: string; slack_user_id: string; texto: string; autor: string | null; created_at: string;
};

// La foto de perfil de Slack. La dirección la guardó el worker tal como la da Slack;
// antes de ponerla en un `src` se comprueba que es una imagen https del servidor donde
// Slack guarda las fotos que sube la gente. El avatar de colores de quien no subió foto
// vive en otro servidor y no cuenta: no sirve para reconocer a nadie.
const HOSTS_FOTO = ["avatars.slack-edge.com"];
export function fotoSegura(url: unknown): string | null {
  if (typeof url !== "string" || !url || url.length > 500 || /[\s<>"']/.test(url)) return null;
  let partes: URL;
  try {
    partes = new URL(url);
  } catch {
    return null;
  }
  if (partes.protocol !== "https:" || partes.username || partes.password || partes.port) return null;
  const host = partes.hostname.toLowerCase();
  return HOSTS_FOTO.some((h) => host === h || host.endsWith(`.${h}`)) ? url : null;
}

// Lo que se enseña en el sitio de la foto cuando la persona no tiene.
export const SIN_FOTO = "NO PFP";

// Los primeros de la lista: a quién buscar en persona.
export const TOP = 20;

// El dossier lo escribió un modelo: una lista puede venir como cualquier cosa.
export const textos = (valor: unknown, max = 6): string[] =>
  (Array.isArray(valor) ? valor : [])
    .filter((v): v is string => typeof v === "string" && v.trim() !== "")
    .map((v) => v.trim().slice(0, 80))
    .slice(0, max);

// Por qué está arriba, en el mismo orden que suma la vista. Lo de contratar solo se
// afirma si la vacante se comprobó abierta; lo que aún no se pudo comprobar se dice así.
export function motivos(a: Asistente): string[] {
  const salida: string[] = [];
  if (a.senal_cita) salida.push("Asked for help in the club");
  const abiertas = vacantesAbiertas(a, 8);
  if (abiertas.length) {
    salida.push(`Hiring now: ${abiertas.length} open role${abiertas.length === 1 ? "" : "s"} confirmed`);
    const latam = abiertas.filter((v) => v.latam).map((v) => v.titulo);
    if (latam.length) salida.push(`Coverable from LATAM: ${latam.slice(0, 3).join(", ")}`);
  } else if (vacantesSinComprobar(a)) {
    const roles = textos(a.roles);
    salida.push(
      `Hiring (not verified yet): ${a.vacantes_abiertas} role${a.vacantes_abiertas === 1 ? "" : "s"}`
      + (roles.length ? ` (${roles.slice(0, 3).join(", ")})` : ""),
    );
    const latam = textos(a.roles_deslocalizables);
    if (latam.length) salida.push(`Coverable from LATAM: ${latam.slice(0, 3).join(", ")}`);
  }
  return salida;
}

// Lo mismo, en chapas cortas para la tarjeta cerrada. El color dice cuánto fiarse:
// verde es bueno y comprobado, naranja es "sin comprobar", rojo es algo que se le debe.
export type Insignia = { texto: string; clase: "bien" | "duda" | "ayuda" | "crm" | "mal" | "gris" };
export function insignias(
  a: Asistente, dm: { ultimo_de: string; respondido: boolean } | null,
): Insignia[] {
  const salida: Insignia[] = [];
  if (a.senal_cita) salida.push({ texto: "Asked for help in the club", clase: "ayuda" });
  const abiertas = vacantesAbiertas(a, 8);
  if (abiertas.length) {
    salida.push({
      texto: `Hiring now · ${abiertas.length} open role${abiertas.length === 1 ? "" : "s"}`,
      clase: "bien",
    });
    if (abiertas.some((v) => v.latam)) salida.push({ texto: "We can staff it from LATAM", clase: "bien" });
  } else if (vacantesSinComprobar(a)) {
    salida.push({ texto: "May be hiring · not verified", clase: "duda" });
  } else if (a.vacantes_estado === "cerradas") {
    salida.push({ texto: "Roles closed", clase: "gris" });
  }
  if (a.tipo === "prospecto" && a.crm === "conocido") salida.push({ texto: "Met before", clase: "crm" });
  if (dm) {
    salida.push(dm.ultimo_de === "otro" && !dm.respondido
      ? { texto: "You owe them a reply", clase: "mal" }
      : { texto: "DMed before", clase: "gris" });
  }
  return salida;
}

// La vacante que tenía y ya no está, para decirlo en vez de callarlo.
export function vacanteCerrada(a: Asistente): string | null {
  if (a.vacantes_estado !== "cerradas") return null;
  const roles = textos(a.roles, 3);
  return roles.length ? `Role closed: ${roles.join(", ")}` : "Their open roles are closed";
}

// En qué va su research, para quien aún no tiene dossier.
export function estadoResearch(a: Asistente): string | null {
  if (a.dossier_version != null) return null;
  if (a.research_estado === "pendiente" || a.research_estado === "en_curso") return "Research in progress";
  if (a.research_estado === "fallido") return "Research found nothing";
  return "Not researched yet";
}

// Buscar por cualquier palabra: "med spa", "agency", un nombre, una ciudad. Se mira todo
// lo que se sabe de la persona —lo que se ve en la tarjeta y lo que no—, sin acentos ni
// mayúsculas.
export const plano = (texto: string) =>
  texto.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

const palabrasDe = (texto: string) => plano(texto).split(/[^a-z0-9]+/).filter(Boolean);

// Los campos que no están a la vista en la tarjeta cerrada, con su nombre: cuando la
// búsqueda acierta en uno de ellos, la tarjeta enseña el trozo para que se entienda por qué.
export type Campo = { etiqueta: string; texto: string };
export function camposOcultos(a: Asistente, extra: Campo[] = []): Campo[] {
  const lista = (etiqueta: string, valor: unknown): Campo[] =>
    textos(valor, 12).map((texto) => ({ etiqueta, texto }));
  const abiertas = Array.isArray(a.vacantes_ok)
    ? a.vacantes_ok.map((v) => (v as { titulo?: unknown } | null)?.titulo) : [];
  const campos: Campo[] = [
    { etiqueta: "Industry", texto: a.sector ?? "" },
    { etiqueta: "Location", texto: a.ubicacion ?? "" },
    { etiqueta: "About", texto: a.resumen ?? "" },
    { etiqueta: "Fit", texto: a.razon ?? "" },
    { etiqueta: "Fit", texto: a.evidencia ?? "" },
    { etiqueta: "Asked in the club", texto: a.senal_cita ?? "" },
    ...lista("Open role", abiertas),
    ...lista("Role", a.roles),
    ...lista("Role", a.roles_deslocalizables),
    { etiqueta: "HubSpot", texto: a.crm_empresa ?? "" },
    ...extra,
  ];
  return campos.filter((c) => c.texto.trim() !== "");
}

export type Buscable = { palabras: string[]; exactas: Set<string>; visibles: Set<string>; campos: Campo[] };
export function buscable(a: Asistente, extra: Campo[] = []): Buscable {
  const visibles = palabrasDe([a.nombre, a.empresa, a.cargo, a.cargo_slack].filter(Boolean).join(" "));
  const campos = camposOcultos(a, extra);
  const palabras = [...new Set([...visibles, ...campos.flatMap((c) => palabrasDe(c.texto))])];
  return { palabras, exactas: new Set(palabras), visibles: new Set(visibles), campos };
}

// Todas las palabras tecleadas tienen que estar. Las ya terminadas, enteras ("med" no es
// "media"); la última puede ir a medias, porque aún se está escribiendo.
export const terminosDe = (busqueda: string) => palabrasDe(busqueda);
const tiene = (palabras: Iterable<string>, exactas: Set<string>, termino: string, ultimo: boolean) => {
  if (exactas.has(termino)) return true;
  if (!ultimo) return false;
  for (const p of palabras) if (p.startsWith(termino)) return true;
  return false;
};
export const coincide = (b: Buscable, terminos: string[]) =>
  terminos.every((t, i) => tiene(b.palabras, b.exactas, t, i === terminos.length - 1));

// El trozo que explica el acierto, cuando alguna palabra no está en lo que la tarjeta ya
// enseña (nombre, empresa, cargo). Devuelve el campo y unas palabras alrededor.
export function fragmento(b: Buscable, terminos: string[]): Campo | null {
  const fuera = terminos.filter(
    (t, i) => !tiene(b.visibles, b.visibles, t, i === terminos.length - 1));
  if (!fuera.length) return null;
  for (const campo of b.campos) {
    const palabras = campo.texto.split(/\s+/);
    const donde = palabras.findIndex((p) => palabrasDe(p).some((w) => w.startsWith(fuera[0])));
    if (donde < 0) continue;
    const desde = Math.max(0, donde - 6);
    const hasta = Math.min(palabras.length, donde + 9);
    const trozo = palabras.slice(desde, hasta).join(" ");
    return {
      etiqueta: campo.etiqueta,
      texto: `${desde > 0 ? "…" : ""}${trozo}${hasta < palabras.length ? "…" : ""}`.slice(0, 220),
    };
  }
  return null;
}

// La historia de mensajes directos con cada persona (0048). Solo el rastro: cuándo fue
// el último mensaje y quién lo escribió, nunca el texto. La base solo la entrega a los
// correos de `dm_historial_emails`; para el resto llega `null` y no se pinta nada.
export type Dm = { ultimo_ts: string; ultimo_de: "dueno" | "otro"; respondido: boolean };
export type Dms = Record<string, Dm>;

export function dmsPorPersona(filas: unknown): Dms {
  const salida: Dms = {};
  for (const f of (Array.isArray(filas) ? filas : []) as Record<string, unknown>[]) {
    if (!f || typeof f.slack_user_id !== "string" || typeof f.ultimo_ts !== "string") continue;
    if (f.ultimo_de !== "dueno" && f.ultimo_de !== "otro") continue;
    salida[f.slack_user_id] = {
      ultimo_ts: f.ultimo_ts, ultimo_de: f.ultimo_de, respondido: f.respondido === true,
    };
  }
  return salida;
}

// 'otro' escribió último: la respuesta la debe quien mira, salvo que ya reaccionara con
// un emoji, que cuenta como contestado igual que en el resumen de seguimiento.
export const deboRespuesta = (dm: Dm | null | undefined) =>
  dm?.ultimo_de === "otro" && !dm.respondido;

// La línea de la tarjeta: "DM: you wrote 3 days ago · they owe you a reply".
export function dmLinea(dm: Dm): string {
  const iso = fechaDesdeTs(dm.ultimo_ts);
  const cuando = iso ? hace(iso) : "last";
  if (dm.ultimo_de === "otro") {
    return `DM: they wrote ${cuando} · ${dm.respondido ? "you reacted" : "you owe a reply"}`;
  }
  return `DM: you wrote ${cuando} · ${dm.respondido ? "they reacted" : "they owe you a reply"}`;
}

// Lo mismo, entero, para el detalle.
export function dmDetalle(dm: Dm): string {
  const iso = fechaDesdeTs(dm.ultimo_ts);
  const cuando = iso ? `${hace(iso)} (${fecha(iso)})` : "at an unknown time";
  if (dm.ultimo_de === "otro") {
    return `You've DMed. They wrote last, ${cuando}: ${
      dm.respondido ? "you reacted with an emoji." : "you owe them a reply."}`;
  }
  return `You've DMed. You wrote last, ${cuando}: ${
    dm.respondido ? "they reacted with an emoji." : "they owe you a reply."}`;
}

// Lo que la persona escribió en el club (0047, `panel_lista_publicaciones`): su
// presentación y sus últimos mensajes. Es texto de un tercero: se pinta como texto y
// nada más, nunca como HTML ni como enlace.
export type Publicacion = {
  channel_id: string; canal: string | null; ts: string; thread_ts: string | null;
  texto: string; es_intro: boolean;
};

// Slack guarda `&`, `<` y `>` escapados. Se deshace solo eso, para leerlo y buscarlo
// como se escribió; `&amp;` va el último para que `&amp;lt;` no acabe siendo `<`.
// Antes se quita el marcado propio de Slack, que en el teléfono solo estorba y ensucia la
// búsqueda: `<https://x.com|x.com>` queda en su etiqueta, una mención en "@someone".
// Sigue siendo texto plano: nada se convierte en enlace.
const sinEscapes = (texto: string) =>
  texto
    .replace(/<@[A-Z0-9]+(?:\|([^>]*))?>/g, (_, n) => (n ? `@${n}` : "@someone"))
    .replace(/<#[A-Z0-9]+(?:\|([^>]*))?>/g, (_, n) => (n ? `#${n}` : "#channel"))
    .replace(/<!(?:subteam\^[A-Z0-9]+\|)?@?([a-z]+)[^>]*>/g, "@$1")
    .replace(/<((?:https?|mailto):[^|>]+)\|([^>]+)>/g, "$2")
    .replace(/<((?:https?|mailto):[^>]+)>/g, "$1")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");

// Las filas de la función, por persona y en el orden en que llegan (la presentación
// primero). Lo que no tenga la forma esperada se salta: mejor nada que algo roto.
export function publicacionesPorPersona(filas: unknown): Record<string, Publicacion[]> {
  const salida: Record<string, Publicacion[]> = {};
  for (const f of (Array.isArray(filas) ? filas : []) as Record<string, unknown>[]) {
    if (!f || typeof f.slack_user_id !== "string" || typeof f.channel_id !== "string"
      || typeof f.ts !== "string" || typeof f.texto !== "string") continue;
    const texto = sinEscapes(f.texto).trim();
    if (!texto) continue;
    (salida[f.slack_user_id] ??= []).push({
      channel_id: f.channel_id, canal: typeof f.canal === "string" ? f.canal : null,
      ts: f.ts, thread_ts: typeof f.thread_ts === "string" ? f.thread_ts : null,
      texto, es_intro: f.es_intro === true,
    });
  }
  return salida;
}

// El enlace que abre el mensaje dentro de la app de Slack: el mismo formato que llevan
// los avisos (`delivery/enlace_app.py`, 0041), con las mismas comprobaciones. Sin el
// código del workspace no hay enlace. Si la app ignora `message`, abre igual el canal.
export function enlaceMensaje(teamId: string | null | undefined, p: Publicacion): string | null {
  const ts = /^\d{1,12}\.\d{6}$/;
  if (!teamId || !/^[TE][A-Z0-9]{2,20}$/.test(teamId)) return null;
  if (!/^[CDG][A-Z0-9]{2,20}$/.test(p.channel_id) || !ts.test(p.ts)) return null;
  const hilo = p.thread_ts && p.thread_ts !== p.ts && ts.test(p.thread_ts)
    ? `&thread_ts=${p.thread_ts}` : "";
  return `slack://channel?team=${teamId}&id=${p.channel_id}&message=${p.ts}${hilo}`;
}
