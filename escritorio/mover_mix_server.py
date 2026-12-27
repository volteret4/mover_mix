"""
Script Name: mover_mix_server.py
Description: Servidor HTTP para el flujo "boton flotante Android -> DSub -> Mix".
             Reutiliza la logica de busqueda/descarga de Airsonic y de copiado a
             subcarpetas de Mix de mover_mix_playerctl.py, sin la parte de Qt,
             para poder llamarlo por HTTP desde Tasker.
Author: volteret4
"""
import email.header
import functools
import json
import os
import re
import secrets
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import requests
from sopsdotenv import cargar_env  # .env o, si ya no está, .encrypted.env (sops)
from flask import Flask, jsonify, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
cargar_env(os.path.join(BASE_DIR, ".env"))

import sys
sys.path.append(os.path.dirname(BASE_DIR))  # embeed_cover.py es el del servicio
from embeed_cover import process_file as embed_cover_file  # noqa: E402

AIRSONIC_URL = os.getenv("AIRSONIC_URL")
AIRSONIC_USERNAME = os.getenv("AIRSONIC_USERNAME")
AIRSONIC_PASSWORD = os.getenv("AIRSONIC_PASSWORD")
AIRSONIC_CLIENT = "mover_mix_server"

MOVER_API_KEY = os.getenv("MOVER_API_KEY")
MIXXX_PATH = os.getenv("MIXXX_PATH", "/mnt/NFS/moode/Mixxx/")
MOVER_PORT = int(os.getenv("MOVER_PORT", "5090"))
TEMP_DOWNLOAD_PATH = "/tmp/mover_mix_server_downloads"

os.makedirs(TEMP_DOWNLOAD_PATH, exist_ok=True)


class AirsonicClient:
    """Copiado de mover_mix_playerctl.py (sin cambios de logica)."""

    def __init__(self, url, username, password, client_name=AIRSONIC_CLIENT):
        self.url = url.rstrip('/')
        self.username = username
        self.password = password
        self.client_name = client_name
        self.api_version = "1.15.0"

    def _get_auth_params(self):
        return {
            'u': self.username,
            'p': self.password,
            'v': self.api_version,
            'c': self.client_name,
            'f': 'json',
        }

    def _make_request(self, endpoint, params=None):
        auth_params = self._get_auth_params()
        if params:
            auth_params.update(params)

        url = f"{self.url}/rest/{endpoint}"
        try:
            response = requests.get(url, params=auth_params, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            print(f"[ERROR] Error de conexion con Airsonic: {e}")
            return None
        except json.JSONDecodeError as e:
            print(f"[ERROR] Error decodificando JSON de Airsonic: {e}")
            return None

    def search_song(self, artist, title, album=None):
        query = f"{artist} {title}"
        if album:
            query += f" {album}"

        params = {'query': query, 'songCount': 20, 'artistCount': 0, 'albumCount': 0}
        result = self._make_request('search3', params)

        if not result or 'subsonic-response' not in result:
            return None

        response = result['subsonic-response']
        if response.get('status') != 'ok':
            print(f"[ERROR] Airsonic: {response.get('error', {}).get('message')}")
            return None

        songs = response.get('searchResult3', {}).get('song', [])
        if not songs:
            return None

        best_match = None
        best_score = 0
        for song in songs:
            score = 0
            song_artist = song.get('artist', '').lower()
            song_title = song.get('title', '').lower()
            song_album = song.get('album', '').lower()

            if artist.lower() in song_artist or song_artist in artist.lower():
                score += 50
            if title.lower() in song_title or song_title in title.lower():
                score += 50
            if album and (album.lower() in song_album or song_album in album.lower()):
                score += 20

            if score > best_score:
                best_score = score
                best_match = song

        return best_match if best_score >= 50 else None

    def get_now_playing(self, player_filter="dsub"):
        """Consulta getNowPlaying.view y devuelve la entrada mas reciente cuyo
        playerName contenga player_filter (p.ej. "dsub" para distinguir del
        reproductor de escritorio "supersonic"). None si no hay nada."""
        result = self._make_request('getNowPlaying')
        if not result or 'subsonic-response' not in result:
            return None

        response = result['subsonic-response']
        if response.get('status') != 'ok':
            print(f"[ERROR] Airsonic getNowPlaying: {response.get('error', {}).get('message')}")
            return None

        entries = response.get('nowPlaying', {}).get('entry', [])
        if not entries:
            return None

        # "DSub" (streaming al movil) y "DSub-jukebox" (reproduciendo en el
        # equipo de casa via Airsonic Jukebox) cuentan igual: son las dos
        # formas normales de escuchar desde DSub2000. Airsonic a veces deja
        # entradas viejas sin expirar en nowPlaying, asi que de entre todas
        # las que matchean nos quedamos con la de minutesAgo mas bajo (la
        # realmente reciente), no con la primera que aparezca.
        pf = player_filter.lower()
        candidates = [
            e for e in entries
            if pf in (e.get('playerName') or '').lower()
        ]
        if not candidates:
            return None

        candidates.sort(key=lambda e: e.get('minutesAgo', 999999))
        return candidates[0]

    def download_song(self, song_id, download_path):
        params = {'id': song_id}
        auth_params = self._get_auth_params()
        auth_params.update(params)

        url = f"{self.url}/rest/download.view"

        try:
            response = requests.get(url, params=auth_params, stream=True, timeout=60)
            response.raise_for_status()

            filename = f"song_{song_id}.mp3"
            if 'content-disposition' in response.headers:
                cd = response.headers['content-disposition']
                m_star = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
                m_plain = re.search(r'filename="?([^";]+)"?', cd)
                if m_star:
                    filename = urllib.parse.unquote(m_star.group(1).strip())
                elif m_plain:
                    raw = m_plain.group(1).strip()
                    parts = email.header.decode_header(raw)
                    filename = ''.join(
                        p.decode(enc or 'utf-8') if isinstance(p, bytes) else p
                        for p, enc in parts
                    )

            if '.' not in filename:
                content_type = response.headers.get('content-type', '')
                if 'audio/mpeg' in content_type or 'mp3' in content_type:
                    filename += '.mp3'
                elif 'audio/flac' in content_type:
                    filename += '.flac'
                elif 'audio/ogg' in content_type:
                    filename += '.ogg'
                elif 'audio/wav' in content_type:
                    filename += '.wav'

            file_path = os.path.join(download_path, filename)
            os.makedirs(download_path, exist_ok=True)

            with open(file_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            if os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                return file_path
            return None

        except Exception as e:
            print(f"[ERROR] Error descargando cancion: {e}")
            return None


class MusicMover:
    """Subconjunto de mover_mix_playerctl.py sin dependencias de Qt/sqlite."""

    def __init__(self):
        self.mixxx_path = MIXXX_PATH

    def get_folder_tree(self):
        """Igual que en el script de escritorio: un nivel de supergeneros -> subgeneros."""
        tree = {}
        try:
            for item in sorted(os.listdir(self.mixxx_path)):
                if item.startswith('.'):
                    continue
                item_path = os.path.join(self.mixxx_path, item)
                if not os.path.isdir(item_path):
                    continue
                children = sorted(
                    d for d in os.listdir(item_path)
                    if os.path.isdir(os.path.join(item_path, d)) and not d.startswith('.')
                )
                tree[item] = children or None
        except Exception as e:
            print(f"[ERROR] Error obteniendo arbol de carpetas: {e}")
        return tree

    def flat_folders(self):
        flat = []
        for top, children in self.get_folder_tree().items():
            flat.append(top)
            if children:
                for child in children:
                    flat.append(f"{top}/{child}")
        return flat

    def copy_file(self, source, destination_folder):
        dest_path = os.path.join(self.mixxx_path, destination_folder)
        os.makedirs(dest_path, exist_ok=True)

        dest_file = os.path.join(dest_path, os.path.basename(source))
        shutil.copy2(source, dest_file)

        return self.analyze_and_convert_flac(dest_file)

    def analyze_and_convert_flac(self, file_path):
        if not file_path.lower().endswith(".flac"):
            return file_path

        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=bit_rate,sample_rate,bits_per_sample",
                 "-of", "json", file_path],
                capture_output=True, text=True, check=True,
            )
            data = json.loads(result.stdout)
            stream = data.get("streams", [{}])[0]
            sample_rate = int(stream.get("sample_rate", 0))
            bits_per_sample = int(stream.get("bits_per_sample", 0))

            if bits_per_sample > 16 or sample_rate > 44100:
                tmp_file = f"{file_path}.tmp.flac"
                subprocess.run([
                    "ffmpeg", "-y", "-i", file_path,
                    "-ar", "44100", "-sample_fmt", "s16",
                    tmp_file,
                ], check=True)
                os.replace(tmp_file, file_path)
        except Exception as e:
            print(f"[WARN] No se pudo analizar/convertir FLAC {file_path}: {e}")

        return file_path


airsonic = AirsonicClient(AIRSONIC_URL, AIRSONIC_USERNAME, AIRSONIC_PASSWORD)
mover = MusicMover()

app = Flask(__name__)


def require_api_key(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not MOVER_API_KEY or not secrets.compare_digest(
            request.headers.get("X-Api-Key", ""), MOVER_API_KEY
        ):
            return jsonify(ok=False, error="unauthorized"), 401
        return fn(*args, **kwargs)
    return wrapper


@app.route("/health")
def health():
    return jsonify(ok=True)


@app.route("/folders")
@require_api_key
def folders():
    tree = mover.get_folder_tree()
    return jsonify(ok=True, tree=tree, flat=mover.flat_folders())


@app.route("/now-playing")
@require_api_key
def now_playing():
    entry = airsonic.get_now_playing(request.args.get("player", "dsub"))
    if not entry:
        return jsonify(ok=False, error="nada sonando en DSub ahora mismo"), 404
    return jsonify(ok=True, artist=entry.get('artist'), title=entry.get('title'),
                   album=entry.get('album'), player=entry.get('playerName'),
                   minutes_ago=entry.get('minutesAgo'))


@app.route("/copy", methods=["POST"])
@require_api_key
def copy():
    data = request.get_json(force=True, silent=True) or {}
    folder = (data.get("folder") or "").strip()
    artist = (data.get("artist") or "").strip()
    title = (data.get("title") or "").strip()
    album = (data.get("album") or "").strip() or None

    if not folder:
        return jsonify(ok=False, error="folder es obligatorio"), 400
    if folder not in mover.flat_folders():
        return jsonify(ok=False, error=f"carpeta desconocida: {folder}"), 400

    song = None
    if artist and title:
        # Modo manual (pruebas por curl): busca por artista/titulo.
        song = airsonic.search_song(artist, title, album)
        if not song:
            return jsonify(ok=False, error="cancion no encontrada en Airsonic"), 404
    else:
        # Modo normal (boton flotante): usa lo que Airsonic dice que DSub
        # esta reproduciendo ahora mismo, sin necesidad de que el movil
        # nos diga que cancion es.
        entry = airsonic.get_now_playing(data.get("player", "dsub"))
        if not entry:
            return jsonify(ok=False, error="nada sonando en DSub ahora mismo"), 404
        song = entry

    downloaded = airsonic.download_song(song['id'], TEMP_DOWNLOAD_PATH)
    if not downloaded:
        return jsonify(ok=False, error="fallo al descargar de Airsonic"), 500

    try:
        dest_file = mover.copy_file(downloaded, folder)
    finally:
        try:
            os.remove(downloaded)
        except OSError:
            pass

    try:
        embed_cover_file(dest_file)
    except Exception as e:
        print(f"[WARN] No se pudo incrustar caratula en {dest_file}: {e}")

    return jsonify(ok=True, dest_file=dest_file, matched_artist=song.get('artist'), matched_title=song.get('title'))


if __name__ == "__main__":
    if not MOVER_API_KEY:
        print("[WARN] MOVER_API_KEY no configurada en .env: /folders y /copy rechazaran todo.")
    app.run(host="0.0.0.0", port=MOVER_PORT, threaded=True)
