#!/usr/bin/env python3
"""Revisión de calidad de Mix: ficheros rotos o cortados, FLAC falsos (sacados de un MP3/AAC),
lossy de poca calidad y canciones con el volumen muy por debajo del resto de su carpeta.
Para cada una busca otra copia mejor (misma canción y duración) con la db de music-fuzzy
(biblioteca de moode y temp/auto-dietpi, donde acaba lo de qBittorrent) y en lo que la db
no indexa (Soulseek del PC y de pepecono, carpeta del móvil). Si no hay, propone los
torrents del disco en Orpheus (tabla orpheus_torrents) y enlaces para buscarla
(Orpheus, Nicotine+, spotyloader).
Incluye las canciones apuntadas desde el diálogo («Apuntar para buscar mejor versión»).

Solo lee y propone: no cambia nada. Escribe un informe HTML (con reproductores para
comparar el de Mix con el candidato) y un resumen por la salida estándar.

  revisar_calidad_mix.py                  # una pasada (la primera analiza toda Mix: ~45 min)
  revisar_calidad_mix.py --resumen        # para cron con tg_run: solo un resumen y las novedades

El informe queda en Mix/.mover_mix/revision_calidad.html: Syncthing lo lleva a las dos
copias de Mix (pepecono y el PC), y la lista de «buscar mejor versión» que escribe el
diálogo en el PC llega igual a pepecono.
Lo ya analizado queda en caché (~/.cache/mover_mix/calidad.sqlite): las pasadas siguientes
solo miden lo nuevo o cambiado.
"""
import argparse
import contextlib
import fcntl
import html
import json
import os
import re
import sqlite3
import statistics
import sys
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import calidad_audio as ca  # noqa: E402
import enlaces_busqueda as eb  # noqa: E402

AQUI = os.path.dirname(os.path.abspath(__file__))
MIX_POR_DEFECTO = next((p for p in ("/mnt/windows/Mix", "/mnt/NFS/moode/Mixxx") if os.path.isdir(p)), None)
# La db de music-fuzzy (tumtumpa) ya indexa la biblioteca de moode y temp/auto-dietpi (donde
# acaba lo que baja qBittorrent) con etiquetas y duración, y trae los torrents de Orpheus
MFUZZ_DBS = [os.environ.get("MFUZZ_DB", ""),
             os.path.expanduser("~/contenedores/tumtumpa/data/mfuzz-db/musica_local.sqlite"),  # pepecono
             os.path.expanduser("~/gits/pollo/music-fuzzy/db/sqlite/sync/musica_local.sqlite")]  # PC
# Lo que la db no indexa y se recorre a mano: Soulseek del PC (~/Música) y de pepecono, y el móvil
# (REVISION_EXTRA, separadas por «:», las cambia: lo usa el contenedor de mover_mix)
EXTRA_POR_DEFECTO = [p for p in (os.environ["REVISION_EXTRA"].split(":") if os.environ.get("REVISION_EXTRA") else
                                 (os.path.expanduser("~/Música"), "/mnt/NFS/moode/android",
                                  "/mnt/NFS/moode/temp/soulseek")) if p and os.path.isdir(p)]
SIN_DB = [p for p in ("/mnt/NFS/moode/temp",) if os.path.isdir(p)]  # si no hay db
ESTADO = os.path.expanduser("~/.cache/mover_mix/revision_calidad.json")


def carpeta_compartida(mix):
    return os.path.join(mix, ".mover_mix")


VOLUMEN_BAJO_LU = 7.0     # por debajo de la mediana de su carpeta (con 6 salían 134 de 2.700, muchas masters viejos)
MIN_CARPETA = 6           # canciones con volumen medido para fiarse de la mediana
MISMA_DURACION = 10       # s: más diferencia es otro edit, no otra copia de la misma


# ── utilidades ────────────────────────────────────────────────────────────────

def norm(s):
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c)).casefold()
    return ' '.join(re.sub(r'[^\w]+', ' ', s).split())


def titulo_base(t):
    """Título sin «(Remastered 2011)», «- 2009 Remaster» ni «[Bonus]»: para comparar."""
    t = re.sub(r'\s*[\(\[][^\)\]]*(remaster|bonus|version|edit\b|mono|stereo)[^\)\]]*[\)\]]', '', t or '', flags=re.I)
    t = re.sub(r'\s+-\s+.*remaster.*$', '', t, flags=re.I)
    return norm(t)


def artistas(a):
    return {norm(x) for x in re.split(r',|&|\bfeat\.?|\bft\.?|\bwith\b|\bvs\.?|;|/', a or '', flags=re.I) if norm(x)}


def etiquetas(path):
    return ca.etiquetas(path)


def ficheros(raiz):
    for root, dirs, files in os.walk(raiz):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for f in files:
            if f.lower().endswith(ca.AUDIO_EXTS) and not f.startswith('.'):
                yield os.path.join(root, f)


def env(clave):
    if os.environ.get(clave):
        return os.environ[clave]
    # El .env de esta carpeta (PC) o el del servicio, en la raíz del repo (pepecono)
    for f in (os.path.join(AQUI, '.env'),
              os.path.join(os.path.dirname(AQUI), '.env')):
        try:
            # .env en claro o, si ya no está, su .encrypted.env (sops)
            from sopsdotenv import leer_env
            v = leer_env(f).get(clave, '').strip()
            if v:
                return v
        except Exception:
            pass
    return ''


def buscar_biblioteca(artist, title, length):
    """Copias en la biblioteca de moode según Navidrome (servicio mover_mix de pepecono)."""
    url, token = env('MOVER_MIX_URL') or 'http://192.168.1.133:8786', env('MOVER_MIX_TOKEN')
    if not token:
        return []
    import requests
    try:
        r = requests.get(f"{url.rstrip('/')}/api/lookup", headers={'X-Token': token}, timeout=30,
                         params={'artist': artist, 'title': title, **({'length': length} if length else {})})
        r.raise_for_status()
        return [p for p in r.json().get('biblioteca', []) if os.path.isfile(p)]
    except Exception as e:
        print(f"  (sin consulta a Navidrome: {e})", file=sys.stderr)
        return []


# ── revisión ──────────────────────────────────────────────────────────────────

def analizar_todo(paths, workers, etiqueta):
    out, hechos, t0 = {}, 0, time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(ca.analizar, p): p for p in paths}
        for f in as_completed(futs):
            p = futs[f]
            try:
                out[p] = f.result()
            except Exception as e:
                out[p] = {'path': p, 'problemas': [('error', f"no se pudo analizar: {e}")]}
            hechos += 1
            if sys.stderr.isatty() and (hechos % 50 == 0 or hechos == len(paths)):
                print(f"\r  {etiqueta}: {hechos}/{len(paths)} ({time.time() - t0:.0f} s)", end='', file=sys.stderr)
    if sys.stderr.isatty() and paths:
        print(file=sys.stderr)
    return out


def volumen_bajo(datos, mix):
    """{path: texto} de las que suenan muy por debajo de la mediana de su carpeta."""
    por_carpeta = {}
    for p, d in datos.items():
        v = ca.volumen(d)
        if v is not None and not any(t in ('error', 'cortada') for t, _ in d.get('problemas', [])):
            por_carpeta.setdefault(os.path.dirname(p), []).append((p, v))
    out = {}
    for carpeta, vals in por_carpeta.items():
        if len(vals) < MIN_CARPETA:
            continue
        med = statistics.median(v for _, v in vals)
        for p, v in vals:
            if v <= med - VOLUMEN_BAJO_LU:
                out[p] = (f"volumen bajo: {v:+.1f} LUFS en las partes fuertes, {med - v:.1f} LU por debajo de "
                          f"la mediana de {os.path.relpath(carpeta, mix)} ({med:+.1f})")
    return out


def abrir_db(ruta=None):
    """La db indicada o, si no, la más reciente de las que haya (en el PC hay copias viejas)."""
    existentes = [p for p in ([ruta] if ruta else MFUZZ_DBS) if p and os.path.isfile(p)]
    for p in sorted(existentes, key=os.path.getmtime, reverse=True):
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
            con.row_factory = sqlite3.Row
            return con, p
    return None, None


def indice(db, extra, mix):
    """[(path, artistas, título base, duración, álbum)] de todo lo que puede ser otra copia:
    la tabla songs de la db (sin leer nada por NFS) y lo que se recorre a mano."""
    idx = []
    if db is not None:
        for r in db.execute("SELECT file_path, artist, album_artist, title, duration, album FROM songs"):
            p = r['file_path'] or ''
            if p and not p.startswith(mix + '/'):
                idx.append((p, artistas(r['artist']) | artistas(r['album_artist']), titulo_base(r['title']),
                            r['duration'], r['album'] or ''))
    for raiz in extra:
        for p in ficheros(raiz):
            t = etiquetas(p)
            artist, title = t.get('artist', ''), t.get('title', '')
            if not title:
                stem = re.sub(r'^\d+\s*[-.]\s*', '', os.path.splitext(os.path.basename(p))[0])
                artist, _, title = stem.rpartition(' - ') if ' - ' in stem else ('', '', stem)
            if not artist:
                artist = os.path.basename(os.path.dirname(p)).split(' - ')[0]
            idx.append((p, artistas(artist), titulo_base(title), None, t.get('album', '')))
    return idx


def album_de(path, tags):
    """Álbum por etiquetas o del nombre de Mix «Artista - Título (2022-12-02 Álbum) [Sello]»."""
    if tags.get('album'):
        return tags['album']
    m = re.search(r'\((?:\d{4}(?:-\d\d){0,2}\s+)?([^()]*)\)(?:\s*\[[^\]]*\])?$',
                  os.path.splitext(os.path.basename(path))[0])
    return m.group(1).strip() if m else ''


def torrents_orpheus(db, artist, album):
    """Torrents de Orpheus del disco (tabla orpheus_torrents de la db): FLAC primero, luego seeders."""
    if db is None or not (artist and album):
        return []
    arts, alb = artistas(artist), norm(album)
    out = []
    for a in arts:
        for r in db.execute("SELECT * FROM orpheus_torrents WHERE artist_name = ? COLLATE NOCASE", (a,)):
            n = norm(r['album_name'])
            if n and (n == alb or (len(n) > 3 and (n in alb or alb in n))):
                out.append(dict(r))
    if not out:  # la db guarda el nombre tal cual: probar sin normalizar
        for r in db.execute("SELECT * FROM orpheus_torrents WHERE artist_name = ? COLLATE NOCASE", (artist,)):
            if norm(r['album_name']) == alb:
                out.append(dict(r))
    out.sort(key=lambda r: (r.get('format') != 'FLAC', r.get('encoding') != '24bit Lossless',
                            -(r.get('seeders') or 0)))
    vistos, res = set(), []
    for r in out:
        if r['torrent_id'] in vistos:
            continue
        vistos.add(r['torrent_id'])
        url = r.get('post_url') or f"https://orpheus.network/torrents.php?id={r.get('group_id')}"
        res.append({'url': f"{url}&torrentid={r['torrent_id']}",
                    'texto': f"{r['album_name']} ({r.get('year') or '?'}) · {r.get('media') or ''} "
                             f"{r.get('format') or ''} {r.get('encoding') or ''} · {r.get('seeders') or 0} seeders"})
    return res[:4]


def error_airsonic(path):
    """Ruta original que pedía una descarga fallida de Airsonic guardada como canción (un
    JSON «subsonic-response» con extensión de audio), o None."""
    try:
        if os.path.getsize(path) > 4096:
            return None
        data = json.load(open(path, encoding='utf-8', errors='replace'))
        msg = data['subsonic-response']['error']['message']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return msg if msg.lower().endswith(ca.AUDIO_EXTS) else None


def ruta_moode(ruta_airsonic):
    """/music/temp/... de Airsonic -> /mnt/NFS/moode/temp/... (o la biblioteca) si existe."""
    rel = ruta_airsonic.split('/music/', 1)[-1]
    for base in ("/mnt/NFS/moode", "/mnt/NFS/moode/moode"):
        p = os.path.join(base, rel)
        if os.path.isfile(p):
            return p
    return None


def candidatos(path, d, idx, usar_navidrome):
    t = etiquetas(path)
    artist, title = t.get('artist', ''), t.get('title', '')
    original = error_airsonic(path)
    if original:
        carpeta = os.path.basename(os.path.dirname(original))
        artist = carpeta.split(' - ')[0]
        title = re.sub(r'^\d+\s*[-.]\s*', '', os.path.splitext(os.path.basename(original))[0])
    if not title:
        stem = os.path.splitext(os.path.basename(path))[0]
        artist, _, rest = stem.partition(' - ')
        title = re.sub(r'\s*\(\d{4}.*$', '', rest)
    arts, tit = artistas(artist), titulo_base(title)
    dur = d.get('duracion')
    found = []
    if tit:
        # La duración de la db descarta otros edits sin decodificar nada
        found += [p for p, a, tt, cd, _ in idx if tt == tit and (a & arts or not a)
                  and not (dur and cd and abs(dur - cd) > MISMA_DURACION)]
    if usar_navidrome and artist and title:
        found += buscar_biblioteca(artist, title, None)
    if original and ruta_moode(original):
        found.insert(0, ruta_moode(original))
    seen, out = set(), []
    for p in found:
        rp = os.path.realpath(p)
        if rp not in seen and rp != os.path.realpath(path) and os.path.isfile(p):
            seen.add(rp)
            out.append(p)
    return artist, title, album_de(path, t), out


def que_revisar(mix, datos):
    """{path: motivos}: problemas del fichero, volumen bajo y lo apuntado desde el diálogo."""
    bajos = volumen_bajo(datos, mix)
    revisar = {}
    for p, d in datos.items():
        motivos = [txt for _, txt in d.get('problemas', [])]
        original = error_airsonic(p) if motivos else None
        if original:
            motivos = [f"no es audio: es un error de Airsonic al descargar «{original}»"]
        if p in bajos:
            motivos.append(bajos[p])
        if motivos:
            revisar[p] = motivos
    try:
        apuntadas = json.load(open(os.path.join(carpeta_compartida(mix), "buscar_mejor_version.json")))
    except (OSError, ValueError):
        apuntadas = []
    for a in apuntadas:
        p = os.path.join(mix, a['mix']) if a.get('mix') else (a.get('path') or '')
        if p and os.path.isfile(p):
            revisar.setdefault(p, []).extend(f"apuntada el {a.get('fecha', '?')}: {m}" for m in a.get('motivos', []))
    return revisar


def fila(p, d, motivos, mix, idx, db, usar_navidrome, workers):
    """Una canción a revisar: sus datos, las copias mejores y, si no hay, dónde buscarla."""
    artist, title, album, cands = candidatos(p, d, idx, usar_navidrome)
    cands_d = analizar_todo(cands, workers, "candidatos") if cands else {}
    propuestas = []
    for c, cd in cands_d.items():
        if cd.get('md5') and cd.get('md5') == d.get('md5'):
            continue  # la misma grabación: no arregla nada
        if d.get('duracion') and cd.get('duracion') and abs(d['duracion'] - cd['duracion']) > MISMA_DURACION:
            continue
        if ca.mejor(cd, d):
            propuestas.append(cd)
    propuestas.sort(key=lambda x: (len(x.get('problemas', [])), -(ca.volumen(x) or -99)))
    return {'path': p, 'rel': os.path.relpath(p, mix), 'artist': artist, 'title': title,
            'motivos': motivos, 'datos': d, 'propuestas': propuestas,
            'buscar': {'orpheus': eb.url_orpheus(artist, title), 'texto': eb.texto(artist, title),
                       'torrents': [] if propuestas else torrents_orpheus(db, artist, album),
                       'spotify': None if propuestas else eb.url_spotify(artist, title, d.get('duracion'))}}


def fichero_datos(mix):
    return os.path.join(carpeta_compartida(mix), "revision_calidad.json")


def leer_datos(mix):
    try:
        return json.load(open(fichero_datos(mix)))
    except (OSError, ValueError):
        return None


def _guardar_json(ruta, datos):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    tmp = f"{ruta}.tmp"
    with open(tmp, 'w') as fh:
        json.dump(datos, fh, ensure_ascii=False)
    os.replace(tmp, ruta)


@contextlib.contextmanager
def bloqueo():
    """Una sola revisión a la vez (cron de pepecono y la web comparten caché y resultados)."""
    ruta = os.path.join(os.path.dirname(ca.CACHE), "revision.lock")
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, 'w') as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def actualizar(mix, modo="todo", solo=(), db_ruta=None, extra=None, workers=2, usar_navidrome=True,
               informe=None, log=print):
    """Rehace la revisión y la guarda (JSON para la web e informe HTML estático en Mix).
    modo «todo»: busca copias para todas; «nuevas»: solo para las que no estaban o han
    cambiado de motivos, el resto se copia de la pasada anterior. `solo`: rutas que se
    rehacen siempre (p. ej. la canción recién sustituida). Devuelve los datos guardados."""
    mix = mix.rstrip('/')
    with bloqueo():
        log(f"Mix: {mix}")
        paths = list(ficheros(mix))
        datos = analizar_todo(paths, workers, "Mix")
        revisar = que_revisar(mix, datos)
        previo = leer_datos(mix) if modo != "todo" else None
        previas = {f['path']: f for f in (previo or {}).get('filas', [])}
        solo = set(solo)
        db, db_ruta = abrir_db(db_ruta)
        if extra is None:
            extra = EXTRA_POR_DEFECTO + ([] if db else SIN_DB)
        rehacer = [p for p in revisar if modo == "todo" or p in solo or p not in previas
                   or previas[p].get('motivos') != revisar[p]]
        log(f"{len(paths)} ficheros en Mix · {len(revisar)} para revisar · {len(rehacer)} buscando otras copias en "
            f"{'la db ' + db_ruta if db else 'Navidrome'}" + (f" y en {', '.join(extra)}" if extra and rehacer else ""))
        idx = indice(db, extra, mix) if rehacer else []
        filas = []
        for p in sorted(revisar, key=str.casefold):
            if p in rehacer:
                d = datos.get(p) or ca.analizar(p)
                filas.append(fila(p, d, revisar[p], mix, idx, db, db is None and usar_navidrome, workers))
            else:
                f = previas[p]
                # las propuestas que ya no existen (sustituidas, borradas) se quitan
                f['propuestas'] = [c for c in f['propuestas'] if os.path.isfile(c['path'])]
                f['datos'] = datos.get(p) or f['datos']
                filas.append(f)
        res = {'fecha': time.strftime('%Y-%m-%d %H:%M'), 'mix': mix, 'total': len(paths), 'modo': modo,
               'filas': filas}
        _guardar_json(fichero_datos(mix), res)
        informe = informe or os.path.join(carpeta_compartida(mix), "revision_calidad.html")
        with open(informe, 'w') as fh:
            fh.write(pagina(res, base=os.path.dirname(informe)))
        return res


# ── informe ───────────────────────────────────────────────────────────────────

def enlace_sustituir(mix_rel, path):
    """Lo abre sustituir_mix.py en el PC (manejador de movermix://), que pide confirmación."""
    return "movermix://sustituir?" + urllib.parse.urlencode({'mix': mix_rel, 'path': path})


def pagina(res, base=None, web=False):
    """HTML de la revisión. Estático (fichero en Mix, se abre en el PC): audio por ruta y
    «Sustituir» con movermix://. Web (mover_mix en pepecono): audio servido por la web y
    botones que llaman a su API."""
    mix, total, filas = res['mix'], res['total'], res['filas']

    def _audio(path):
        if web:
            src = 'audio?' + urllib.parse.urlencode({'p': path})
        elif path.startswith(mix + '/'):
            # lo de Mix con ruta relativa (vale en las dos copias); lo demás, absoluto (NFS)
            src = urllib.parse.quote(os.path.relpath(path, base))
        else:
            src = 'file://' + urllib.parse.quote(path)
        return f"<audio controls preload='none' src='{html.escape(src)}'></audio>"

    def _sustituir(rel, path):
        titulo = "La cambia en Mix por esta copia (misma carpeta y comentario); pide confirmación"
        if web:
            return (f" <button class='sust' data-mix='{html.escape(rel)}' data-path='{html.escape(path)}' "
                    f"title='{titulo}'>Sustituir</button>")
        return f" <a class='sust' href='{html.escape(enlace_sustituir(rel, path))}' title='{titulo}'>Sustituir</a>"

    con = [f for f in filas if f['propuestas']]
    solo_vol = lambda f: all(m.startswith('volumen bajo') for m in f['motivos'])
    sin = [f for f in filas if not f['propuestas'] and not solo_vol(f)]
    vol = [f for f in filas if not f['propuestas'] and solo_vol(f)]

    def bloque(f):
        d = f['datos']
        h = [f"<div class='f' data-rel='{html.escape(f['rel'])}'><div class='n'>{html.escape(f['rel'])}</div>",
             f"<div class='r'>{_audio(f['path'])} <span>{html.escape(ca.resumen(d))}</span></div>",
             "<ul>" + "".join(f"<li>{html.escape(m)}</li>" for m in f['motivos']) + "</ul>"]
        for c in f['propuestas'][:3]:
            dv = (ca.volumen(c) or 0) - (ca.volumen(d) or 0)
            h.append(f"<div class='c'>→ <code>{html.escape(c['path'])}</code><br>{_audio(c['path'])} "
                     f"<span>{html.escape(ca.resumen(c))} · {dv:+.1f} LU</span>"
                     + "".join(f" <b class='p'>{html.escape(t)}</b>" for _, t in c.get('problemas', []))
                     + _sustituir(f['rel'], c['path']) + "</div>")
        if not f['propuestas']:
            b = f['buscar']
            txt = html.escape(b['texto'])
            copiar = lambda v, etiqueta: (f"<a href='#' onclick=\"navigator.clipboard.writeText("
                                          f"{html.escape(json.dumps(v))});return false\">{etiqueta}</a>")
            spot = (f" · {copiar(b['spotify'], 'copiar enlace de Spotify')} y pegar en "
                    f"<a href='https://spotyloader.com/'>spotyloader</a>") if b.get('spotify') else ""
            h.append(f"<div class='s'>Buscar: <a href='{html.escape(b['orpheus'])}'>Orpheus</a> · "
                     f"{copiar(b['texto'], f'copiar «{txt}»')} (Nicotine+){spot}</div>")
            if b.get('torrents'):
                h.append("<div class='s'>En Orpheus (db): " + " · ".join(
                    f"<a href='{html.escape(t['url'])}'>{html.escape(t['texto'])}</a>" for t in b['torrents']) + "</div>")
        h.append("</div>")
        return "".join(h)

    doc = f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><title>Revisión de calidad de Mix</title>
<style>
body{{background:#1a1b26;color:#c0caf5;font:14px/1.45 system-ui,sans-serif;margin:24px;max-width:1200px}}
h1{{color:#7aa2f7}} h2{{color:#e0af68;margin-top:32px}} a{{color:#7dcfff}}
.sust{{background:#9ece6a;color:#1a1b26;border:0;border-radius:5px;padding:2px 10px;margin-left:8px;text-decoration:none;font:600 13px system-ui;cursor:pointer}} .sust:hover{{background:#b9f27c}}
.sust:disabled{{background:#565f89;cursor:wait}} .f.hecha{{opacity:.45}} .ok{{color:#9ece6a}} .mal{{color:#f7768e}}
.barra{{position:sticky;top:0;background:#1a1b26;padding:8px 0;z-index:2;display:flex;gap:10px;align-items:center}}
.barra button{{background:#7aa2f7;color:#1a1b26;border:0;border-radius:5px;padding:5px 12px;font:600 13px system-ui;cursor:pointer}}
.barra button:disabled{{background:#565f89;cursor:wait}} #estado{{color:#a9b1d6}}
.f{{background:#24283b;border-radius:8px;padding:10px 14px;margin:10px 0}}
.n{{color:#bb9af7;font-family:monospace}} .r,.c{{margin:4px 0}} .c{{color:#9ece6a}}
audio{{height:28px;vertical-align:middle}} ul{{margin:4px 0;color:#ff9e64}} .p{{color:#f7768e}}
.s{{color:#a9b1d6}} code{{color:#9ece6a}}
</style></head><body>
<h1>Revisión de calidad de Mix</h1>
{BARRA if web else ''}
<p>{html.escape(res.get('fecha', ''))} · {html.escape(mix)} · {total} ficheros · {len(filas)} para revisar ·
{len(con)} con otra copia mejor encontrada.{'' if web else ' Solo es una propuesta: no se ha cambiado nada.'}</p>
<h2>Con otra copia mejor ({len(con)})</h2>{''.join(bloque(f) for f in con) or '<p>Ninguna.</p>'}
<h2>Sin otra copia: buscarla ({len(sin)})</h2>{''.join(bloque(f) for f in sin) or '<p>Ninguna.</p>'}
<details><summary><h2 style="display:inline">Solo volumen bajo, sin otra copia ({len(vol)})</h2></summary>
<p>Suenan más de {VOLUMEN_BAJO_LU:g} LU por debajo de la mediana de su carpeta. Muchas son masters antiguos
y está bien así; escúchalas por si alguna merece buscar otra edición.</p>
{''.join(bloque(f) for f in vol) or '<p>Ninguna.</p>'}</details>
{SCRIPT if web else ''}</body></html>"""
    return doc


BARRA = """<div class="barra">
<button id="nuevas" title="Analiza las canciones nuevas de Mix y busca copias solo para lo que ha cambiado">Actualizar</button>
<button id="todo" title="Vuelve a buscar otra copia para todas las canciones con problemas">Actualizar todo</button>
<span id="estado"></span></div>"""

SCRIPT = """<script>
const estado = document.getElementById('estado');
const botones = () => document.querySelectorAll('button');
async function api(url, opts) {
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || r.statusText);
  return j;
}
async function esperar(job, cada) {
  for (;;) {
    const st = await api('jobs/' + job);
    if (cada) cada(st);
    if (st.state === 'done' || st.state === 'error') return st;
    await new Promise(r => setTimeout(r, 1500));
  }
}
async function actualizar(modo) {
  botones().forEach(b => b.disabled = true);
  estado.textContent = modo === 'todo' ? 'Buscando copias para todas…' : 'Buscando canciones nuevas…';
  try {
    const {job} = await api('actualizar?modo=' + modo, {method: 'POST'});
    const st = await esperar(job, s => { if (s.log && s.log.length) estado.textContent = s.log[s.log.length - 1]; });
    if (st.state !== 'done') throw new Error(st.error);
    location.reload();
  } catch (e) {
    estado.innerHTML = '<span class="mal">No se pudo actualizar: ' + e.message + '</span>';
    botones().forEach(b => b.disabled = false);
  }
}
document.getElementById('nuevas').onclick = () => actualizar('nuevas');
document.getElementById('todo').onclick = () => actualizar('todo');
document.querySelectorAll('.sust').forEach(b => b.onclick = async () => {
  if (!confirm('¿Cambiar en Mix\n\n' + b.dataset.mix + '\n\npor esta copia?\n\n' + b.dataset.path +
               '\n\nQueda en la misma carpeta, con el mismo comentario; la vieja se borra solo si todo sale bien.')) return;
  const caja = b.closest('.f');
  const msg = document.createElement('div');
  caja.appendChild(msg);
  caja.querySelectorAll('.sust').forEach(x => x.disabled = true);
  msg.textContent = 'Sustituyendo…';
  try {
    const {job} = await api('sustituir', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                          body: JSON.stringify({mix: b.dataset.mix, path: b.dataset.path})});
    const st = await esperar(job);
    if (st.state !== 'done') throw new Error(st.error);
    caja.classList.add('hecha');
    msg.className = 'ok';
    msg.textContent = '✓ ' + (st.messages || []).filter(m => m && !m.includes('/')).join(' · ') +
                      ' — revisada de nuevo; recarga para ver cómo queda';
  } catch (e) {
    msg.className = 'mal';
    msg.textContent = 'No se pudo: ' + e.message;
    caja.querySelectorAll('.sust').forEach(x => x.disabled = false);
  }
});
</script>"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--mix', default=MIX_POR_DEFECTO, help="carpeta Mix (por defecto la de esta máquina)")
    ap.add_argument('--db', help="db de music-fuzzy (por defecto la de esta máquina)")
    ap.add_argument('--extra', nargs='*', help="carpetas que la db no indexa y se recorren a mano "
                                               "(por defecto ~/Música, /mnt/NFS/moode/android y temp/soulseek)")
    ap.add_argument('--workers', type=int, default=max(2, (os.cpu_count() or 4) - 2))
    ap.add_argument('--informe', help="por defecto Mix/.mover_mix/revision_calidad.html")
    ap.add_argument('--sin-navidrome', action='store_true', help="sin db, no consultar Navidrome")
    ap.add_argument('--resumen', action='store_true',
                    help="para cron: solo el resumen y las novedades (sin el detalle, que está en el informe)")
    args = ap.parse_args()
    if not args.mix or not os.path.isdir(args.mix):
        sys.exit("No encuentro Mix: usa --mix")
    args.mix = args.mix.rstrip('/')

    res = actualizar(args.mix, "todo", db_ruta=args.db, extra=args.extra, workers=args.workers,
                     usar_navidrome=not args.sin_navidrome, informe=args.informe)
    filas = res['filas']
    con = sum(1 for f in filas if f['propuestas'])
    # Novedades respecto a la pasada anterior
    try:
        antes = set(json.load(open(ESTADO)))
    except (OSError, ValueError):
        antes = set()
    ahora = {f['rel'] for f in filas}
    os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
    with open(ESTADO, 'w') as fh:
        json.dump(sorted(ahora), fh)
    nuevas = [f for f in filas if f['rel'] not in antes]

    rel_informe = os.path.relpath(args.informe or os.path.join(carpeta_compartida(args.mix), 'revision_calidad.html'), args.mix)
    print(f"\n{len(filas)} para revisar, {con} con otra copia mejor, {len(nuevas)} nuevas desde la última "
          f"pasada. Informe en Mix: {rel_informe}")
    # En --resumen (cron con tg_run) no se imprimen los motivos: «errores al decodificar»
    # haría que tg_run lo tomara por un fallo del propio script
    for f in (nuevas if args.resumen else filas):
        marca = "✓" if f['propuestas'] else "?"
        print(f" {marca} {f['rel']}")
        if args.resumen:
            continue
        for m in f['motivos']:
            print(f"      {m}")
        for c in f['propuestas'][:1]:
            print(f"      → {c['path']}")


if __name__ == '__main__':
    main()
