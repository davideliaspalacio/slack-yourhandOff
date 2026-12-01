-- Listas de evento: la gente de un canal de Slack, investigada y ordenada para saber a
-- quién buscar en persona (el retiro de Cap Cana: ~200 founders en un canal).
--
-- Qué añade:
--
-- 1. `listas_evento`: una lista por canal. La crea el panel eligiendo el canal; el
--    worker lee el padrón de ese canal (conversations.members, SOLO LECTURA) y lo
--    mantiene al día.
-- 2. `lista_asistentes`: quién está en el canal, con el nombre y el cargo de su perfil
--    de Slack (para que la lista se pueda leer antes de que termine el research) y la
--    marca "hablé con esta persona".
-- 3. `lista_notas`: lo que se apunta de cada persona durante el evento. Una fila por
--    nota, nunca se pisa la anterior.
-- 4. El motivo `evento` en la cola de research. Estas tareas no publican tarjeta ni
--    SMS (lo corta delivery/deliver.py): investigar a 200 personas de golpe no puede
--    llenar el canal de avisos. Y van detrás de las demás en la cola
--    (ingest/queue.py), para no retrasar a quien escribe hoy.
-- 5. `lista_asistentes_vista`: cada asistente con lo que ya sabe el agente (encaje,
--    vacantes, señales) y una puntuación para ordenar. La cuenta se hace aquí y no en
--    el panel para que haya una sola.
--
-- El panel lee las tres tablas y escribe solo por las cuatro funciones de abajo.
-- 0001 a 0041 ya están en producción: esto solo añade.

alter table public.research_jobs drop constraint research_jobs_reason_check;
alter table public.research_jobs add constraint research_jobs_reason_check
    check (reason in ('mensaje', 'miembro_nuevo', 'manual', 'radar', 'evento'));

create table public.listas_evento (
    id               uuid primary key default gen_random_uuid(),
    nombre           text not null check (char_length(btrim(nombre)) between 1 and 80),
    slack_channel_id text not null unique check (slack_channel_id ~ '^[CG][A-Z0-9]{5,}$'),
    activa           boolean not null default true,
    creada_por       text,
    sincronizada_at  timestamptz,
    error            text,
    created_at       timestamptz not null default now()
);

create table public.lista_asistentes (
    lista_id      uuid not null references public.listas_evento (id) on delete cascade,
    slack_user_id text not null,
    nombre        text,
    cargo         text,
    -- null: aún no se leyó su perfil. true: bot, cuenta borrada o la propia cuenta
    -- lectora; se guarda para no volver a preguntar, pero no sale en la lista.
    excluido      boolean,
    en_canal      boolean not null default true,
    -- Lo que una persona decidió a mano sobre quién es (ver la vista): manda sobre lo
    -- que la vista deduce del dossier. null: sin decidir.
    marca         text check (marca in ('prospecto', 'competidor', 'club')),
    hablado_at    timestamptz,
    hablado_por   text,
    added_at      timestamptz not null default now(),
    primary key (lista_id, slack_user_id)
);

create table public.lista_notas (
    id            uuid primary key default gen_random_uuid(),
    lista_id      uuid not null,
    slack_user_id text not null,
    texto         text not null check (char_length(btrim(texto)) between 1 and 4000),
    autor         text,
    created_at    timestamptz not null default now(),
    foreign key (lista_id, slack_user_id)
        references public.lista_asistentes (lista_id, slack_user_id) on delete cascade
);
create index lista_notas_persona_idx on public.lista_notas (lista_id, slack_user_id, created_at);

alter table public.listas_evento    enable row level security;
alter table public.lista_asistentes enable row level security;
alter table public.lista_notas      enable row level security;

revoke all on public.listas_evento, public.lista_asistentes, public.lista_notas
    from anon, authenticated;
grant select on public.listas_evento, public.lista_asistentes, public.lista_notas
    to authenticated;
create policy panel_lee_listas on public.listas_evento for select to authenticated
    using (public.is_panel_user());
create policy panel_lee_asistentes on public.lista_asistentes for select to authenticated
    using (public.is_panel_user());
create policy panel_lee_notas_lista on public.lista_notas for select to authenticated
    using (public.is_panel_user());

-- Cuántas tareas `evento` puede terminar el research por hora dejando sitio a las
-- demás: del tope `research_por_hora` se reservan estas para quien escribe hoy.
insert into public.config (key, value) values ('research_reserva_evento', '5'::jsonb)
on conflict (key) do nothing;

-- ---------------------------------------------------------------------------------
-- La vista. security_invoker: se lee con los permisos de quien pregunta, así que las
-- políticas de arriba (y las de prospects, dossiers y message_signals) siguen mandando.
--
-- Puntuación (0 a 100), pensada para "a quién busco primero":
--   · 40  dijo en el club, con sus palabras, que necesita o contrata a alguien
--         (una señal de los últimos 90 días)
--   · 10 por punto de encaje del dossier (0 a 3 → 0 a 30)
--   · 20  el research encontró vacantes abiertas
--   · 10  alguna de esas vacantes se puede cubrir desde LATAM
--
-- `tipo` separa a quien no es un cliente posible, para que no ocupe un sitio arriba:
--   · club        trabaja en el propio Founders Club (su empresa es el club)
--   · competidor  su empresa hace lo mismo que Handoff: staffing, reclutamiento,
--                 outsourcing, asistentes virtuales, talento remoto
--   · prospecto   todos los demás
-- Se deduce por palabras del nombre, el sector y la descripción de la empresa, así que
-- puede fallar: por eso `lista_asistentes.marca` (lo que alguien decidió a mano) manda.
-- Club y competidor se quedan en 0 puntos, igual que un descartado.
--
-- Quien está descartado en el panel se queda en 0: alguien ya decidió que no, y no
-- puede ocupar un sitio entre los primeros. Sigue en la lista y se le puede buscar.
-- Quien ya es cliente conserva su nota: el panel lo marca aparte.
-- ---------------------------------------------------------------------------------
create view public.lista_asistentes_vista
    with (security_invoker = true)
as
select a.lista_id,
       a.slack_user_id,
       coalesce(nullif(p.full_name, ''), nullif(a.nombre, ''))            as nombre,
       a.cargo                                                            as cargo_slack,
       coalesce(nullif(p.company_name_override, ''), nullif(p.company_name, '')) as empresa,
       p.id                                                               as prospect_id,
       p.state::text                                                      as estado,
       p.research_links                                                   as enlaces_equipo,
       d.version                                                          as dossier_version,
       d.content -> 'persona' ->> 'cargo'                                 as cargo,
       d.content -> 'persona' ->> 'fuente'                                as persona_fuente,
       d.content -> 'empresa' ->> 'sector'                                as sector,
       d.content -> 'empresa' ->> 'ubicacion'                             as ubicacion,
       d.content -> 'empresa' ->> 'empleados_aprox'                       as empleados_aprox,
       d.content ->> 'resumen'                                            as resumen,
       f.puntuacion                                                       as encaje,
       d.content -> 'encaje_handoff' ->> 'evidencia'                      as evidencia,
       d.content -> 'encaje_handoff' ->> 'razon'                          as razon,
       f.vacantes                                                         as vacantes_abiertas,
       coalesce(d.content -> 'contratacion' -> 'roles', '[]'::jsonb)      as roles,
       coalesce(d.content -> 'contratacion' -> 'roles_deslocalizables', '[]'::jsonb)
                                                                          as roles_deslocalizables,
       s.cita                                                             as senal_cita,
       s.tipo                                                             as senal_tipo,
       s.created_at                                                       as senal_at,
       j.status                                                           as research_estado,
       a.hablado_at,
       a.hablado_por,
       (select count(*) from public.lista_notas n
         where n.lista_id = a.lista_id and n.slack_user_id = a.slack_user_id) as notas,
       t.tipo,
       a.marca,
       case when p.state = 'descartado' or t.tipo <> 'prospecto' then 0 else
        (case when s.cita is not null then 40 else 0 end
         + 10 * coalesce(f.puntuacion, 0)
         + case when coalesce(f.vacantes, 0) > 0 then 20 else 0 end
         + case when jsonb_array_length(f.deslocalizables) > 0 then 10 else 0 end) end as puntos
  from public.lista_asistentes a
  left join public.prospects p on p.slack_user_id = a.slack_user_id
  left join lateral (
        select dd.version, dd.content from public.dossiers dd
         where dd.prospect_id = p.id order by dd.version desc limit 1) d on true
  left join lateral (
        select case when d.content -> 'encaje_handoff' ->> 'puntuacion' ~ '^[0-3]$'
                    then (d.content -> 'encaje_handoff' ->> 'puntuacion')::int end as puntuacion,
               case when d.content -> 'contratacion' ->> 'vacantes_abiertas' ~ '^[0-9]{1,6}$'
                    then (d.content -> 'contratacion' ->> 'vacantes_abiertas')::int end as vacantes,
               case when jsonb_typeof(d.content -> 'contratacion' -> 'roles_deslocalizables') = 'array'
                    then d.content -> 'contratacion' -> 'roles_deslocalizables'
                    else '[]'::jsonb end as deslocalizables) f on true
  left join lateral (
        select ms.cita, ms.tipo, ms.created_at from public.message_signals ms
         where ms.prospect_id = p.id and ms.detectada
           and ms.created_at > now() - interval '90 days'
         order by ms.created_at desc limit 1) s on true
  left join lateral (
        select coalesce(a.marca, case
            when coalesce(nullif(p.company_name_override, ''), p.company_name, '')
                 ~* '^\s*(the\s+)?founders\s+club\s*$' then 'club'
            when concat_ws(' ', p.company_name_override, p.company_name,
                           d.content -> 'empresa' ->> 'sector')
                 ~* '(staffing|recruit|headhunt|executive search|outsourcing|call cent(er|re)|virtual assistant)'
              or coalesce(d.content -> 'empresa' ->> 'descripcion', '')
                 ~* '((staffing|recruitment|recruiting|outsourcing) (company|firm|agency)|virtual assistants?|(offshore|nearshore|remote) (talent|staff|teams?|professionals|filipino|latin american|latam))'
            then 'competidor'
            else 'prospecto' end) as tipo) t on true
  left join lateral (
        select rj.status from public.research_jobs rj
         where rj.slack_user_id = a.slack_user_id
         order by rj.created_at desc limit 1) j on true
 where a.en_canal and a.excluido is not true;

revoke all on public.lista_asistentes_vista from anon, authenticated;
grant select on public.lista_asistentes_vista to authenticated;

-- ---------------------------------------------------------------------------------
-- Lo que el panel puede escribir.
-- ---------------------------------------------------------------------------------

-- Crear una lista a partir de un canal. El worker la rellena en su siguiente pasada.
create function public.panel_lista_crear(p_canal text, p_nombre text) returns uuid
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_canal  text := upper(btrim(coalesce(p_canal, '')));
    v_nombre text := btrim(coalesce(p_nombre, ''));
    v_id     uuid;
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    if v_canal !~ '^[CG][A-Z0-9]{5,}$' then
        raise exception 'invalid channel id';
    end if;
    if char_length(v_nombre) not between 1 and 80 then
        raise exception 'invalid name: must be 1 to 80 characters';
    end if;
    insert into public.listas_evento (nombre, slack_channel_id, creada_por)
    values (v_nombre, v_canal, public.panel_email())
    on conflict (slack_channel_id) do update set nombre = excluded.nombre, activa = true
    returning id into v_id;
    return v_id;
end;
$$;

-- Marcar (o desmarcar) que ya se habló con alguien.
create function public.panel_lista_hablado(p_lista uuid, p_usuario text, p_hablado boolean)
    returns void
    language plpgsql
    security definer
    set search_path = ''
as $$
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    update public.lista_asistentes
       set hablado_at  = case when coalesce(p_hablado, false) then coalesce(hablado_at, now()) end,
           hablado_por = case when coalesce(p_hablado, false)
                              then coalesce(hablado_por, public.panel_email()) end
     where lista_id = p_lista and slack_user_id = p_usuario;
    if not found then
        raise exception 'attendee not found';
    end if;
end;
$$;

-- Apuntar una nota. Hablar con alguien y apuntar algo van juntos: la nota lo marca.
create function public.panel_lista_nota(p_lista uuid, p_usuario text, p_texto text)
    returns uuid
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_texto text := btrim(coalesce(p_texto, ''));
    v_id    uuid;
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    if char_length(v_texto) not between 1 and 4000 then
        raise exception 'invalid note: must be 1 to 4000 characters';
    end if;
    update public.lista_asistentes
       set hablado_at  = coalesce(hablado_at, now()),
           hablado_por = coalesce(hablado_por, public.panel_email())
     where lista_id = p_lista and slack_user_id = p_usuario;
    if not found then
        raise exception 'attendee not found';
    end if;
    insert into public.lista_notas (lista_id, slack_user_id, texto, autor)
    values (p_lista, p_usuario, v_texto, public.panel_email())
    returning id into v_id;
    return v_id;
end;
$$;

-- Decir a mano quién es alguien: prospecto, competidor o del club. null lo deja otra
-- vez en lo que deduzca la vista.
create function public.panel_lista_marca(p_lista uuid, p_usuario text, p_marca text)
    returns void
    language plpgsql
    security definer
    set search_path = ''
as $$
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    if p_marca is not null and p_marca not in ('prospecto', 'competidor', 'club') then
        raise exception 'invalid mark';
    end if;
    update public.lista_asistentes set marca = p_marca
     where lista_id = p_lista and slack_user_id = p_usuario;
    if not found then
        raise exception 'attendee not found';
    end if;
end;
$$;

revoke all on function public.panel_lista_marca(uuid, text, text) from public, anon;
grant execute on function public.panel_lista_marca(uuid, text, text) to authenticated;
revoke all on function public.panel_lista_crear(text, text) from public, anon;
revoke all on function public.panel_lista_hablado(uuid, text, boolean) from public, anon;
revoke all on function public.panel_lista_nota(uuid, text, text) from public, anon;
grant execute on function public.panel_lista_crear(text, text) to authenticated;
grant execute on function public.panel_lista_hablado(uuid, text, boolean) to authenticated;
grant execute on function public.panel_lista_nota(uuid, text, text) to authenticated;
