#!/usr/bin/env python3
"""
Script Name: fecha_original_mix.py
Description: Cambia la fecha (tag DATE) de las canciones de Mix a la fecha de lanzamiento original,
             para que los remasters/reediciones/recopilatorios no muestren el año de la reedición.
Author: volteret4
Repository: https://github.com/volteret4/
License:
Notes:
    - Fecha original = la más antigua entre:
        * DATE y ORIGINALDATE/ORIGINALYEAR del propio archivo (Picard)
        * first_release_date del release group en la base de datos de música ($MFUZZ_DB:
          mb_release_group / musicbrainz_discography), por MUSICBRAINZ_RELEASEGROUPID; si el
          archivo no tiene ese ID, por artista + nombre del álbum
        * un single/EP del mismo artista que se llame como la canción (saca la fecha del single
          cuando la canción viene de un álbum o recopilatorio posterior)
        * MusicBrainz por internet, siempre: first-release-date de la grabación por
          MUSICBRAINZ_TRACKID (su primer lanzamiento en cualquier disco) y búsqueda exacta por
          artista + título (los remasters a veces son otra grabación). Hace falta siempre porque
          en un recopilatorio o un remaster ORIGINALDATE y la base de datos dan la fecha de ESE
          disco, no la de la canción. Se guarda en caché (~/.cache/fecha_original_mix.json).
        * Discogs por internet, siempre: el año más antiguo entre los masters (o, si no hay, las
          ediciones) del artista que llevan esa canción; muy completo en singles de 7"/12", disco,
          soul y ediciones españolas, donde a MusicBrainz le faltan cosas. Discogs es exigente con
          la escritura: prueba el título sin apóstrofos ni paréntesis y el artista principal solo
          («Martha Reeves» para «Martha Reeves & The Vandellas»). Token: $DISCOGS_TOKEN o el del fichero
          $DISCOGS_ENV_FILE.
    - Si MusicBrainz y Discogs discrepan en más de 2 años, la fecha es DUDOSA: se muestra pero no se
      escribe (salvo con --dudosos). Quedan apuntadas en ~/.cache/fecha_original_mix_dudosos.json y
      --revisar las enseña una a una con los enlaces a MusicBrainz y Discogs para elegir.
    - Lo elegido al revisar son DECISIONES (~/.cache/fecha_original_mix_decisiones.json, por artista +
      título): mandan sobre todo lo demás, también para retrasar una fecha mal adelantada, y --apply
      las escribe.
    - Solo cambia la fecha si la original es de un AÑO anterior; nunca la retrasa.
    - La fecha que tenía se guarda en el tag RELEASEDATE (si no existía ya).
    - Actualiza también el año en la base de datos de Mixxx (si Mixxx está cerrado), porque Mixxx
      tiene activada la sincronización de metadatos y si no podría volver a escribir el año viejo.
    - No renombra archivos (Mixxx perdería cues/análisis).

Uso:
    fecha_original_mix.py                 # simulación: muestra qué cambiaría (con Mixxx abierto, sin problema)
    fecha_original_mix.py --apply         # escribe los cambios (con Mixxx cerrado)
    fecha_original_mix.py --offline       # sin MusicBrainz (solo tags, base de datos y caché)
    fecha_original_mix.py --force         # vuelve a consultar en MusicBrainz todo lo que ya estaba en caché
    fecha_original_mix.py --apply --solo-archivo RUTA   # solo los tags, sin tocar Mixxx (vale con Mixxx abierto):
                                          # para una canción recién copiada a Mix, que Mixxx aún no tiene
  Con Mixxx abierto: simular (consulta y guarda en caché) y luego, con Mixxx cerrado,
  --apply --offline escribe en un momento lo calculado, sin volver a consultar.
    fecha_original_mix.py RUTA [RUTA...]  # solo esos archivos/carpetas
    fecha_original_mix.py --apply --dudosos   # escribe también las dudosas
    fecha_original_mix.py --revisar       # repasa las dudosas con sus enlaces y guarda lo que elijas
                                          # (vale con Mixxx abierto; luego --apply --offline lo escribe)
"""
import argparse
import collections
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata

import requests
from mutagen import File
from mutagen.easyid3 import EasyID3
MB_WS = os.environ.get("MB_BASE_URL", "http://127.0.0.1:8800/ws/2")  # mb_proxy (~/gits/pollo/mb_proxy)

MIX_PATH = os.environ.get("MIX_PATH", "/mix")
MIXXX_DB = os.path.expanduser("~/.mixxx/mixxxdb.sqlite")
MUSIC_DB = os.environ.get("MFUZZ_DB", "/mfuzz/musica_local.sqlite")
BACKUP_DIR = os.path.expanduser("~/.mixxx/backups_fecha_original")
CACHE_FILE = os.path.expanduser("~/.cache/fecha_original_mix.json")
DUDOSOS_FILE = os.path.expanduser("~/.cache/fecha_original_mix_dudosos.json")
DECISIONES_FILE = os.path.expanduser("~/.cache/fecha_original_mix_decisiones.json")
MB_API = MB_WS
MB_HEADERS = {"User-Agent": "fecha_original_mix/1.0 (https://github.com/volteret4/mover_mix)"}
DISCOGS_API = "https://api.discogs.com/database/search"
DISCOGS_ENV = os.environ.get("DISCOGS_ENV_FILE", "")
DUDOSO = 2  # años de diferencia entre MusicBrainz y Discogs a partir de los que la fecha es dudosa
EXTS = (".flac", ".mp3")

EasyID3.RegisterTXXXKey("releasedate", "RELEASEDATE")


def norm(s):
    return re.sub(r"\W+", "", (s or "").lower())


def loose(s):
    """Para comparar con MusicBrainz: sin acentos ni puntuación"""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"\W+", "", s.lower())


def loose_artist(s):
    """Además, «&» = «and» y sin artículo delante: «El Aviador Dro» = «Aviador Dro»,
    «Martha Reeves and the Vandellas» = «Martha Reeves & The Vandellas»"""
    s = re.sub(r"\s*&\s*", " and ", (s or "").lower())
    s = re.sub(r"^(the|el|la|los|las|le|les|die|der|das|il|i)\s+", "", s.strip())
    return loose(s)


def year_of(date):
    m = re.match(r"\s*(\d{4})", date or "")
    return int(m.group(1)) if m and m.group(1) != "0000" else None


def first(tags, key):
    v = tags.get(key)
    return (v[0] if isinstance(v, list) else v) if v else ""


def song_key(tags):
    return f"{norm(first(tags, 'artist'))}|{norm(first(tags, 'title'))}"


def load_json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class ReleaseDates:
    """Fechas de primer lanzamiento de la base de datos de música"""

    def __init__(self, path):
        self.by_rg = {}
        self.by_name = collections.defaultdict(list)  # (artista, título) -> [(fecha, tipo)]
        if not path or not os.path.exists(path):
            print(f"⚠️  No encuentro la base de datos de música ({path}): solo uso los tags", file=sys.stderr)
            return
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        for mbid, date in db.execute(
                "SELECT mbid, first_release_date FROM mb_release_group WHERE first_release_date != ''"):
            self.by_rg[mbid] = date
        for mbid, title, date, rtype, artist in db.execute(
                "SELECT md.mbid, md.title, md.first_release_date, md.release_type, a.name "
                "FROM musicbrainz_discography md JOIN artists a ON a.id = md.artist_id "
                "WHERE md.first_release_date != ''"):
            self.by_rg.setdefault(mbid, date)
            self.by_name[(norm(artist), norm(title))].append((date, (rtype or "").lower()))
        db.close()

    def candidates(self, tags):
        artist = first(tags, "artist")
        rg = first(tags, "musicbrainz_releasegroupid")
        found = []
        if rg in self.by_rg:
            found.append((self.by_rg[rg], "BD álbum"))
        elif not rg:
            # Sin ID solo queda el nombre del álbum (menos fiable: álbumes homónimos)
            for date, _ in self.by_name.get((norm(artist), norm(first(tags, "album"))), []):
                found.append((date, "BD álbum (nombre)"))
        for date, rtype in self.by_name.get((norm(artist), norm(first(tags, "title"))), []):
            if rtype in ("single", "ep"):
                found.append((date, f"BD {rtype}"))
        return found


class MusicBrainz:
    """Consultas a MusicBrainz (1 por segundo, con caché en disco)"""

    def __init__(self, offline=False, force=False, timeout=600):
        self.offline = offline
        self.timeout = timeout  # largo: en mb_proxy la petición puede esperar turno en la cola
        self.force = force
        self.fresh = set()  # consultado en esta ejecución (con --force no se repite)
        self.last = 0.0
        self.failures = 0  # fallos de conexión seguidos
        self.sin_respuesta = False  # MusicBrainz o Discogs no han contestado a algo
        try:
            self.cache = json.load(open(CACHE_FILE))
        except (OSError, ValueError):
            self.cache = {}

    def stale(self, key):
        """Hay que consultarlo: no está en caché, o --force y aún no se ha consultado en esta ejecución"""
        return key not in self.cache or (self.force and key not in self.fresh)

    def save(self):
        """Mezcla con lo que haya en disco: otra ejecución a la vez (p. ej. mover_mix_playerctl) no se pisa"""
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        try:
            disk = json.load(open(CACHE_FILE))
        except (OSError, ValueError):
            disk = {}
        disk.update(self.cache)
        self.cache = disk
        tmp = f"{CACHE_FILE}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(self.cache, f)
        os.replace(tmp, CACHE_FILE)

    def _get(self, path, params):
        data = self._pedir(path, params)
        self.sin_respuesta |= data is None
        return data

    def _pedir(self, path, params):
        wait = 1.05 - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(3):
            self.last = time.time()
            try:
                r = requests.get(f"{MB_API}/{path}", params={**params, "fmt": "json"},
                                 headers=MB_HEADERS, timeout=self.timeout)
                if r.status_code == 404:
                    self.failures = 0
                    return {}
                if r.status_code in (502, 504):
                    # mb_proxy ya ha reintentado varios minutos: repetir aquí solo alarga la espera
                    raise requests.ConnectionError(f"mb_proxy {r.status_code}")
                if r.status_code == 503:
                    time.sleep(2 + attempt * 2)
                    continue
                r.raise_for_status()
                self.failures = 0
                return r.json()
            except requests.ConnectionError as e:
                # Conexión rechazada/cortada: reintentar no sirve de mucho
                self.failures += 1
                print(f"    ⚠️  MusicBrainz no responde: {type(e).__name__}", file=sys.stderr, flush=True)
                if self.failures >= 5:
                    print("    ⚠️  MusicBrainz no responde: sigo sin él "
                          "(vuelve a ejecutar más tarde para completar)", file=sys.stderr, flush=True)
                    self.offline = True
                return None
            except requests.RequestException as e:
                print(f"    ⚠️  MusicBrainz: {e}", file=sys.stderr, flush=True)
                time.sleep(2)
        return None

    def recording_date(self, recording_id):
        key = f"rec:{recording_id}"
        if self.stale(key):
            if self.offline:
                return self.cache.get(key, "")
            data = self._get(f"recording/{recording_id}", {})
            if data is None:
                return self.cache.get(key, "")  # sin tocar la caché: se reintenta la próxima vez
            self.cache[key] = data.get("first-release-date") or ""
            self.cache[f"url:{key}"] = f"https://musicbrainz.org/recording/{recording_id}"
            self.fresh.add(key)
        return self.cache[key]

    def search_date(self, artist, title):
        """Fecha más antigua entre las grabaciones con el mismo artista y título exactos"""
        # search2: compara artista y título con loose()/loose_artist() (las de search: eran exactas)
        key = f"search2:{norm(artist)}|{norm(title)}"
        if self.stale(key):
            if self.offline:
                return self.cache.get(key, "")
            query = f'recording:"{lucene(title)}" AND artist:"{lucene(artist)}"'
            data = self._get("recording", {"query": query, "limit": 50})
            if data is None:
                return self.cache.get(key, "")
            dates = []  # (fecha, id de la grabación)
            for rec in data.get("recordings", []):
                credit = "".join(c.get("name", "") + c.get("joinphrase", "")
                                 for c in rec.get("artist-credit", []))
                if loose(rec.get("title")) == loose(title) and loose_artist(credit) == loose_artist(artist):
                    if year_of(rec.get("first-release-date")):
                        dates.append((rec["first-release-date"], rec["id"]))
            best = min(dates, key=lambda d: year_of(d[0])) if dates else ("", "")
            self.cache[key] = best[0]
            self.cache[f"url:{key}"] = f"https://musicbrainz.org/recording/{best[1]}" if best[1] else ""
            self.fresh.add(key)
        return self.cache[key]

    def keys(self, tags):
        """Claves de caché de esta canción (para sacar sus enlaces)"""
        rid, artist, title = first(tags, "musicbrainz_trackid"), first(tags, "artist"), first(tags, "title")
        return ([f"rec:{rid}"] if rid else []) + ([f"search2:{norm(artist)}|{norm(title)}"] if artist and title else [])

    def candidates(self, tags):
        found = []
        recording_id = first(tags, "musicbrainz_trackid")
        if recording_id:
            date = self.recording_date(recording_id)
            if date:
                found.append((date, "MusicBrainz grabación"))
        artist, title = first(tags, "artist"), first(tags, "title")
        if artist and title:
            date = self.search_date(artist, title)
            if date:
                found.append((date, "MusicBrainz búsqueda"))
        return found


# Paréntesis que cambian la grabación (remezcla, directo…): no se quitan al buscar, que el original es de otro año.
VERSION = re.compile(r"remix|rework|re-?edit|\bedit\b|\bdub\b|\bvip\b|\blive\b|en directo|acoustic|ac[uú]stic|"
                     r"instrumental|\bdemo\b|\bmix\b|version|versi[oó]n|cover", re.I)
# …salvo estas, que son la misma grabación.
SAME = re.compile(r"original mix|radio edit|single version|album version|remaster|\bmono\b|\bstereo\b|"
                  r"\d+\W? ?(?:inch|version)|extended|lp version", re.I)


def strip_brackets(title):
    """Título sin los paréntesis que no cambian la grabación: «Erghen Diado (Song Of Schopsko)» → «Erghen Diado»,
    «Shadows (Original Mix)» → «Shadows», pero «Parola (Rework)» se queda igual"""
    def drop(m):
        inner = m.group(0)
        return inner if VERSION.search(inner) and not SAME.search(inner) else ""
    return re.sub(r"\s*[(\[][^)\]]*[)\]]", drop, title).strip() or title


class Discogs:
    """Búsqueda en Discogs por artista + canción (1 consulta por segundo, en la misma caché que MusicBrainz)"""

    def __init__(self, mb):
        self.mb = mb  # comparte caché, --offline y --force
        self.last = 0.0
        self.token = os.environ.get("DISCOGS_TOKEN", "")
        if not self.token and DISCOGS_ENV and os.path.exists(DISCOGS_ENV):
            for line in open(DISCOGS_ENV):
                k, sep, v = line.strip().partition("=")
                if sep and k.strip() == "DISCOGS_TOKEN":
                    self.token = v.strip().strip("\"'")
        if not self.token:
            print("⚠️  Sin DISCOGS_TOKEN: sigo solo con MusicBrainz", file=sys.stderr)

    def _search(self, **params):
        """Lista de resultados, o None si Discogs no responde"""
        data = self._get(DISCOGS_API, {**params, "per_page": 100})
        return None if data is None else data.get("results", [])

    def _tracks(self, resource_url):
        """Títulos del tracklist de un master o una edición, o None si Discogs no responde"""
        data = self._get(resource_url, {})
        return None if data is None else [t.get("title", "") for t in data.get("tracklist", [])]

    def _get(self, url, params):
        data = self._pedir(url, params)
        self.mb.sin_respuesta |= data is None
        return data

    def _pedir(self, url, params):
        for attempt in range(3):
            wait = 1.05 - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = requests.get(url, params=params, timeout=20,
                                 headers={"User-Agent": MB_HEADERS["User-Agent"],
                                          "Authorization": f"Discogs token={self.token}"})
                if r.status_code == 429:  # límite por minuto
                    time.sleep(10 + attempt * 10)
                    continue
                if r.status_code == 404:
                    return {}
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                print(f"    ⚠️  Discogs: {e}", file=sys.stderr, flush=True)
                time.sleep(2)
        return None

    @staticmethod
    def variants(artist, title):
        """Formas de escribirlo. Primero el título sin paréntesis: «Erghen Diado (Song Of Schopsko)» solo
        sale en la reedición de 1986; «Erghen Diado», también en el original de 1975"""
        t = re.sub(r"[’'`]", "", title)
        short = strip_brackets(t)
        main = re.split(r"\s+(?:&|and|y|feat\.?|ft\.?|featuring|with|vs\.?|x)\s+|,\s*", artist, flags=re.I)[0].strip()
        out = []
        for a in dict.fromkeys([artist, main]):
            for tt in dict.fromkeys([short, t]):
                out.append((a, tt))
        return out

    @staticmethod
    def same_song(a, b):
        clean = lambda x: loose(strip_brackets(re.sub(r"[’'`]", "", x or "")))
        return clean(a) == clean(b)

    def date(self, artist, title):
        # discogs2: comprobado en el tracklist (la búsqueda de Discogs casa trozos: «Home» → «Back Home»)
        key = f"discogs2:{norm(artist)}|{norm(title)}"
        if not self.token or not self.mb.stale(key):
            return self.mb.cache.get(key, "")
        if self.mb.offline:
            return self.mb.cache.get(key, "")
        found = []  # (año, uri, resource_url)
        for a, t in self.variants(artist, title):
            for kind in ("master", "release"):
                res = self._search(artist=a, track=t, type=kind)
                if res is None:
                    return self.mb.cache.get(key, "")  # sin tocar la caché: se reintenta la próxima vez
                found = [(int(x["year"]), x.get("uri", ""), x.get("resource_url", "")) for x in res
                         if str(x.get("year", "")).isdigit() and int(x["year"]) > 1900
                         and "Unofficial Release" not in x.get("format", [])]
                if found:
                    break
            if found:
                break
        # El más antiguo cuyo tracklist lleva de verdad la canción (se miran como mucho 4)
        best = (0, "")
        for year, uri, resource in sorted(found)[:4]:
            tracks = self._tracks(resource)
            if tracks is None:
                return self.mb.cache.get(key, "")
            if any(self.same_song(tr, title) for tr in tracks):
                best = (year, uri)
                break
        self.mb.cache[key] = str(best[0]) if best[0] else ""
        self.mb.cache[f"url:{key}"] = f"https://www.discogs.com{best[1]}" if best[1] else ""
        self.mb.fresh.add(key)
        return self.mb.cache[key]

    def keys(self, tags):
        return [f"discogs2:{norm(first(tags, 'artist'))}|{norm(first(tags, 'title'))}"]

    def candidates(self, tags):
        artist, title = first(tags, "artist"), first(tags, "title")
        if not (artist and title):
            return []
        date = self.date(artist, title)
        return [(date, "Discogs")] if date else []


def lucene(s):
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def original_date(tags, releases, mb, discogs, decisions=None):
    """Devolver (fecha_original, fuente, dudosa) o ('', '', None) si no hay nada.
    dudosa: {"mb": fecha, "dg": fecha} si MusicBrainz y Discogs discrepan en más de DUDOSO años"""
    if decisions and song_key(tags) in decisions:
        # Elegida al revisar; "" = dejar la que tiene
        return decisions[song_key(tags)] or first(tags, "date"), "decisión", None
    originals = [(first(tags, k), k.upper()) for k in ("originaldate", "originalyear")]
    originals += releases.candidates(tags)
    # Siempre: en un recopilatorio o remaster las fechas anteriores son las de ese disco
    from_mb = [(d, s) for d, s in mb.candidates(tags) if year_of(d)]
    from_dg = [(d, s) for d, s in discogs.candidates(tags) if year_of(d)]
    originals = [(d, s) for d, s in originals + from_mb + from_dg if year_of(d)]
    candidates = [(d, s) for d, s in [(first(tags, "date"), "DATE")] + originals if year_of(d)]
    if not candidates:
        return "", "", None
    doubt = None
    if from_mb and from_dg:
        d_mb = min(from_mb, key=lambda c: year_of(c[0]))[0]
        if abs(year_of(d_mb) - year_of(from_dg[0][0])) > DUDOSO:
            doubt = {"mb": d_mb, "dg": from_dg[0][0]}
    date, source = min(candidates, key=lambda c: (year_of(c[0]), c[1] != "DATE"))
    return date, source, doubt


def mixxx_running():
    return subprocess.run(["pgrep", "-x", "mixxx"], capture_output=True).returncode == 0


def iter_files(targets):
    for target in targets:
        if os.path.isdir(target):
            for root, _, files in os.walk(target):
                for f in sorted(files):
                    if f.lower().endswith(EXTS):
                        yield os.path.join(root, f)
        elif target.lower().endswith(EXTS):
            yield target


def review(mb, discogs):
    """Repasar las fechas dudosas una a una y guardar lo elegido en DECISIONES_FILE"""
    pending = load_json(DUDOSOS_FILE)
    decisions = load_json(DECISIONES_FILE)
    todo = [d for d in pending.values() if d["key"] not in decisions and os.path.exists(d["path"])]
    if not todo:
        print("No hay fechas dudosas por revisar." if pending else
              "No hay fechas dudosas apuntadas: ejecuta antes la simulación (sin opciones).")
        return
    todo.sort(key=lambda d: d["path"])
    print(f"{len(todo)} fechas dudosas. Para cada una: m = MusicBrainz, d = Discogs, k = dejar la actual,\n"
          "un año o fecha (1966, 1966-10) = esa, s = saltar, q = salir. Lo elegido se guarda al momento.\n")
    for n, d in enumerate(todo, 1):
        tags = File(d["path"], easy=True).tags
        # Enlaces: lo consultado antes de que la caché los guardara se vuelve a pedir (2-3 consultas)
        keys = mb.keys(tags) + discogs.keys(tags)
        if any(f"url:{k}" not in mb.cache for k in keys) and not mb.offline:
            mb.force, mb.fresh = True, set()
            mb.candidates(tags)
            discogs.candidates(tags)
            mb.force = False
            mb.save()
        url = lambda k: mb.cache.get(f"url:{k}", "")
        mb_links = [url(k) for k in mb.keys(tags) if url(k)]
        dg_link = url(discogs.keys(tags)[0])
        print(f"[{n}/{len(todo)}] {first(tags, 'artist')} — {first(tags, 'title')}")
        print(f"   disco:        {first(tags, 'album') or '—'}")
        print(f"   archivo:      {os.path.relpath(d['path'], MIX_PATH)}")
        print(f"   ahora:        {first(tags, 'date') or '—'}")
        print(f"   MusicBrainz:  {d['mb']:<11} {'  '.join(dict.fromkeys(mb_links))}")
        print(f"   Discogs:      {d['dg']:<11} {dg_link}")
        while True:
            try:
                a = input("   ¿Fecha? [m/d/k/año/s/q] ").strip().lower()
            except EOFError:
                a = "q"
            if a == "q":
                print(f"\nGuardadas en {DECISIONES_FILE}. Con Mixxx cerrado, --apply --offline las escribe.")
                return
            if a == "s":
                break
            choice = {"m": d["mb"], "d": d["dg"], "k": ""}.get(a, a if re.fullmatch(r"\d{4}(-\d\d){0,2}", a) else None)
            if choice is None:
                print("   m, d, k, un año (1966) o fecha (1966-10), s o q")
                continue
            decisions[d["key"]] = choice
            save_json(DECISIONES_FILE, decisions)
            print(f"   → {choice or 'se queda ' + (first(tags, 'date') or '—')}\n")
            break
    print(f"Revisadas. Guardadas en {DECISIONES_FILE}. Con Mixxx cerrado, --apply --offline las escribe.")


def main():
    ap = argparse.ArgumentParser(description="Poner a las canciones de Mix su fecha de lanzamiento original")
    ap.add_argument("paths", nargs="*", help=f"archivos o carpetas (por defecto {MIX_PATH})")
    ap.add_argument("--apply", action="store_true", help="escribir los cambios (sin esto, solo simula)")
    ap.add_argument("--offline", action="store_true",
                    help="no consultar MusicBrainz ni Discogs (solo tags, base de datos y caché)")
    ap.add_argument("--force", action="store_true",
                    help="volver a consultar en MusicBrainz y Discogs todas las fechas, aunque estén en caché")
    ap.add_argument("--solo-archivo", action="store_true",
                    help="con --apply, escribir solo los tags sin tocar la base de datos de Mixxx (para canciones "
                         "que Mixxx aún no tiene, como las recién copiadas; vale con Mixxx abierto)")
    ap.add_argument("--dudosos", action="store_true",
                    help="con --apply, escribir también las fechas dudosas (MusicBrainz y Discogs no coinciden)")
    ap.add_argument("--revisar", action="store_true",
                    help="repasar las fechas dudosas con sus enlaces y elegir (se guarda como decisión)")
    ap.add_argument("--quiet", action="store_true", help="solo el resumen")
    args = ap.parse_args()

    if args.revisar:
        mb = MusicBrainz(offline=args.offline)
        try:
            review(mb, Discogs(mb))
        except KeyboardInterrupt:
            print(f"\nInterrumpido. Lo elegido está en {DECISIONES_FILE}.")
        finally:
            mb.save()
        return

    update_mixxx = args.apply and not args.solo_archivo and os.path.exists(MIXXX_DB)
    if update_mixxx and mixxx_running():
        sys.exit("Mixxx está abierto: ciérralo antes de usar --apply (hay que actualizar también su base de datos).\n"
                 "Con Mixxx abierto se puede simular (sin --apply): consulta y guarda en caché; luego, con Mixxx\n"
                 "cerrado, --apply --offline escribe lo calculado sin volver a consultar.")

    releases = ReleaseDates(MUSIC_DB)
    if args.force and args.offline:
        sys.exit("--force y --offline no van juntos: --force vuelve a consultar MusicBrainz.")
    # Con --solo-archivo lo lanza mover.py al copiar, sin tiempo para esperar a la cola; cuando termina lo
    # pendiente pone MB_ESPERA. Si algo no contesta se sale con 75 para que lo vuelva a probar.
    mb = MusicBrainz(offline=args.offline, force=args.force,
                     timeout=float(os.environ.get("MB_ESPERA", 20 if args.solo_archivo else 600)))
    discogs = Discogs(mb)
    files = list(iter_files(args.paths or [MIX_PATH]))
    decisions = load_json(DECISIONES_FILE)
    pending = load_json(DUDOSOS_FILE)  # dudosas por ruta; las de los archivos de esta ejecución se recalculan
    changes = []
    doubtful = []
    errors = 0
    try:
        for i, path in enumerate(files, 1):
            if i % 50 == 0:
                mb.save()
            try:
                audio = File(path, easy=True)
                if audio is None:
                    continue
                if audio.tags is None:
                    audio.add_tags()
                current = first(audio.tags, "date")
                pending.pop(path, None)
                new, source, doubt = original_date(audio.tags, releases, mb, discogs, decisions)
                if source == "decisión":
                    if not new or new == current:  # la decisión puede retrasar la fecha
                        continue
                elif not new or (year_of(current) and year_of(new) >= year_of(current)):
                    continue
                line = f"{current or '—':>10} → {new:<10} [{source}]  {os.path.relpath(path, MIX_PATH)}"
                if doubt and not args.dudosos:
                    note = f"MusicBrainz {doubt['mb']}, Discogs {doubt['dg']}"
                    doubtful.append(f"{line}  ({note})")
                    pending[path] = {"path": path, "key": song_key(audio.tags), "current": current, **doubt}
                    if not args.quiet:
                        print(f"⚠️ DUDOSA {line}  ({note})", flush=True)
                    continue
                changes.append((path, current, new, source))
                if not args.quiet:
                    print(line, flush=True)
                if args.apply:
                    if current and not first(audio.tags, "releasedate"):
                        audio.tags["releasedate"] = current
                    audio.tags["date"] = new
                    audio.save()
            except Exception as e:
                errors += 1
                print(f"⚠️  {path}: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nInterrumpido (lo consultado queda en caché).", file=sys.stderr)
        if args.apply and changes:
            print("Los archivos ya cambiados se reflejan también en Mixxx.", file=sys.stderr)
    finally:
        mb.save()
        save_json(DUDOSOS_FILE, pending)

    if update_mixxx and changes:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        backup = os.path.join(BACKUP_DIR, time.strftime("mixxxdb.%Y%m%d%H%M%S.sqlite"))
        shutil.copy2(MIXXX_DB, backup)
        db = sqlite3.connect(MIXXX_DB, timeout=10)
        with db:
            db.executemany(
                "UPDATE library SET year = ? WHERE location IN (SELECT id FROM track_locations WHERE location = ?)",
                [(new, path) for path, _, new, _ in changes])
        db.close()
        print(f"Base de datos de Mixxx actualizada (copia en {backup})")

    verb = "cambiadas" if args.apply else ("a cambiar (simulación; con Mixxx cerrado, --apply --offline "
                                           "las escribe usando lo guardado en caché)")
    print(f"\n{len(changes)} de {len(files)} canciones {verb}" + (f", {errors} errores" if errors else ""))
    if doubtful:
        print(f"{len(doubtful)} fechas dudosas sin escribir (MusicBrainz y Discogs discrepan en más de {DUDOSO} años).\n"
              "Revísalas con enlaces y elige una a una: fecha_original_mix.py --revisar")
    if args.solo_archivo and mb.sin_respuesta:
        sys.exit(75)


if __name__ == "__main__":
    main()
