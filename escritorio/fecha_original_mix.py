#!/usr/bin/env python3
"""fecha_original_mix.py del servicio (el de la raíz del repo) con las rutas de este PC.

Mismos argumentos y mismo uso: ver ../fecha_original_mix.py. Lo que ya esté en el entorno manda.
"""
import os
import runpy
import sys

MFUZ = os.path.expanduser("~/gits/pollo/music-fuzzy/db")
os.environ.setdefault("MIX_PATH", "/mnt/windows/Mix")
os.environ.setdefault("MFUZZ_DB", f"{MFUZ}/sqlite/musica_local.sqlite")
os.environ.setdefault("DISCOGS_ENV_FILE", f"{MFUZ}/.env")
os.environ.setdefault("MB_BASE_URL", "https://musicbrainz.org/ws/2")  # mb_proxy solo está en el servidor

if __name__ == "__main__":
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fecha_original_mix.py")
    sys.argv[0] = script
    runpy.run_path(script, run_name="__main__")
