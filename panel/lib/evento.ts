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
};

export type Tipo = "prospecto" | "competidor" | "club";
export const TIPO_LABELS: Record<Tipo, string> = {
  prospecto: "Prospect", competidor: "Possible competitor", club: "Club staff",
};

// Quién cuenta para el ranking: ni competidores, ni gente del club, ni descartados.
export const enRanking = (a: Asistente) => a.tipo === "prospecto" && a.estado !== "descartado";

export type Nota = {
  id: string; slack_user_id: string; texto: string; autor: string | null; created_at: string;
};

// La foto de perfil de Slack. La dirección la guardó el worker tal como la da Slack;
// antes de ponerla en un `src` se comprueba que es una imagen https de Slack (o de
// Gravatar, que es lo que Slack usa para quien no subió foto).
const HOSTS_FOTO = ["slack-edge.com", "slack.com", "gravatar.com"];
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

// Las iniciales, para quien no tiene foto.
export const iniciales = (nombre: string | null | undefined) =>
  (nombre ?? "").trim().split(/\s+/).filter(Boolean).slice(0, 2)
    .map((p) => p[0]?.toUpperCase() ?? "").join("") || "?";

// Los primeros de la lista: a quién buscar en persona.
export const TOP = 20;

// El dossier lo escribió un modelo: una lista puede venir como cualquier cosa.
export const textos = (valor: unknown, max = 6): string[] =>
  (Array.isArray(valor) ? valor : [])
    .filter((v): v is string => typeof v === "string" && v.trim() !== "")
    .map((v) => v.trim().slice(0, 80))
    .slice(0, max);

// Por qué está arriba, en el mismo orden que suma la vista.
export function motivos(a: Asistente): string[] {
  const salida: string[] = [];
  if (a.senal_cita) salida.push("Asked for help in the club");
  const roles = textos(a.roles);
  if ((a.vacantes_abiertas ?? 0) > 0) {
    salida.push(
      `Hiring: ${a.vacantes_abiertas} open role${a.vacantes_abiertas === 1 ? "" : "s"}`
      + (roles.length ? ` (${roles.slice(0, 3).join(", ")})` : ""),
    );
  }
  const latam = textos(a.roles_deslocalizables);
  if (latam.length) salida.push(`Coverable from LATAM: ${latam.slice(0, 3).join(", ")}`);
  return salida;
}

// En qué va su research, para quien aún no tiene dossier.
export function estadoResearch(a: Asistente): string | null {
  if (a.dossier_version != null) return null;
  if (a.research_estado === "pendiente" || a.research_estado === "en_curso") return "Research in progress";
  if (a.research_estado === "fallido") return "Research found nothing";
  return "Not researched yet";
}

// Lo que se busca al teclear: nombre, empresa, cargo y sector, sin acentos ni mayúsculas.
export const plano = (texto: string) =>
  texto.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();

export const buscable = (a: Asistente) =>
  plano([a.nombre, a.empresa, a.cargo, a.cargo_slack, a.sector].filter(Boolean).join(" "));
