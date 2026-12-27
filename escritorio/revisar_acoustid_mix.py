#!/usr/bin/env python3
"""Revisión de etiquetas de Mix con AcoustID: saca la huella de cada canción (fpcalc),
pregunta a AcoustID qué grabación es y la compara con el artista y el título de las
etiquetas. Avisa de las que no cuadran.

Para cada canción sospechosa dice también de dónde viene el error:
  - desde cuándo está en Mix (creación del archivo o alta en Mixxx, la menor; antes del
    2026-05-08 no hay registro: ese día se copió Mix entera);
  - el original de la biblioteca (Navidrome: /music, /temp) con el mismo audio, buscado con
    sus etiquetas y con lo que dice AcoustID. Si el original está bien etiquetado, el fallo
    se metió al copiarlo a Mix o después; si tiene las mismas etiquetas malas, viene de él.

Solo lee: no cambia nada.

  revisar_acoustid_mix.py                  # toda Mix (la primera vez ~30 min; luego, solo lo nuevo)
  revisar_acoustid_mix.py --carpeta Electro
  revisar_acoustid_mix.py --archivo "/ruta/a/cancion.flac"
  revisar_acoustid_mix.py --todas          # también las que cuadran

Necesita ACOUSTID_API_KEY (clave de aplicación de https://acoustid.org/new-application)
en el .env de esta carpeta (o en el entorno).
Caché en ~/.cache/mover_mix/acoustid.sqlite: lo ya consultado no se repite salvo que el
archivo cambie. Informe en Mix/.mover_mix/revision_acoustid.txt.
"""
import argparse
import datetime
import difflib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata

import mutagen
import requests

AQUI = os.path.dirname(os.path.abspath(__file__))
try:
    from sopsdotenv import cargar_env
    cargar_env(os.path.join(AQUI, ".env"))
except ImportError:
    pass

MIX_POR_DEFECTO = next((p for p in ("/mnt/windows/Mix", "/mnt/NFS/moode/Mixxx") if os.path.isdir(p)), None)
NAVIDROME_DB = os.environ.get("NAVIDROME_DB",
                              os.path.expanduser("~/contenedores/musica/navidrome/data/navidrome.db"))
# Rutas de las bibliotecas de Navidrome en esta máquina
RAICES = json.loads(os.environ.get("ACOUSTID_RAICES", "null") or "null") or {
    "/music": "/mnt/NFS/moode/moode", "/temp": "/mnt/NFS/moode/temp", "/mixxx": "/mnt/NFS/moode/Mixxx"}
CACHE = os.path.expanduser("~/.cache/mover_mix/acoustid.sqlite")
EXTS = ('.mp3', '.flac', '.m4a', '.ogg', '.opus', '.wav', '.aiff', '.aif', '.wma', '.mp4', '.aac')
API = "https://api.acoustid.org/v2/lookup"
SCORE_MIN = 0.5          # por debajo, AcoustID no está seguro: no se juzga
INTERVALO = 0.35         # AcoustID pide como mucho 3 consultas por segundo


# ---------- normalización y comparación ----------

def norm(s):
    s = unicodedata.normalize('NFKD', (s or '').casefold())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = s.replace('&', ' and ')
    s = re.sub(r'\b(the|feat|ft|featuring|and|y|vs)\b', ' ', s)
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


def titulo_base(s):
    """Sin lo que va entre paréntesis/corchetes ni « - Remix…»: para comparar el núcleo."""
    s = re.sub(r'[\(\[][^\)\]]*[\)\]]', ' ', s or '')
    s = re.split(r'\s+-\s+', s)[0]
    return norm(s)


def parecido(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def titulo_cuadra(tag, rec):
    return max(parecido(tag, rec), parecido(titulo_base(tag), titulo_base(rec))) >= 0.8


def artistas(s):
    partes = re.split(r'\s*(?:,|;|/|&|\+|\bfeat\.?|\bft\.?|\bfeaturing\b|\bvs\.?|\bx\b|\band\b|\bwith\b)\s*',
                      s or '', flags=re.I)
    return {norm(p) for p in partes if norm(p)}


def artista_cuadra(tag, rec):
    a, b = artistas(tag), artistas(rec)
    if not a or not b:
        return False
    if a & b:
        return True
    return any(parecido(x, y) >= 0.85 for x in a for y in b) or parecido(tag, rec) >= 0.85


# ---------- etiquetas, huella, AcoustID ----------

def etiquetas(path):
    t = {}
    try:
        audio = mutagen.File(path, easy=True)
        tags = (audio.tags if audio else None) or {}
        for k in ('artist', 'albumartist', 'title', 'album', 'musicbrainz_trackid'):
            v = tags.get(k)
            if v:
                t[k] = str(v[0] if isinstance(v, list) else v).strip()
    except Exception as e:
        t['error'] = str(e)
    return t


def huella(path):
    r = subprocess.run(['fpcalc', '-json', '-length', '120', path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or 'fpcalc falló').strip().splitlines()[-1])
    d = json.loads(r.stdout)
    return int(d['duration']), d['fingerprint']


_ultima = 0.0


def consultar(clave, dur, fp):
    global _ultima
    for intento in range(5):
        espera = INTERVALO - (time.monotonic() - _ultima)
        if espera > 0:
            time.sleep(espera)
        _ultima = time.monotonic()
        try:
            r = requests.post(API, data={'client': clave, 'duration': dur, 'fingerprint': fp,
                                         'meta': 'recordings releasegroups', 'format': 'json'}, timeout=30)
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            time.sleep(2 ** intento)
            ultimo = str(e)
            continue
        if d.get('status') == 'ok':
            return d.get('results', [])
        err = d.get('error', {})
        if err.get('code') in (4, 5):   # clave de aplicación no válida
            sys.exit(f"AcoustID rechaza la clave: {err.get('message')}")
        ultimo = err.get('message', r.text[:200])
        time.sleep(2 ** intento)
    raise RuntimeError(f"AcoustID: {ultimo}")


def grabaciones(results):
    """[(score, mbid, artista, título)] de los resultados con datos, de más a menos seguro."""
    out = []
    for res in results:
        for rec in res.get('recordings') or []:
            if not rec.get('title'):
                continue
            art = ''.join(a.get('name', '') + a.get('joinphrase', '') for a in rec.get('artists') or [])
            out.append((res.get('score', 0), rec.get('id'), art, rec['title']))
    return sorted(out, key=lambda x: -x[0])


def juzgar(tags, recs):
    """(estado, detalle). estados: ok, mal, artista, titulo, desconocida."""
    fiables = [r for r in recs if r[0] >= SCORE_MIN]
    if not fiables:
        return 'desconocida', 'AcoustID no la conoce' if not recs else 'AcoustID no está seguro'
    mbid = tags.get('musicbrainz_trackid')
    if mbid and any(r[1] == mbid for r in fiables):
        return 'ok', ''
    art = tags.get('artist') or tags.get('albumartist') or ''
    tit = tags.get('title') or ''
    art_ok = tit_ok = False
    for _, _, ra, rt in fiables:
        a = artista_cuadra(art, ra) or artista_cuadra(tags.get('albumartist', ''), ra)
        t = titulo_cuadra(tit, rt)
        if a and t:
            return 'ok', ''
        art_ok |= a
        tit_ok |= t
    # Lo que dice AcoustID (las 3 más seguras, sin repetir)
    vistos, dice = set(), []
    for s, _, ra, rt in fiables:
        k = (norm(ra), norm(rt))
        if k not in vistos:
            vistos.add(k)
            dice.append(f"{ra} - {rt} ({s:.0%})")
        if len(dice) == 3:
            break
    estado = 'titulo' if art_ok else 'artista' if tit_ok else 'mal'
    return estado, "; ".join(dice)


# ---------- caché ----------

def abrir_cache():
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    con = sqlite3.connect(CACHE)
    con.execute("""CREATE TABLE IF NOT EXISTS huellas (path TEXT PRIMARY KEY, mtime REAL, size INTEGER,
                   duration INTEGER, fingerprint TEXT, results TEXT, consultado REAL)""")
    return con


def de_cache(con, path, st):
    row = con.execute("SELECT mtime, size, duration, fingerprint, results FROM huellas WHERE path = ?",
                      (path,)).fetchone()
    if row and abs(row[0] - st.st_mtime) < 1 and row[1] == st.st_size:
        return row[2], row[3], (json.loads(row[4]) if row[4] is not None else None)
    return None


def guardar(con, path, st, dur, fp, results):
    con.execute("INSERT OR REPLACE INTO huellas VALUES (?,?,?,?,?,?,?)",
                (path, st.st_mtime, st.st_size, dur, fp,
                 json.dumps(results) if results is not None else None, time.time()))
    con.commit()


# ---------- origen del error ----------

MIXXX_DB = os.environ.get("MIXXX_DB", os.path.expanduser("~/.mixxx/mixxxdb.sqlite"))
# Lo más antiguo que se puede fechar: la biblioteca de Mixxx y las copias de Mix empiezan aquí
FECHA_SUELO = datetime.date(2026, 5, 8)
MIX_RUTAS = ("/mnt/NFS/moode/Mixxx", "/mnt/windows/Mix")


def fecha_llegada(path):
    """Primera fecha conocida del archivo en Mix: creación en disco o alta en Mixxx, la menor."""
    fechas = []
    try:
        r = subprocess.run(['stat', '-c', '%W', path], capture_output=True, text=True, timeout=10)
        w = int(r.stdout.strip() or 0)
        if w:
            fechas.append(datetime.date.fromtimestamp(w))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    if os.path.exists(MIXXX_DB):
        rel = next((os.path.relpath(path, m) for m in MIX_RUTAS if path.startswith(m + "/")), None)
        if rel:
            try:
                con = sqlite3.connect(f"file:{MIXXX_DB}?mode=ro", uri=True)
                row = con.execute("""SELECT min(l.datetime_added) FROM library l
                                     JOIN track_locations tl ON tl.id = l.location
                                     WHERE tl.location IN (?, ?)""",
                                  tuple(os.path.join(m, rel) for m in MIX_RUTAS)).fetchone()
                con.close()
                if row and row[0]:
                    fechas.append(datetime.date.fromisoformat(row[0][:10]))
            except (sqlite3.Error, ValueError):
                pass
    if not fechas:
        return "fecha desconocida"
    f = min(fechas)
    return f"antes del {FECHA_SUELO} (no hay registro más antiguo)" if f <= FECHA_SUELO else f"{f}"


def huella_cruda(path):
    r = subprocess.run(['fpcalc', '-raw', '-length', '120', path], capture_output=True, text=True, timeout=120)
    m = re.search(r'FINGERPRINT=([-\d,]+)', r.stdout)
    return [int(x) & 0xFFFFFFFF for x in m.group(1).split(',')] if m else []


def mismo_audio(a, b):
    """Parecido (0-1) de dos huellas crudas, probando pequeños desfases (copias convertidas)."""
    if not a or not b:
        return 0.0
    mejor = 0.0
    for off in range(-8, 9):
        pares = [(a[i], b[i + off]) for i in range(len(a)) if 0 <= i + off < len(b)]
        if len(pares) < 50:
            continue
        bits = sum(bin(x ^ y).count('1') for x, y in pares)
        mejor = max(mejor, 1 - bits / (32 * len(pares)))
    return mejor


def en_biblioteca(artist, title, dur):
    """Rutas de la biblioteca (fuera de Mix) con ese artista y título y duración parecida."""
    if not (os.path.exists(NAVIDROME_DB) and title):
        return []
    artist = artist or ''
    try:
        con = sqlite3.connect(f"file:{NAVIDROME_DB}?mode=ro", uri=True)
        rows = con.execute("""
            SELECT l.path, m.path, m.duration FROM media_file m JOIN library l ON l.id = m.library_id
            WHERE l.path != '/mixxx' AND lower(m.title) = lower(?)
              AND (lower(m.artist) = lower(?) OR lower(m.album_artist) = lower(?))""",
                           (title, artist, artist)).fetchall()
        con.close()
    except sqlite3.Error:
        return []
    out = []
    for lib, rel, d in rows:
        if dur and d and abs(d - dur) > 3:
            continue
        p = os.path.join(RAICES.get(lib, lib), rel)
        if os.path.isfile(p):
            out.append(p)
    return out


def origen(path, tags, dur, propuestas):
    """Cuándo llegó y de qué archivo de la biblioteca sale. propuestas: [(artista, título)] de AcoustID."""
    lineas = [f"en Mix desde: {fecha_llegada(path)}"]
    cruda = huella_cruda(path)
    art = tags.get('artist') or tags.get('albumartist') or ''
    candidatos = [(o, 'etiquetas') for o in en_biblioteca(art, tags.get('title'), dur)]
    for a, t in propuestas:
        candidatos += [(o, 'acoustid') for o in en_biblioteca(a, t, dur) if o not in [c[0] for c in candidatos]]
    iguales = []
    for o, via in candidatos[:6]:
        if mismo_audio(cruda, huella_cruda(o)) >= 0.85:
            iguales.append((o, via))
    if not iguales:
        if candidatos:
            lineas.append("original: en la biblioteca hay " + "; ".join(c[0] for c in candidatos[:3])
                          + ", pero con otro audio")
        else:
            lineas.append("original: no está en la biblioteca (ni con sus etiquetas ni con lo que dice AcoustID)")
        return lineas
    for o, via in iguales[:2]:
        ot = etiquetas(o)
        fecha = datetime.date.fromtimestamp(os.stat(o).st_mtime)
        if via == 'etiquetas':
            veredicto = "el original ya viene mal etiquetado"
        else:
            veredicto = (f"el original está bien («{ot.get('artist', '?')} - {ot.get('title', '?')}»): "
                         "las etiquetas se cambiaron al copiarlo a Mix o después")
        lineas.append(f"original: {o} (del {fecha}), mismo audio: {veredicto}")
    return lineas


# ---------- principal ----------

ETIQUETAS_ESTADO = {
    'mal': "NO CUADRAN artista ni título",
    'artista': "Título bien, artista distinto",
    'titulo': "Artista bien, título distinto",
    'desconocida': "AcoustID no la reconoce",
    'error': "Errores",
    'ok': "Bien",
}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--mix', default=MIX_POR_DEFECTO)
    ap.add_argument('--carpeta', help="solo esta subcarpeta de Mix")
    ap.add_argument('--archivo', action='append', help="solo estos archivos (se puede repetir)")
    ap.add_argument('--todas', action='store_true', help="listar también las que cuadran")
    ap.add_argument('--desconocidas', action='store_true', help="listar las que AcoustID no reconoce")
    ap.add_argument('--refrescar', action='store_true', help="volver a preguntar a AcoustID aunque esté en caché")
    ap.add_argument('--informe', help="dónde escribir el informe (por defecto Mix/.mover_mix/revision_acoustid.txt)")
    args = ap.parse_args()

    clave = os.environ.get('ACOUSTID_API_KEY')
    if not clave:
        sys.exit("Falta ACOUSTID_API_KEY (https://acoustid.org/new-application) en el .env o el entorno")

    if args.archivo:
        ficheros = [os.path.abspath(f) for f in args.archivo]
    else:
        base = os.path.join(args.mix, args.carpeta) if args.carpeta else args.mix
        ficheros = sorted(os.path.join(d, f) for d, ds, fs in os.walk(base)
                          for f in fs if f.lower().endswith(EXTS) and not d.split(os.sep)[-1].startswith('.')
                          and '/.' not in d[len(base):])

    con = abrir_cache()
    grupos = {k: [] for k in ETIQUETAS_ESTADO}
    propuestas = {}
    total = len(ficheros)
    for i, path in enumerate(ficheros, 1):
        if sys.stderr.isatty():
            print(f"\r[{i}/{total}] {os.path.basename(path)[:70]:<70}", end='', file=sys.stderr, flush=True)
        try:
            st = os.stat(path)
            c = None if args.refrescar else de_cache(con, path, st)
            if c:
                dur, fp, results = c
            else:
                dur, fp = huella(path)
                results = None
            if results is None:
                results = consultar(clave, dur, fp)
                guardar(con, path, st, dur, fp, results)
            tags = etiquetas(path)
            recs = grabaciones(results)
            estado, detalle = juzgar(tags, recs)
            propuestas[path] = list(dict.fromkeys((a, t) for sc, _, a, t in recs if sc >= SCORE_MIN))[:3]
            grupos[estado].append((path, tags, dur, fp, detalle))
        except Exception as e:
            grupos['error'].append((path, {}, 0, '', str(e)))
    if sys.stderr.isatty():
        print(file=sys.stderr)

    rel = (lambda p: os.path.relpath(p, args.mix)) if args.mix else (lambda p: p)
    out = [f"Revisión AcoustID de Mix — {datetime.datetime.now():%Y-%m-%d %H:%M} — {total} canciones",
           "  " + ", ".join(f"{ETIQUETAS_ESTADO[k].lower()}: {len(v)}" for k, v in grupos.items()), ""]
    mostrar = ['mal', 'artista', 'titulo', 'error'] + (['desconocida'] if args.desconocidas else []) + \
        (['ok'] if args.todas else [])
    for k in mostrar:
        if not grupos[k]:
            continue
        out.append(f"== {ETIQUETAS_ESTADO[k]} ({len(grupos[k])}) ==")
        for path, tags, dur, fp, detalle in sorted(grupos[k], key=lambda x: rel(x[0]).casefold()):
            out.append(f"• {rel(path)}")
            if k in ('mal', 'artista', 'titulo'):
                out.append(f"    etiquetas: {tags.get('artist', '?')} - {tags.get('title', '?')}")
                out.append(f"    AcoustID:  {detalle}")
                out += [f"    {l}" for l in origen(path, tags, dur, propuestas[path])]
            elif detalle:
                out.append(f"    {detalle}")
        out.append("")
    texto = "\n".join(out)
    print(texto)

    informe = args.informe or (os.path.join(args.mix, ".mover_mix", "revision_acoustid.txt")
                               if args.mix and not args.archivo and not args.carpeta else None)
    if informe:
        try:
            os.makedirs(os.path.dirname(informe), exist_ok=True)
            with open(informe, 'w') as f:
                f.write(texto + "\n")
            print(f"Informe: {informe}", file=sys.stderr)
        except OSError as e:
            print(f"No se pudo escribir el informe: {e}", file=sys.stderr)


if __name__ == '__main__':
    main()
