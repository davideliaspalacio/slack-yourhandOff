-- Las notas de un evento van directas a HubSpot (0042, 0035).
--
-- Lo que aprobó Anthony: cada persona que marca como "talked" en la lista de un evento,
-- con su nota, queda como contacto en el HubSpot de Handoff sin que nadie la pase a
-- mano, para que el equipo comercial pueda hacer el seguimiento sin esperarle.
--
-- Quién lo escribe: el worker (crm/hubspot_evento.py), nunca el panel. Solo escribe en
-- el HubSpot propio de Handoff; al Founders Club no va nada.
--
-- Qué se apunta aquí, y para qué:
--
-- - Por asistente: el contacto y la empresa de HubSpot, cuándo quedó al día, el estado
--   de la última pasada y el último error. Es lo que lee el panel para decir "In HubSpot",
--   "Going to HubSpot…" o por qué no.
--     hubspot_estado = null              aún no se intentó
--                      'sincronizada'    contacto hecho y todas sus notas escritas
--                      'sin_email'       no hay correo: no se inventa un contacto
--                      'correo_personal' solo hay un correo gratuito (Gmail…): tampoco,
--                                        por la misma razón que en 0035 (duplicaría a
--                                        alguien que el equipo ya tiene con el de trabajo)
--                      'error'           HubSpot falló; se reintenta solo
-- - Por nota: el id de la nota en HubSpot. `hubspot_at` se pone ANTES de llamar (es la
--   reserva): una nota con `hubspot_at` nunca se vuelve a mandar, así que cada nota se
--   escribe una sola vez aunque haya dos workers o un reintento.
-- - La nota de "se habló con esta persona" de quien no tiene ninguna nota apuntada lleva
--   la misma pareja de columnas, en el asistente (`hubspot_encuentro_*`).
--
-- Desmarcar "talked" no borra nada de HubSpot: estas columnas se quedan como están.
--
-- Permisos: no cambian. 0042 dio al panel SELECT sobre las dos tablas (las columnas
-- nuevas entran en ese permiso) y ninguna escritura directa; las funciones del panel no
-- tocan estas columnas. La vista `lista_asistentes_vista` no se toca.
--
-- Las migraciones anteriores ya están aplicadas: esto solo añade.

alter table public.lista_asistentes
    add column hubspot_estado            text
        check (hubspot_estado in ('sincronizada', 'sin_email', 'correo_personal', 'error')),
    add column hubspot_contact_id        text,
    add column hubspot_company_id        text,
    -- Cuándo quedó al día por última vez (contacto y todas las notas).
    add column hubspot_at                timestamptz,
    -- El último error, en inglés porque se lee en el panel. null cuando todo va bien.
    add column hubspot_error             text
        check (hubspot_error is null or char_length(hubspot_error) <= 300),
    -- El último intento y cuántos fallos seguidos lleva: de ahí sale la espera entre
    -- reintentos, para que una persona que falla no gaste el tope diario de llamadas.
    add column hubspot_intento_at        timestamptz,
    add column hubspot_intentos          integer not null default 0,
    add column hubspot_encuentro_at      timestamptz,
    add column hubspot_encuentro_note_id text;

alter table public.lista_notas
    add column hubspot_at      timestamptz,
    add column hubspot_note_id text;

create index lista_asistentes_hubspot_idx on public.lista_asistentes (hubspot_intento_at)
    where hablado_at is not null;
create index lista_notas_hubspot_idx on public.lista_notas (lista_id, slack_user_id)
    where hubspot_at is null;

-- Su propio interruptor, por debajo de `hubspot_activo` (que sigue mandando: apagado,
-- nada escribe en el CRM). Nace encendido porque esto ya está aprobado; sirve para
-- parar solo las notas de evento sin apagar el resto de HubSpot.
insert into public.config (key, value) values ('hubspot_evento_activo', 'true'::jsonb)
on conflict (key) do nothing;
