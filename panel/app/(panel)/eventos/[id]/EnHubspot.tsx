import type { Nota } from "@/lib/evento";
import { hace } from "@/lib/format";

// Lo que el worker apuntó de cada persona al llevarla al HubSpot de Handoff
// (crm/hubspot_evento.py, migración 0050). El panel solo lo lee.
export type EstadoHubspot = {
  estado: "sincronizada" | "sin_email" | "sin_confirmar" | "error" | null;
  at: string | null;
  error: string | null;
  contacto: boolean;
  // Si su nota de "se habló con esta persona" está escrita en HubSpot (tiene id).
  encuentro: boolean;
  // Se mandó una nota suya y no se sabe si llegó: no se reintenta, hay que mirarlo.
  sinConfirmar: boolean;
};
export type Hubspot = {
  // Qué lo tiene parado, si algo: el interruptor de HubSpot entero, el de las notas
  // de evento, o el kill switch del agente.
  apagado: "hubspot" | "evento" | "pausa" | null;
  personas: Record<string, EstadoHubspot>;
  // Los ids de las notas que todavía no están escritas en HubSpot.
  pendientes: string[];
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
  if (e?.sinConfirmar) {
    return "Couldn't confirm this note reached HubSpot. Check the contact in HubSpot";
  }
  const pendientes = new Set(hubspot.pendientes);
  // Una nota recién apuntada aquí aún lleva un id provisional: tampoco está allí.
  const notasEscritas = notas.every((n) => !n.id.startsWith("local-") && !pendientes.has(n.id));
  // Sin ninguna nota, "al día" exige que la nota de encuentro exista de verdad.
  if (e?.estado === "sincronizada" && notasEscritas && (notas.length > 0 || e.encuentro)) {
    return sincronizado;
  }
  if (hubspot.apagado === "hubspot") {
    return "Not going to HubSpot: the HubSpot sync is turned off in Settings";
  }
  if (hubspot.apagado === "evento") {
    return "Not going to HubSpot: the event notes sync is turned off";
  }
  if (hubspot.apagado === "pausa") return "HubSpot sync is paused";
  if (e?.estado === "sin_email") return "Not in HubSpot: no email on file";
  if (e?.error) return `HubSpot is behind: ${e.error}`;
  return "Going to HubSpot…";
}
