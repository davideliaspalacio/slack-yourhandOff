import type { Nota } from "@/lib/evento";
import { hace } from "@/lib/format";

// Lo que el worker apuntó de cada persona al llevarla al HubSpot de Handoff
// (crm/hubspot_evento.py, migración 0050). El panel solo lo lee.
export type EstadoHubspot = {
  estado: "sincronizada" | "sin_email" | "correo_personal" | "error" | null;
  at: string | null;
  error: string | null;
  contacto: boolean;
};
export type Hubspot = {
  // Los dos interruptores: el de HubSpot entero y el de las notas de evento.
  activo: boolean;
  personas: Record<string, EstadoHubspot>;
  // Los ids de las notas que ya están escritas en HubSpot.
  notas: string[];
};

// Una línea que dice dónde está esta persona respecto a HubSpot. Una nota recién
// apuntada (o una que el worker aún no ha escrito) la devuelve a "Going to HubSpot…"
// aunque el contacto ya exista: lo que importa es si quien hace el seguimiento ya
// puede leerla.
export function EnHubspot(
  { hubspot, usuario, hablado, notas }: {
    hubspot: Hubspot; usuario: string; hablado: boolean; notas: Nota[];
  },
) {
  const texto = linea(hubspot, hubspot.personas[usuario], hablado, notas);
  return texto ? <p className="muted">{texto}</p> : null;
}

function linea(hubspot: Hubspot, e: EstadoHubspot | undefined, hablado: boolean, notas: Nota[]) {
  const sincronizado = `In HubSpot ✓${e?.at ? ` (synced ${hace(e.at)})` : ""}`;
  // Desmarcar "talked" no borra nada de HubSpot: si ya está allí, se sigue diciendo.
  if (!hablado) return e?.contacto ? sincronizado : null;
  const escritas = new Set(hubspot.notas);
  if (e?.estado === "sincronizada" && notas.every((n) => escritas.has(n.id))) return sincronizado;
  if (!hubspot.activo) return "Not going to HubSpot: the HubSpot sync is turned off in Settings";
  if (e?.estado === "sin_email") return "Not in HubSpot: no email on file";
  if (e?.estado === "correo_personal") return "Not in HubSpot: only a personal email on file";
  if (e?.error) return `HubSpot is behind: ${e.error}`;
  return "Going to HubSpot…";
}
