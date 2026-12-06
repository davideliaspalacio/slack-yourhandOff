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
--                      'sin_confirmar'   se mandó una nota y no se sabe si HubSpot la
--                                        creó (timeout, 5xx): no se reintenta, se enseña
--                      'error'           HubSpot falló; se reintenta solo
--   Un correo personal (Gmail…) del perfil sí vale aquí, a diferencia de 0035: es el que
--   puso la persona, y a quien se conoció en persona hay que poder escribirle. Lo que no
--   se hace nunca es sacar una empresa de un dominio de correo gratuito.
-- - Por nota: el id de la nota en HubSpot. `hubspot_at` se pone ANTES de llamar (es la
--   reserva): una nota con `hubspot_at` nunca se vuelve a mandar, así que cada nota se
--   escribe una sola vez aunque haya dos workers o un reintento. Una nota con
--   `hubspot_at` y sin `hubspot_note_id` pasado un rato es una que no se pudo confirmar.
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
        check (hubspot_estado in ('sincronizada', 'sin_email', 'sin_confirmar', 'error')),
    add column hubspot_contact_id        text,
    add column hubspot_company_id        text,
    -- El dominio con el que se encontró o se creó esa empresa: la siguiente persona de
    -- la misma empresa reutiliza el id de aquí en vez de buscarla (y duplicarla).
    add column hubspot_company_dominio   text,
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
create index lista_asistentes_hubspot_empresa_idx
    on public.lista_asistentes (hubspot_company_dominio)
    where hubspot_company_id is not null;
create index lista_notas_hubspot_idx on public.lista_notas (lista_id, slack_user_id)
    where hubspot_at is null;

-- Su propio interruptor, por debajo de `hubspot_activo` (que sigue mandando: apagado,
-- nada escribe en el CRM). Nace encendido porque esto ya está aprobado; sirve para
-- parar solo las notas de evento sin apagar el resto de HubSpot.
--
-- Y su propio cupo diario de LLAMADAS a HubSpot (una persona nueva son entre 3 y 6),
-- contado aparte del de `hubspot_por_dia`: en un evento son muchas, y con el cupo
-- general dejarían sin sitio a la sincronización de siempre y al cruce de clientes.
-- Ninguno de los dos gasta del otro (tools/hubspot.py, ámbito `evento`).
insert into public.config (key, value) values
    ('hubspot_evento_activo', 'true'::jsonb),
    ('hubspot_evento_por_dia', '400'::jsonb)
on conflict (key) do nothing;
