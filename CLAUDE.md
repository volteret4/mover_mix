# mover_mix

FastAPI (`app.py`) sobre `mover.py`. Token obligatorio (`MOVER_MIX_TOKEN`, cabecera `X-Token`).

- **Regla:** lo que no está en Mix solo se COPIA; mover es solo para reclasificar dentro de Mix. Se comprueba en `execute()` y en `move_file()`, y la biblioteca se monta `:ro`.
- Ruta real de una canción: base de Navidrome (`NAVIDROME_DB`, solo lectura) → `LIBRARY_ROOTS[library.path] + media_file.path`.
- Canciones que solo están en el PC: el cliente las sube con `POST /api/upload?name=…[&dir=…]` (cuerpo crudo; .cue y carátula a la misma `dir`) a `UPLOADS_PATH` (por defecto `$HOME/subidas`), que `resolve()` acepta como raíz. `execute()` borra la carpeta tras copiar; las abandonadas se purgan a las 24 h en la siguiente subida.
- `update_playlists()` borra y regenera todos los `.m3u` de la raíz de `MIX_PATH`. Una operación a la vez (`LOCK`).
- **La copia no espera a internet**: fecha y carátula salen de las bases propias y del original; a MusicBrainz/Discogs se les dan `ESPERA_FECHA` (12 s) y lo que falte se apunta en `$HOME/.cache/mover_mix/pendientes.json` (`pendientes.py`, reintentos durante unos 10 días; `GET /api/pendientes`). Al terminarlo solo se cambian etiquetas, no el nombre.
- `fecha_original_mix.py` y `embeed_cover.py` se lanzan como subprocesos sobre el fichero copiado; su caché va en `$HOME` (= `/data`).
- vvmm es opcional: `/api/vvmm` responde 501 si no hay `main.py` en `VVMM_DIR`.
- El código va dentro de la imagen: tras cambiarlo, `docker compose up -d --build`.
- Nada de rutas, usuarios ni claves concretas en el código del servicio: todo por entorno (`.env.example`).
- `escritorio/` es la parte de PC (antes `~/Scripts/Musica/MoverMusica`), con rutas propias del equipo. Va también en la imagen porque `/revision/` importa `escritorio/revisar_calidad_mix.py`. `mover_mix_server.py` y la revisión nocturna corren en el servidor desde ahí, fuera de Docker.
- `escritorio/{sopsdotenv.py,caratula_pista.sh,slskd_buscar.sh,_comun.sh}` son copias de `Scripts/tools`: se edita el original y se reparte con `tools/sincronizar --aplicar`.
