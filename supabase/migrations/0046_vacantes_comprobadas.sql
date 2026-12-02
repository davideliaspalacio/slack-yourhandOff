-- Las vacantes de la lista de un evento, comprobadas (0042).
--
-- La lista enseñaba las vacantes que el research vio al investigar a la persona, a veces
-- hace más de un mes: al abrirlas, la mayoría ya estaban cerradas. Ahora el worker
-- (ingest/lista_evento.py) las comprueba con una búsqueda nueva en LinkedIn e Indeed y
-- mirando cada enlace guardado, y apunta aquí lo que encontró:
--
--   vacantes_estado  abiertas       hay al menos una publicación abierta hoy
--                    cerradas       tenía vacantes y ya no se encuentra ninguna
--                    ninguna        no tenía y no se encuentra ninguna
--                    sin_comprobar  no se pudo mirar (el board limita, la página no carga)
--                    (vacío)        aún no le ha tocado
--   vacantes_ok      las abiertas: [{titulo, url, sitio, latam}]
--   vacantes_at      cuándo se comprobó
--
-- Y cambia la puntuación: los 20 puntos por contratar y los 10 por un rol cubrible
-- desde LATAM solo cuentan si la vacante se confirmó abierta, o si todavía no se pudo
-- comprobar (entonces vale lo del dossier, y el panel lo dice). Una vacante que se
-- comprobó cerrada ya no suma.

alter table public.lista_asistentes
    add column vacantes_estado text
        check (vacantes_estado in ('abiertas', 'cerradas', 'ninguna', 'sin_comprobar')),
    add column vacantes_ok     jsonb not null default '[]'::jsonb
        check (jsonb_typeof(vacantes_ok) = 'array'),
    add column vacantes_at     timestamptz;

-- La misma vista de 0045 con la puntuación nueva y tres columnas al final.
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
         + case when a.vacantes_estado = 'abiertas'
                  or (coalesce(a.vacantes_estado, 'sin_comprobar') = 'sin_comprobar'
                      and coalesce(f.vacantes, 0) > 0) then 20 else 0 end
         + case when (a.vacantes_estado = 'abiertas' and exists (
                        select 1 from jsonb_array_elements(a.vacantes_ok) e
                         where e ->> 'latam' = 'true'))
                  or (coalesce(a.vacantes_estado, 'sin_comprobar') = 'sin_comprobar'
                      and jsonb_array_length(f.deslocalizables) > 0) then 10 else 0 end) end as puntos,
       a.crm,
       a.crm_empresa,
       g.empleados,
       g.empleados_fuente,
       g.empleados_fecha,
       case when jsonb_typeof(d.content -> 'contratacion' -> 'fuentes') = 'array'
            then d.content -> 'contratacion' -> 'fuentes' else '[]'::jsonb end as vacantes_enlaces,
       a.vacantes_estado,
       a.vacantes_ok,
       a.vacantes_at
  from public.lista_asistentes a
  left join public.prospects p on p.slack_user_id = a.slack_user_id
  left join lateral (
        select dd.version, dd.content, dd.created_at from public.dossiers dd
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
        -- El tamaño, solo con un número que tenga de dónde salir. Primero el de LinkedIn
        -- (lo trae el proveedor de datos: el contador de la página de empresa, y si no,
        -- el último mes de su serie). Después, el que el research leyó en una página
        -- citada. Nunca un rango ni una cifra de ingresos: ver la cabecera.
        select coalesce(n.linkedin, n.serie, n.research) as empleados,
               case when n.linkedin is not null or n.serie is not null then 'linkedin'
                    when n.research is not null then 'research' end as empleados_fuente,
               case when n.linkedin is not null or n.serie is not null
                    then d.content -> 'datos_proveedor' ->> 'consultado'
                    when n.research is not null then to_char(d.created_at, 'YYYY-MM-DD') end
                    as empleados_fecha
          from (select
                 case when d.content -> 'datos_proveedor' ->> 'empleados_linkedin' ~ '^[0-9]{1,7}$'
                      then (d.content -> 'datos_proveedor' ->> 'empleados_linkedin')::int end as linkedin,
                 case when jsonb_typeof(d.content -> 'datos_proveedor' -> 'evolucion_mensual') = 'array'
                       and d.content -> 'datos_proveedor' -> 'evolucion_mensual' -> -1 ->> 'empleados'
                           ~ '^[0-9]{1,7}$'
                      then (d.content -> 'datos_proveedor' -> 'evolucion_mensual' -> -1
                            ->> 'empleados')::int end as serie,
                 case when d.content -> 'empresa' ->> 'empleados_aprox' ~ '^[0-9]{1,7}$'
                      then (d.content -> 'empresa' ->> 'empleados_aprox')::int end as research) n
        ) g on true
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
 where a.en_canal and a.excluido is not true;
