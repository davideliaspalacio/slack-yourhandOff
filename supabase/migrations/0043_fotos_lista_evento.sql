-- La foto de perfil de Slack de cada asistente de una lista de evento (0042).
--
-- En un retiro hay que reconocer a la persona antes de saludarla: el nombre no basta.
-- `users.info` (de solo lectura, ya en la lista blanca del lector) trae la dirección de
-- la foto; aquí solo se guarda esa dirección, nunca la imagen.
--
-- `perfil_at` dice cuándo se leyó el perfil por última vez. Nace vacío en las filas que
-- ya existían, y el worker vuelve a leer a quien lo tenga vacío: así las listas ya
-- creadas reciben sus fotos sin tocar nada más.

alter table public.lista_asistentes
    add column foto_url  text check (foto_url is null or char_length(foto_url) <= 500),
    add column perfil_at timestamptz;
