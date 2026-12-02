-- El tamaño de la empresa y el enlace a sus vacantes, en la lista de un evento (0042).
--
-- 1. Tamaño por número de empleados, y solo con un número que tenga de dónde salir:
--    · `linkedin`: el contador de empleados de la página de empresa en LinkedIn, que ya
--      guardaba el research en `datos_proveedor` (o el último mes de su serie).
--    · `research`: el número que el research leyó en una página que cita.
--    Va con su fuente y su fecha para que quien lo lea sepa cuánto fiarse. Sin ninguno
--    de los dos, la columna queda vacía: no se rellena con una estimación.
--
--    Lo que NO se enseña, a propósito, porque en los datos reales salió mal:
--    · Los ingresos del proveedor (`ingresos_anuales_usd`): 8 empresas de 229, y entre
--      ellas una de 2 empleados con 29,8 millones.
--    · El rango de empleados del proveedor: contradice a su propio contador (una
--      empresa de 28 personas con rango "2 a 10", una de 1.005 con "11 a 50").
--
-- 2. `vacantes_enlaces`: las páginas donde el research vio las vacantes
--    (`contratacion.fuentes`), para abrir la publicación desde la tarjeta.
--
-- La misma vista de 0044 con cuatro columnas al final (create or replace solo deja
-- añadir por el final).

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
       a.crm_empresa,
       g.empleados,
       g.empleados_fuente,
       g.empleados_fecha,
       case when jsonb_typeof(d.content -> 'contratacion' -> 'fuentes') = 'array'
            then d.content -> 'contratacion' -> 'fuentes' else '[]'::jsonb end as vacantes_enlaces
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
