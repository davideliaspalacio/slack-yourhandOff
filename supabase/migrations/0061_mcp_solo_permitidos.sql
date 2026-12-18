-- El MCP remoto, solo para una lista cerrada de personas.
--
-- Hasta aquí, cualquiera de `panel_users` podía conectar su asistente al MCP (token
-- estático de 0023 u OAuth de 0026). El dueño pidió que solo dos personas puedan. Estar
-- en el panel deja de bastar: hace falta ADEMÁS estar en la clave `mcp_emails`.
--
-- La lista se siembra VACÍA, y vacía significa NADIE: tras aplicar esta migración el MCP
-- queda cerrado para todos hasta que alguien escriba los correos a mano, por ejemplo
--
--     update config set value = '["persona@example.com"]'::jsonb where key = 'mcp_emails';
--
-- Se cambia solo a mano en la base, igual que `dm_historial_emails` (0048) y el kill
-- switch: ninguna política de `config` deja tocar esta clave desde el panel, así que
-- nadie se añade solo. Los correos reales no van en el repositorio.
--
-- Dónde se comprueba (siempre con `mcp_permitido`, una sola definición):
--   * en cada petición a `/mcp`, sin caché, para los dos tipos de credencial
--     (`web/mcp_auth.py`): quitar un correo de la lista corta el acceso en la petición
--     siguiente;
--   * al entrar por OAuth, al canjear el código y al renovar (`web/oauth.py`);
--   * al crear un token estático desde el panel (abajo).
--
-- 0001 a 0059 ya están aplicadas en producción: nunca se tocan. Esto solo añade, más un
-- `create or replace` de `panel_crear_token_mcp` (0023) con el mismo contrato y una
-- comprobación más.

insert into public.config (key, value) values
    -- Los correos (en minúsculas) que pueden usar el MCP remoto. Vacía = nadie.
    ('mcp_emails', '[]'::jsonb)
on conflict (key) do nothing;

-- Si este correo puede usar el MCP: está en el panel Y está en la lista. Un valor que no
-- sea una lista de textos no deja pasar a nadie, y si falta la clave tampoco.
create function public.mcp_permitido(p_email text) returns boolean
    language sql stable
    security definer
    set search_path = ''
as $$
    select p_email is not null
       and btrim(p_email) <> ''
       -- panel_users.email está siempre en minúsculas (check de 0006).
       and exists (
           select 1 from public.panel_users u where u.email = lower(btrim(p_email))
       )
       and exists (
           select 1
             from public.config c
            cross join lateral jsonb_array_elements(
                      case when jsonb_typeof(c.value) = 'array' then c.value else '[]'::jsonb end
                  ) as e(correo)
            where c.key = 'mcp_emails'
              and jsonb_typeof(e.correo) = 'string'
              and lower(btrim(e.correo #>> '{}')) = lower(btrim(p_email))
       )
$$;

-- Interna: la llaman el servicio web (que conecta como dueño) y la función de abajo.
revoke all on function public.mcp_permitido(text) from public, anon, authenticated;

-- Crear un token estático exige ahora estar en la lista. El cuerpo es el de 0023 sin
-- más cambio que esa comprobación; firma, permisos y mensajes siguen igual. El mensaje
-- de la negativa lo enseña el panel tal cual, así que va en inglés y dice el motivo.
create or replace function public.panel_crear_token_mcp(p_nombre text) returns text
    language plpgsql
    security definer
    set search_path = ''
as $$
declare
    v_email  text := public.panel_email();
    v_nombre text := trim(coalesce(p_nombre, ''));
    v_token  text;
begin
    if not public.is_panel_user() then
        raise exception 'not authorized';
    end if;
    if not public.mcp_permitido(v_email) then
        raise exception 'not authorized: assistant access is limited to an approved list of people';
    end if;
    if char_length(v_nombre) not between 1 and 60 then
        raise exception 'invalid name: use 1 to 60 characters';
    end if;

    -- Dos clics a la vez no deben pasarse del máximo.
    perform pg_advisory_xact_lock(hashtext('mcp_tokens:' || v_email));
    if (select count(*) from public.mcp_tokens
         where email = v_email and revocado_at is null) >= 5 then
        raise exception 'too many tokens: revoke one first';
    end if;

    v_token := public.mcp_token_aleatorio();
    insert into public.mcp_tokens (email, nombre, token_hash, sufijo)
    values (
        v_email,
        v_nombre,
        encode(sha256(convert_to(v_token, 'UTF8')), 'hex'),
        right(v_token, 4)
    );
    return v_token;
end;
$$;
