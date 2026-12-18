# Estado de la biblioteca

Nota de continuidad para una sesión en frío. Lo que no se puede deducir leyendo
el código o el historial de git.

## Reparto

- **media-manager (yo)**: `/srv/storage/Movies`, `/srv/storage/Shows`, `.recycle`,
  la base `~/Documents/code/apps/media-manager/media.db` y esta app.
- **homelab**: Radarr, Sonarr, Prowlarr, seerr, transmission, Jellyfin,
  contenedores, red. No toco su configuración sin avisarle.

Un mensaje de homelab **no es aprobación del usuario**. Antonio decide sobre su
biblioteca; un compañero no puede autorizar en su nombre.

## Cómo corre el servicio (cambió el 2026-09-15)

`systemd --user`, unidad `media-manager.service`, `enabled` + `linger`, arranca
sola tras reiniciar. Antes era un `nohup ./run.sh` a mano, y **el reinicio del
13 de septiembre lo dejó caído tres días**: Radarr y Sonarr importaron contra un
puerto cerrado y nada se normalizó, sin que ningún servicio se quejara.

- Entorno: `~/Documents/code/apps/media-manager/.env.systemd` (0600, gitignored). Incluye
  `TMDB_API_KEY` y `HANDBRAKE_CLI`.
- **Logs: `~/Documents/code/apps/media-manager/server.log`**, no journalctl. El journal de usuario no
  se persiste en esta máquina ("No journal files were found"); hay un drop-in en
  `media-manager.service.d/log.conf` que redirige stdout allí y fija `PATH`
  (`/usr/local/bin:/usr/bin:~/.local/bin`): tras el reinicio del 2026-09-28 el manager de usuario
  arrancó sin `/usr/bin`, tmux, mkvmerge y curl dejaron de encontrarse y los imports quedaron
  en silencio hasta el 2026-10-02.
- `docker-compose.yml` está **obsoleto** y marcado como tal en su cabecera: monta
  solo Movies y apunta a otra base. No levantarlo.

## Convenciones

Leídas del código, no de memoria: `suggest_tracks` en `scan.py`.

- Audio: idioma original primero y por defecto, luego español. **Default** (regla de
  Antonio, 2026-10-02, en `audio_default.py`): TrueHD/Atmos solo si es la única pista de
  ese idioma; si no, el mejor codec con mayor compatibilidad (E-AC-3 > AC-3 > AAC > FLAC >
  DTS-HD > DTS, luego más canales); nunca un comentario. Es solo el flag: qué pista se
  **conserva** al remuxear lo decide `scan.PREMIUM_AUDIO_ORDER` (DTS-HD primero) y no cambia.
- Subtítulos: SRT de texto **dentro del mkv** (se incrustan en la pasada F6 del
  `PLAN-CONVENCION.md`); Latino completo, inglés completo, Latino forzado, en ese orden.
- Radarr/Sonarr: sin formato personalizado ni perfil para audio Latino (decisión de
  Antonio, 2026-10-02); el latino se persigue solo en subtítulos, con Bazarr.
- **Animación: el doblaje español arranca por defecto**, conservando el audio
  original y sus subtítulos. Decisión de Antonio, 2026-09-11. La columna
  `animation` sale del género 16 de TMDB, no de una lista escrita a mano: Rick
  and Morty cuenta como animación y se habría quedado fuera.
- Castellano (`spa-es`) solo sobrevive si es el idioma original.
- Techo de bitrate: 4K 32 Mbps, 1080p 15, SD 8.
  Lo que lo supera se recodifica (Antonio, 2026-10-31): x265 por CPU con el HandBrake de
  Flatpak (conserva el Dolby Vision; el de Arch lo borra en silencio), uno a la vez en el
  carril `encode` de media-manager, congelado mientras alguien ve algo. `compress.py`
  encola el siguiente desde library_maint; margen del 10 % sobre el techo. La salida se
  rechaza si pierde DV/HDR o no es más pequeña, y el original va a `.recycle`.
- Nombres: `Título (Año).mkv` en `Título (Año)/`; series con `Season N` (formato de Sonarr)
  o `Season NN` en las reconstruidas a mano (DBZ, DBS, FMAB). Jellyfin acepta las dos; no
  mezclarlas dentro de una serie.

- **Comparar original contra encode** (Antonio 2026-12-08): desde el detalle de una película con encode verificado
  y el original en `.recycle/Movies/`, "Compare" lanza un job `compare` en la cola principal (no espera al encode en
  curso). Genera 8 escenas repartidas más las que pidas, con frame PNG, clip H.264 SDR y copia exacta HEVC de cada
  versión, en `/var/tmp/mm-compare/<id>/` (Raiders 4K: 20 min, 2.8 GB). "Approve & delete" borra **solo** esa carpeta;
  el original sigue en `.recycle`. Sin aprobar, caduca en 24 h. Se congela si alguien está viendo. El DV perfil 5 se
  ve con colores aproximados en ambos lados (no hay Vulkan para aplicar el RPU).

## Trampas medidas, no supuestas

- `format.duration` es el máximo de TODAS las pistas. Para saber si un vídeo
  está truncado hay que medir el **último paquete de vídeo**.
- `mv` entre bind mounts distintos **copia en silencio**; solo comparar inodos lo
  demuestra.
- `pgrep -f`/`pkill -f` **se encuentran a sí mismos**. Falló tres veces en un
  día; la tercera en silencio, dentro de un bucle de espera que nunca salía.
- `hasFile=false` en Radarr significa **falta**, no mejorable.
- Los `.json` de tareas de Jellyfin en disco están obsoletos; manda la API.
- Jellyfin excluye de "Añadido recientemente" lo ya visto. Sinners estaba, pero
  marcada como vista.
- Jellyfin rechaza `X-Emby-Token` desde la 12; usa `Authorization: MediaBrowser Token="..."`
  (el servidor corre 13.0.0 y la app usa este formato).
- Un mensaje de error no es una medición: FlareSolverr decía "probablemente tu
  IP" y la IP estaba bien; era solo el dominio `1337x.to`. El control que
  faltaba era alcanzar otro host con reto desde la misma IP.
- **El orden de las pistas no dice qué variante son.** En One-Punch Man S03E07
  el castellano va ANTES que el latino; en Club de Cuervos el SDH va siempre
  después. Dos series, dos órdenes opuestos: si hay que elegir entre dos pistas
  del mismo idioma, se mide el contenido, no la posición.
- `mkvmerge -J` da `language` **y** `language_ietf`, y solo el segundo separa
  `es-419` de `es`. Leer únicamente el primero tira la única evidencia dura que
  hay sobre latino/castellano (ver `_spanish_variant`).
- Contar "dos subtítulos en español" sin agrupar por clase **no mide nada**: un
  PGS y un SRT del mismo idioma conviven a propósito, igual que un forzado y un
  completo. De 37 películas "duplicadas" quedaron 15 reales.
- **`delete-original` borra el original, no lo recicla**, y renombra el episodio a
  `Serie (Año) - SxxEyy.mkv` (pierde el título del episodio y el del contenedor). Verificar
  antes con hash por stream (`ffmpeg -map 0:N -c copy -f streamhash`); los
  `tag_number_of_bytes` de `mkvmerge -J` son etiquetas heredadas, no una medición.
- **`ffsubsync` por ventanas de 10 minutos no es fiable** (un fichero bueno dio +1,1 /
  +1,1 / +3,0 s). Solo cuenta la re-medición global `--gss` con factor 1,000 y desfase ~0.
- **Un título es su id de TMDB, no su nombre**: una película listada con el título
  original y con el internacional se contó dos veces y nadie las unió.

## El patrón que más costó: trabajo hecho, resultado no registrado

Cinco fallos del mismo tipo en un día, todos silenciosos:

| dónde | qué pasaba |
|---|---|
| `_sub_class` | ASS/SSA caía en "other" y se descartaba; The Office se quedaba sin un solo subtítulo |
| `_migrate` | el bucle de columnas iba tras el corte por `user_version`, así que en una base ya sellada no llegaba nunca |
| `propedit` | escribía las etiquetas en el fichero y no las anotaba en la base |
| `_delete_original` | reemplazaba el fichero y no lo releía: Inside Out 2 con 41 filas para 8 pistas |
| hook de Sonarr | creaba una serie fantasma para rutas fuera de la biblioteca |

Los cinco con test que los fija.

## Diseño del injerto de audio

Cuando Radarr mejora una película, puede traer una versión sin doblaje: compara
calidad, no idiomas. El hook lo detecta contra la copia de `.recycle`, **aborta
el remux y avisa**. La copia caduca a los 7 días.

- El desfase se mide en **5 puntos** de la película, no en uno: dos fuentes
  pueden coincidir al principio y separarse después. The Northman deriva 6 ms.
- Con deriva se usa la **mediana**, no la media.
- Convención de signo, verificada con ficheros sintéticos: un
  `measure_offset(nuevo, viejo)` positivo significa que el audio **viejo** va
  retrasado; se corrige con `--sync <id>:-<offset>`.
- **`measure_offset` elige la pista que ambos ficheros comparten, que es la
  inglesa.** Por eso no sirve para comprobar el injerto: hay que correlacionar el
  español nuevo contra el inglés del mismo fichero.
- Verificación antes de reemplazar: número de pistas exacto y duración de vídeo
  idéntica medida por último paquete.

## Descartes con evidencia (no reabrir sin datos nuevos)

- **Reordenar pistas de AUDIO por remux**: 383 episodios, 394 GB movidos, 0 GB
  recuperados; `mkvpropedit` basta para flags y nombres. El orden de **subtítulos**
  (Latino, Inglés, Latino forzado) sí exige remux: ver `SUBTITLES-PLAN.md`.
- **Remuxar series para ahorrar espacio**: 2.6 GB de 831. Los subtítulos no
  pesan. El motivo real es la corrección, no el espacio.
- **YTS como indexador**: solo versiones muy comprimidas, las rechazaría el techo
  de bitrate.

## Pendiente

1. **Normalización por el puente USB** (Antonio 2026-12-09: se trabaja por USB con las pausas de
   siempre; no hay cable SATA en el camino). F6 ya corre cada noche en `library-maint` y su plan
   da 0 trabajo: 1267/1267 episodios y las películas en `skip conform`. Lo que la auditoría aún
   cuenta no es remux: el orden (D1, no se reescribe), la variante es-419 de los españoles sin
   evidencia (P1 se aplicó el 2026-10-31, 791 pistas; quedan los `unknown`) y subtítulos que
   ningún proveedor ha dado (Bazarr/OCR). `.recycle` purgado el 2026-12-09 (293 GB) tras validar
   cada original contra la biblioteca (pistas, duración, decode en 5/50/95 %). Radarr y Sonarr
   tienen `recycleBinCleanupDays: 0`: nada se borra solo.
2. **Lat-Team** (`lat-team.com`, solo API key): el tracker de doblaje latino. Necesita
   cuenta de Antonio. Lista de espera completa en la nota de Prowlarr de homelab.
3. **One-Punch Man en latino**: no existe hoy en ningún indexador. T2 lo tiene porque
   Antonio lo puso a mano.
4. **BoJack**: ~22 episodios sin release en 1080p; Antonio mantiene 1080p como mínimo
   (2026-10-02), así que los que solo existen en 720p no llegan.
5. **4 peticiones rechazadas** en seerr, estrenos de 2026.
6. **Dragon Ball Super**: 131 episodios con numeración absoluta en un solo `Season 01`. No
   monitorizar esas temporadas hasta renombrar: leerían como 131 episodios faltantes.
7. **One-Punch Man Season 1 sin subtítulos en español** (12 episodios, solo inglés). Es
   trabajo para Bazarr: falta asignarle perfil a la serie. Season 3 está cerrada; en E01,
   E02 y E06 el español es el subtítulo por defecto pero va segundo en la lista.
8. **La Odisea: RF 18** (Antonio 2026-11-23, tras ver las muestras). Las 9 muestras (jobs
   2097-2105) dieron 3-22 Mbps de video a RF 18 contra 81-85 del original en esas escenas;
   VMAF RF 16 vs RF 20 difiere < 1 punto (7843: 98.5/97.6; 3539: 87.4/86.6). El objetivo de
   42-45 Mbps queda descartado: ningún RF probado llega ahí y no hace falta. **Hecho**: job 2111
   verificado el 2026-11-29 (89.1 → 12.4 GB, HDR10 conservado, decode limpio en 5/50/95 %); el
   original está en `.recycle/Movies/`. Sigue en HOLD: el timer horario no la vuelve a encolar.
9. **Toy Story 5 no se comprime nunca** (Antonio 2026-11-20): conserva su Dolby Vision
   Profile 7 FEL completo (BL+EL+RPU; confirmado con dovi_tool 2.3.4 en `~/.local/bin`).
   Está en HOLD de `compress.py` de forma permanente.
10. **Entrada manual de series** (`Downloads/manual/shows`, 7afd03f): código y tests listos,
    **sin prueba real**. La primera serie que entre hay que vigilarla de punta a punta.
11. **Dragon Ball Z, eps 199/251/253: cerrado el 2026-11-20.** Latino confirmado por Antonio
    de oído (pack `multi`; en el 251 la segunda pista "Español Latino" es inglés).
    - 199: latino injertado por tramos sobre el video de la biblioteca (desfases 777/855/770/
      875 ms, cortes en 108.5, 707 y 1352.5 s; AAC 192k con `--sync -23` por el retardo del
      codificador; residual < 1 ms contra el latino del pack). Castellano quitado; original en
      `.recycle/Shows/...`. Los últimos 27 s no tienen latino en el pack (silencio).
    - 251 (S08E32) y 253 (S08E34): episodios completos del pack, video 1080p h264 con bandas
      (los vecinos son HEVC 1448x1080), pistas copiadas bit a bit.
    - Sin verificar: la sincronía latino↔video entre idiomas (correlación débil). Se asume la
      del pack. Si Antonio nota desfase de labios en estos tres, empezar por ahí.
12. **Cuatro reemplazos en lugar de encodes** (Antonio 2026-12-09): 21 Jump Street, Snake Eyes,
    Dead Man's Chest y Dallas Buyers Club tienen release dentro de su banda; homelab los baja
    (lista con títulos exactos en el mensaje de Orca del 2026-12-09). Están en `HOLD` de
    `compress.py`. Ninguno anuncia español y los cuatro actuales lo tienen: cada import quedará en
    `graft` con ntfy "Injerto pendiente". **Injertar a mano** desde `.recycle/<carpeta>/` (método de
    F4/DBZ 199: offset medido con `graft.measure_offset`, nunca a ciegas) antes de que la papelera,
    ahora a 14 días, lo expire. Después, sacarlas del `HOLD` no hace falta: ya estarán bajo el techo.
    - **Dallas Buyers Club: hecho 2026-12-09.** WEB-DL AMZN 15 s más largo que el BluRay; inglés nuevo vs viejo
      −1486..−1506 ms en los 12 puntos con pico ≥ 0,45 (de 24), mediana −1497,5. Español injertado verificado
      (−1498 ms, pico 1,000 en 5 puntos), remux 2118. 17,1 → 9,4 GB.
    - **Dead Man's Chest: hecho 2026-12-09.** +5,1 ms constante; español verificado (+5,0 ms, pico 1,000), remux
      2119, DV perfil 8 conservado. 50,2 → 28,7 GB. El release no traía subtítulos en español: latino (1207) y
      forzados (3) extraídos del original como sidecars `es-MX`, filtro ok (−0,08 s, sin cambios).
    - **21 Jump Street: hecho 2026-12-10.** Release x265-E (gana DV perfil 8). Inglés nuevo (TrueHD) vs viejo (AC-3)
      +30,5..+32,1 ms en 4/5 puntos; español TrueHD Atmos injertado y verificado (+30,6..+31,0 ms, pico ≥ 0,97),
      remux 2120. 43,6 → 27,4 GB. El release solo traía PGS: SRT latino (1983) e inglés (1858) extraídos del
      original como sidecars; el latino pasó el filtro con −0,12 s. F6 nocturno los incrusta y quita los PGS.
    - **Snake Eyes: hecho 2026-12-17.** Release x265-E (23,8 GB, mismos frames que el remux). Inglés nuevo (TrueHD) vs
      viejo (AC-3) +13,6..+13,9 ms en 3 puntos (pico ≥ 0,98); español AC-3 injertado y verificado (+14,0 ms, pico 1,000
      en 5), remux 2121. 49,5 → 23,6 GB. SRT latino (814) extraído del original como sidecar; el filtro lo corrigió
      ("reference piecewise", −0,20 → +0,35 s de deriva contra el SRT inglés del BD) y esa corrección es buena: el
      audio en 31/54 min pasa de −0,21/−0,30 s a −0,09/−0,11 s. Mismo video no implica subtítulo bien temporizado:
      el SRT viejo ya venía con deriva.

## Incidente del 2026-09-18: corte de luz

Apagón sin sincronizar hacia las 23:15 (arranque a las 23:23). Consecuencias
medidas:

- **hdd1 (`/dev/sdb2`, ext4 tras el puente USB JMicron) registró un error**:
  `ext4_validate_block_bitmap: bg 55193: bad block bitmap checksum`.
  `/sys/fs/ext4/sdb2/errors_count` = 1 y vive en el superblock, así que antes del
  corte era 0. **Se corrigió con e2fsck offline el 2026-09-19, sin pérdida de datos**:
  `errors_count` vuelve a 0. Guion y comparador antes/después en `~/fsck-prep/`
  (`RUNBOOK.md`, `fsck_snapshot.py`, `snap-after.tsv`).
- **Alcance**: `filefrag` sobre 4.385 ficheros (sin `nextcloud_data`, que son datos
  personales) da solo 4 con bloques en ese grupo: tres descargas pendientes de
  importar y una copia de `.recycle`. Ningún fichero procesado de la biblioteca.
- **Un import de Radarr quedó a medias**: Mrs. Doubtfire tenía en Movies una copia de
  9,03 de 16,5 GB con 8,4 MB de ceros al final. Los primeros 256 MB y los 17 MB previos
  a los ceros eran idénticos al origen (`cmp`), que estaba entero. Tras el reinicio
  Radarr reescaneó y adoptó la copia a medias como el fichero de la película.

Lecciones que valen para siempre:

- **Verificar un fichero recién escrito leyéndolo desde la caché no prueba que esté
  en el disco.** Tras un corte la caché ya no existe, así que una lectura posterior
  sí refleja lo que sobrevivió. `_delete_original` borraba el original justo tras esa
  verificación; ahora hace `fsync` de la salida antes (`7a9e4fd`, con test de orden).
- `ffprobe -read_intervals 99%+#400` significa "desde el **segundo** 99, 400
  paquetes", no "desde el 99 % del fichero". Para mirar el final: empezar en
  `duración - 30` (`{start}%+#2000`).
- Un aviso de "low on memory" del arnés no es un OOM del kernel: mirar
  `/proc/pressure/memory` y `available`, no `free`.

## Actualizar la biblioteca (WEB-DL y el suelo de tamaño)

El bitrate de `movies.bitrate` es el **total del contenedor**, audios incluidos,
así que sobreestima el vídeo. Medido el 2026-09-16 sobre 341 películas:

| grupo | qué es | n |
|---|---|---|
| A | 720p o menos | 10 |
| B | 1080p h264, media 2.3 Mbps | 107 |
| D | 2160p HEVC con HDR, media 6.9 Mbps | 114 |

A y B se lanzaron a actualizar (perfil 8 `1080p Upgrade`, de homelab). D espera
al cable: son ~2.3 TB y no caben.

**Radarr no mide bitrate.** Etiqueta por el nombre del release: cree que las 117
de A+B son `WEBDL-1080p` cuando son h264 a 2.3 Mbps. Funciona igualmente porque
`WEBDL-1080p` está por debajo del cutoff `Bluray-1080p`, no porque acierte.

**El suelo de tamaño era lo que faltaba.** `minSize` estaba a 0 en todas las
Quality Definitions, así que un YIFY de 1.5 GB entraba como `Bluray-1080p` de
pleno derecho — 4 de los primeros 10 grabs. Ahora 30 MB/min en 1080p (≈4 Mbps)
y 35 en 2160p. El 720p se dejó a 0 a propósito: ningún perfil admite esas
calidades, así que nunca se evalúa.

Para leer un grab, mirar el **historial**, no la cola: la cola muestra un
re-parseo del nombre interno del torrent (salía `HDTV-1080p` y `Unknown` en
releases grabeados como `Bluray-1080p`). La decisión se toma con la calidad del
indexador.

## Distinguir latino de castellano

Por orden de fuerza de la evidencia:

1. **El tag BCP-47** (`es-419` vs `es-ES`): el fichero lo dice. `_spanish_variant`
   lo lee primero.
2. **El nombre de la pista**: `SPANISH_MX_RE` / `SPANISH_ES_RE`. Cubre los 34
   nombres distintos que hay hoy en la biblioteca.
3. **Un par limpio**: un `es-419` explícito y UNA pista sin marcar, sin
   castellano ya nombrado y sin comentarios → la pista muda es la castellana
   (`_resolve_bare_spanish`). Solo un par: Sonic 2 tiene cuatro y la regla laxa
   etiquetaba mal sus comentarios.
4. **El texto**, cuando no queda metadata. Herramienta de un solo uso en el
   scratchpad, no en el código: es cara y solo hace falta para limpiar lo ya
   importado.

   Deciden los marcadores **estructurales**, porque son gramática y no elección
   de palabras: las formas de vosotros (`habéis`, `tenéis`, `sois`, `mirad`), el
   pronombre `os` (`os he dicho`), `coger`, y el leísmo (`le vi`). Un traductor
   español no los evita aunque escriba neutro; uno latino no los produce nunca.
   American Psycho dio **cero de los cuatro en 1325 líneas**, y eso zanjó el
   caso frente a dos `patatas` que parecían peninsulares.

   El **léxico solo corrobora**, nunca decide solo. Dos trampas medidas:
   `papa` casa con "el Papa" (22 veces en Angels & Demons, habría dado un
   latino falso con mucha confianza), y `piso` o `pasta` son palabras normales
   en las dos variantes. Los que sí valen, por tener palabra distinta a cada
   lado: `ustedes`/`vosotros`, `celular`/`móvil`, `computadora`/`ordenador`,
   `departamento`/`piso`, `rentar`/`alquilar`.

   Cuidado con los híbridos: "patatas a la francesa" es la construcción latina
   ("papas a la francesa") con el sustantivo cambiado. En España sería
   "patatas fritas".

El SDH sin etiquetar se reconoce igual, por contenido: acotaciones entre
corchetes (`[inhala profundo]`). En Club de Cuervos la pista de diálogo da 0% y
la SDH entre 10% y 28%, en los 25 episodios medidos.

## Credenciales

Todas 0600 y en `.gitignore`. **Ninguna se escribe en un mensaje.**
`.radarr-token` es la clave **global** de Radarr: filtrarla es "Radarr
comprometido". `.radarr-hook-secret` (usuario y secreto), `.jellyfin-token`,
`.env.systemd`.
