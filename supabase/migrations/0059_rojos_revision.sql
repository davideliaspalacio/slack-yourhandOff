-- Lo que la revisión del seguimiento de lo rojo (0055, 0058) encontró que faltaba en el
-- esquema. Tres cosas pequeñas, las tres para que el agente insista MENOS:
--
-- 1. `avisos_rojos.persona_estado`: el estado de la persona cuando salió el aviso. Si
--    después alguien la pasa a `contactado` o `cliente` por un camino sin botón de Slack
--    (el panel, Claude), `rojos.barrer` lo ve comparando con este valor y cierra el
--    aviso. Sin él no se puede: un lead caliente ya está `contactado` cuando sale su
--    aviso, y `prospects.updated_at` cambia por cosas que no son el estado.
-- 2. `resultados_contacto.espera_intentos`: cuántas veces seguidas falló Slack al
--    publicar el recordatorio de "Waiting on their reply". Como
--    `avisos_rojos.recordatorio_intentos`: al tercer fallo se da por mandado, en vez de
--    reintentarlo en cada vuelta del bucle para siempre.
-- 3. `rojos_dias_laborables`: qué días de la semana hay recordatorios, escalados,
--    recordatorios de espera y cierre del día (ISO: 1 es lunes y 7 domingo). De lunes a
--    viernes; un aviso del viernes por la noche se recuerda el lunes a primera hora.
--
-- 0001 a 0058 no se tocan (0054 está reservada, y 0056 y 0057 son de otros). Esto solo
-- añade, y nada publica más por aplicarlo.

alter table public.avisos_rojos
    add column persona_estado text
        check (persona_estado is null or char_length(persona_estado) <= 40);

alter table public.resultados_contacto
    add column espera_intentos integer not null default 0 check (espera_intentos >= 0);

insert into public.config (key, value) values
    ('rojos_dias_laborables', '[1, 2, 3, 4, 5]'::jsonb)
on conflict (key) do nothing;

-- Política propia para esta clave y ninguna más, como cada grupo desde 0012: de uno a
-- siete enteros entre 1 y 7. El `case` protege su cast: solo se evalúa si es una lista
-- (0023).
create policy panel_ajusta_dias_rojos on public.config for update to authenticated
    using (public.is_panel_user() and key = 'rojos_dias_laborables')
    with check (
        public.is_panel_user()
        and key = 'rojos_dias_laborables'
        and case when jsonb_typeof(value) = 'array'
                 then jsonb_array_length(value) between 1 and 7
                      and not jsonb_path_exists(value, '$[*] ? (@.type() != "number")')
                      and not jsonb_path_exists(
                          value, '$[*] ? (@ < 1 || @ > 7 || @ != @.floor())')
                 else false
            end
    );
