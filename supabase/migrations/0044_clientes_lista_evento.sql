-- Clientes y gente con la que ya se habló, en la lista de un evento (0042).
--
-- En el retiro hay tres clases de persona y cada una pide otra conversación: un cliente
-- (se le saluda y se le cuida), alguien con quien ya hubo una reunión que no cerró (se
-- retoma) y un prospecto nuevo. Eso lo sabe HubSpot, no Slack: el worker
-- (ingest/lista_evento.py) pregunta por las empresas con etapa `customer` y por las que
-- tienen o tuvieron algún deal, las cruza por dominio y por nombre con la empresa de
-- cada asistente, y lo apunta aquí. Solo LEE de HubSpot.
--
--   crm = 'cliente'   la empresa es cliente en HubSpot
--   crm = 'conocido'  la empresa tiene algún deal u oportunidad y no es cliente
--
-- Un cliente pasa a `tipo = 'cliente'`: sale en su propio grupo y no ocupa sitio en el
-- ranking de prospectos. Un "conocido" sigue siendo un prospecto (no cerró) y conserva
-- su puesto; el panel lo marca. La marca manual (`marca`) sigue mandando, y ahora admite
-- también 'cliente'.

alter table public.lista_asistentes
    add column crm         text check (crm in ('cliente', 'conocido')),
    add column crm_empresa text check (crm_empresa is null or char_length(crm_empresa) <= 200);

alter table public.listas_evento add column crm_at timestamptz;

alter table public.lista_asistentes drop constraint lista_asistentes_marca_check;
alter table public.lista_asistentes add constraint lista_asistentes_marca_check
    check (marca in ('prospecto', 'competidor', 'club', 'cliente'));

-- La misma vista de 0042 con dos cambios: el cliente tiene su propio `tipo`, y `crm` y
-- `crm_empresa` van al final (create or replace solo deja añadir columnas por el final).
create or replace view public.lista_asistentes_vista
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
         + case when jsonb_array_length(f.deslocalizables) > 0 then 10 else 0 end) end as puntos,
       a.crm,
       a.crm_empresa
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
            when a.crm = 'cliente' or p.state = 'cliente' then 'cliente'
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
 where a.en_canal and a.excluido is not true;;

create or replace function public.panel_lista_marca(p_lista uuid, p_usuario text, p_marca text)
    returns void
    language plpgsql
    security definer
    set search_path = ''
as $$
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    if p_marca is not null and p_marca not in ('prospecto', 'competidor', 'club', 'cliente') then
        raise exception 'invalid mark';
    end if;
    update public.lista_asistentes set marca = p_marca
     where lista_id = p_lista and slack_user_id = p_usuario;
    if not found then
        raise exception 'attendee not found';
    end if;
end;
$$;
