"use client";

import { useActionState } from "react";
import { crearLista } from "../acciones";

// Mismo patrón que AgregarCuentaForm: el error de panel_lista_crear se enseña sin
// recargar y, si va bien, la acción abre la lista.
export function CrearListaForm(
  { canales }: { canales: { channel_id: string; nombre: string | null }[] },
) {
  const [state, formAction, pending] = useActionState(crearLista, {});

  return (
    <form action={formAction} style={{ display: "grid", gap: 10 }} key={JSON.stringify(state)}>
      <label style={{ display: "grid", gap: 4 }}>
        Slack channel
        <select name="canal" required defaultValue={state.canal ?? ""} disabled={pending}
                style={{ width: "100%" }}>
          <option value="" disabled>Choose a channel…</option>
          {canales.map((c) => (
            <option key={c.channel_id} value={c.channel_id}>
              {c.nombre ? `#${c.nombre}` : c.channel_id}
            </option>
          ))}
        </select>
      </label>
      <label style={{ display: "grid", gap: 4 }}>
        List name
        <input name="nombre" required maxLength={80} defaultValue={state.nombre}
               placeholder="Cap Cana Retreat" disabled={pending} style={{ width: "100%" }} />
      </label>
      <div>
        <button className="primary" type="submit" disabled={pending}>
          {pending ? "Creating…" : "Create list"}
        </button>
      </div>
      {state.error && <p className="notice error">{state.error}</p>}
    </form>
  );
}
