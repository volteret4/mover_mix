"""Incrusta la carátula en canciones de Mix, sin dejar imágenes sueltas en la carpeta.

Uso: embeed_cover.py [--source ORIGINAL] ARCHIVO|CARPETA...
Sin argumentos recorre todo Mix (MIX_PATH).

De dónde sale la carátula, por orden:
  1. la que ya tenga el archivo (no se toca);
  2. la del original (--source): incrustada o imagen de su carpeta (cover.jpg, folder.jpg...);
  3. MusicBrainz + Cover Art Archive: varias ediciones del disco y su grupo, con reintentos
     (MusicBrainz responde 503 a menudo porque desde la misma IP lo usan otros servicios);
  4. Deezer (sin clave), si nada de lo anterior la tiene.
"""
import argparse
import base64
import io
import os
import re
import sys
import time
import unicodedata

import requests
from mutagen import File
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
MB_WS = os.environ.get("MB_BASE_URL", "http://127.0.0.1:8800/ws/2")  # mb_proxy (~/gits/pollo/mb_proxy)

UA = {"User-Agent": "mover-mix-cover/2.0 ( self-hosted )"}
AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".ogg", ".opus")
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp")
FOLDER_NAMES = ("cover", "folder", "front", "album", "albumart", "portada", "caratula", "carátula")
MAX_SIDE = 1200  # las más grandes se reducen: la carátula va dentro de cada canción
CACHE = {}
_last_mb = [0.0]
SOLO_LOCAL = [False]     # --local: sin internet
FALTA = [False]          # alguna sigue sin carátula porque no se ha podido preguntar (sale con 75)
SIN_RESPUESTA = [False]


# --- leer/escribir carátulas ---

def embedded_image(path):
    """Bytes de la carátula incrustada en path, o None."""
    try:
        ext = path.lower().rsplit(".", 1)[-1]
        if ext == "flac":
            pics = FLAC(path).pictures
            front = [p for p in pics if p.type == 3] or pics
            return front[0].data if front else None
        if ext == "mp3":
            apics = ID3(path).getall("APIC")
            front = [a for a in apics if a.type == 3] or apics
            return front[0].data if front else None
        if ext == "m4a":
            covr = (MP4(path).tags or {}).get("covr")
            return bytes(covr[0]) if covr else None
        if ext in ("ogg", "opus"):
            blocks = (File(path).tags or {}).get("metadata_block_picture")
            return Picture(base64.b64decode(blocks[0])).data if blocks else None
    except Exception:
        return None
    return None


def folder_image(folder):
    """Imagen de la carpeta del disco: primero los nombres típicos, si no la más grande."""
    try:
        imgs = [f for f in os.listdir(folder) if f.lower().endswith(IMG_EXTS)]
    except OSError:
        return None
    if not imgs:
        return None

    def rank(f):
        stem = os.path.splitext(f)[0].lower()
        typical = any(stem.startswith(n) for n in FOLDER_NAMES)
        return (not typical, -os.path.getsize(os.path.join(folder, f)))

    with open(os.path.join(folder, sorted(imgs, key=rank)[0]), "rb") as fh:
        return fh.read()


def prepare(data):
    """(bytes, mime): las grandes o no-JPEG/PNG se pasan a JPEG de MAX_SIDE px si hay Pillow."""
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        if max(img.size) <= MAX_SIDE and img.format in ("JPEG", "PNG"):
            return data, mime
        img = img.convert("RGB")
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=90)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


def embed(path, data):
    data, mime = prepare(data)
    ext = path.lower().rsplit(".", 1)[-1]
    pic = Picture()
    pic.type, pic.mime, pic.desc, pic.data = 3, mime, "Cover", data
    if ext == "flac":
        audio = FLAC(path)
        audio.clear_pictures()
        audio.add_picture(pic)
        audio.save()
    elif ext == "mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        tags.save(path)
    elif ext == "m4a":
        audio = MP4(path)
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        audio["covr"] = [MP4Cover(data, imageformat=fmt)]
        audio.save()
    elif ext in ("ogg", "opus"):
        audio = File(path)
        audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
        audio.save()


# --- buscar en internet ---

def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(the|feat|ft|featuring|ep|lp|deluxe|edition|remaster(ed)?)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def main_artist(artist):
    return re.split(r"\s*(?:;|,|&| feat\.? | ft\.? | featuring | x | vs\.? )\s*", artist, flags=re.I)[0]


def lucene(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def get(url, params=None, tries=4, mb=False):
    """GET con reintentos; a MusicBrainz como mucho una petición por segundo."""
    for i in range(tries):
        if mb:
            wait = 1.1 - (time.time() - _last_mb[0])
            if wait > 0:
                time.sleep(wait)
            _last_mb[0] = time.time()
        try:
            r = requests.get(url, params=params, headers=UA, timeout=float(os.environ.get("MB_ESPERA", 20)) if mb else 20)
        except requests.RequestException:
            r = None
        if r is not None and r.status_code not in (429, 500, 502, 503, 504):
            return r
        time.sleep(2 * (i + 1))
    SIN_RESPUESTA[0] = True
    return None


def caa(kind, mbid):
    r = get(f"https://coverartarchive.org/{kind}/{mbid}/front-1200", tries=2)
    if r is not None and r.status_code == 200 and r.content:
        return r.content
    return None


def from_musicbrainz(artist, album):
    query = f"release:{lucene(album)} AND artist:{lucene(main_artist(artist))}"
    r = get(MB_WS + "/release/", {"query": query, "fmt": "json", "limit": 15}, mb=True)
    if r is None or r.status_code != 200:
        return None
    na, nal = norm(main_artist(artist)), norm(album)
    seen_groups = set()
    for rel in r.json().get("releases", []):
        if rel.get("score", 0) < 85:
            break
        credit = norm("".join(c.get("name", "") + c.get("joinphrase", "") for c in rel.get("artist-credit", [])))
        if nal and nal not in norm(rel.get("title")):
            continue
        if na and na not in credit and credit not in na:
            continue
        rg = (rel.get("release-group") or {}).get("id")
        if rg and rg not in seen_groups:
            seen_groups.add(rg)
            img = caa("release-group", rg)
            if img:
                return img
        if (rel.get("cover-art-archive") or {}).get("front"):
            img = caa("release", rel["id"])
            if img:
                return img
    return None


def from_deezer(artist, album):
    # la búsqueda avanzada (artist:"" album:"") casi nunca encuentra nada; la libre sí
    q = f"{main_artist(artist)} {album}"
    r = get("https://api.deezer.com/search/album", {"q": q, "limit": 10}, tries=2)
    if r is None or r.status_code != 200:
        return None
    na, nal = norm(main_artist(artist)), norm(album)
    for item in r.json().get("data", []):
        if norm(item.get("title")) == nal and na in norm((item.get("artist") or {}).get("name")):
            url = item.get("cover_xl") or item.get("cover_big")
            img = get(url, tries=2) if url else None
            if img is not None and img.status_code == 200:
                return img.content
    return None


def online_cover(artist, album):
    key = (norm(artist), norm(album))
    if key not in CACHE:
        CACHE[key] = None
        for name, fn in (("MusicBrainz", from_musicbrainz), ("Deezer", from_deezer)):
            img = fn(artist, album)
            if img:
                CACHE[key] = (img, name)
                break
    return CACHE[key]


# --- proceso ---

def first_tag(easy, *keys):
    for k in keys:
        v = easy.get(k)
        if v and v[0].strip():
            return v[0].strip()
    return ""


def process_file(path, source=None):
    name = os.path.basename(path)
    try:
        if embedded_image(path):
            print(f"🖼️ Ya tiene carátula: {name}")
            return True
        if source and os.path.exists(source):
            img, origin = embedded_image(source), "original"
            if not img:
                img, origin = folder_image(os.path.dirname(source)), "carpeta del original"
            if img:
                embed(path, img)
                print(f"✅ Carátula ({origin}): {name}")
                return True
        easy = File(path, easy=True)
        if easy is None:
            print(f"⏭️  No es audio: {name}")
            return False
        artist = first_tag(easy, "albumartist", "artist")
        album = first_tag(easy, "album")
        if not artist or not album:
            print(f"⏭️  Sin artista/álbum, no se busca carátula: {name}")
            return False
        if SOLO_LOCAL[0]:
            FALTA[0] = True
            print(f"⏳ Sin carátula en el original, se buscará luego: {artist} - {album}")
            return False
        found = online_cover(artist, album)
        if not found:
            FALTA[0] |= SIN_RESPUESTA[0]
            print(f"❌ Sin carátula: {artist} - {album}")
            return False
        embed(path, found[0])
        print(f"✅ Carátula ({found[1]}): {artist} - {album}")
        return True
    except Exception as e:
        print(f"⚠️ Carátula, error en {name}: {e}")
        return False


def walk(folder):
    for root, _, files in os.walk(folder):
        for f in sorted(files):
            if f.lower().endswith(AUDIO_EXTS):
                process_file(os.path.join(root, f))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", help="archivo original del que se copió (para sacar de él la carátula)")
    ap.add_argument("--local", action="store_true", help="sin internet; sale con 75 si se queda sin carátula")
    ap.add_argument("targets", nargs="*")
    args = ap.parse_args()
    SOLO_LOCAL[0] = args.local
    for target in args.targets or [os.environ.get("MIX_PATH", "/mix")]:
        if os.path.isdir(target):
            walk(target)
        else:
            process_file(target, args.source)
    if FALTA[0]:
        sys.exit(75)
