#!/usr/bin/env python3
"""Manejador de los enlaces movermix://sustituir?mix=<ruta en Mix>&path=<copia nueva>
del informe de revisar_calidad_mix.py: pide confirmación y le pide a mover_mix (pepecono)
que cambie la canción de Mix por la copia nueva, en la misma carpeta y con el mismo
comentario. Si pepecono no ve la copia (Soulseek de este PC, móvil…), la sube antes.

También movermix://anadir?id=<id de Navidrome>&artist=…&title=…[&album=…&length=…] (web
awakenings): abre mover_mix_playerctl.py con esa canción, sin que esté sonando.

Se registra como manejador con movermix.desktop (x-scheme-handler/movermix)."""
import os
import re
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))  # para el .env de esta carpeta

import mover_mix_playerctl as mm  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

# Lo que el contenedor de pepecono ve en la misma ruta (LIBRARY_ROOTS de mover_mix)
VISIBLE_EN_PEPECONO = ("/mnt/NFS/moode/moode/", "/mnt/NFS/moode/temp/")


def avisar(titulo, texto, urgente=False):
    subprocess.run(['notify-send', '-a', 'mover_mix', '-u', 'critical' if urgente else 'normal',
                    titulo, texto], check=False)


def sustituir(mix_rel, path):
    upload = None
    if not path.startswith(VISIBLE_EN_PEPECONO):
        if not os.path.isfile(path):
            raise Exception(f"No encuentro la copia nueva en este PC: {path}")
        avisar("Sustituir en Mix", f"Subiendo a pepecono {os.path.basename(path)}…")
        path, upload = mm.subir_a_pepecono(path)
    try:
        job = mm.mover_api('POST', "/api/sustituir", json={'mix': mix_rel, 'path': path})['job']
        while True:
            st = mm.mover_api('GET', f"/api/jobs/{job}")
            if st['state'] in ('done', 'error'):
                break
            time.sleep(1)
        if st['state'] != 'done':
            raise Exception(st.get('error') or "falló sin motivo")
        upload = None  # pepecono ya la ha copiado y borrado
        return st['messages']
    finally:
        if upload:
            mm.borrar_subida(upload)


def anadir(q):
    """Solo se acepta el id, nunca una ruta: el enlace puede venir de cualquier web."""
    d = {k: q.get(k, [''])[0].strip() for k in ('id', 'artist', 'title', 'album', 'length')}
    if not re.fullmatch(r'[\w-]{1,64}', d['id']) or not d['title']:
        sys.exit("Enlace no válido: falta el id o el título")
    nombre = f"{d['artist']} - {d['title']}"
    mm.main({'navidrome_id': d['id'], 'path': '', 'is_stream': True, 'folder': 'navidrome',
             'filename': nombre, 'song_name': nombre, 'artist': d['artist'], 'title': d['title'],
             'album': d['album'], 'length': float(d['length']) if d['length'].isdigit() else None})


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    u = urllib.parse.urlsplit(sys.argv[1])
    q = urllib.parse.parse_qs(u.query)
    if u.scheme == 'movermix' and u.netloc == 'anadir':
        return anadir(q)
    if u.scheme != 'movermix' or u.netloc != 'sustituir' or not q.get('mix') or not q.get('path'):
        sys.exit(f"Enlace no válido: {sys.argv[1]}")
    mix_rel, path = q['mix'][0], q['path'][0]

    app = QApplication(sys.argv[:1])
    mm.apply_tokyo_night_theme(app)
    r = QMessageBox.question(
        None, "Sustituir en Mix",
        f"¿Cambiar la canción de Mix\n\n  {mix_rel}\n\npor esta copia?\n\n  {path}\n\n"
        "La nueva queda en la misma carpeta, con el mismo comentario y el nombre de Mix; "
        "la vieja se borra solo si todo sale bien.",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
    if r != QMessageBox.StandardButton.Yes:
        return
    try:
        msgs = sustituir(mix_rel, path)
        avisar("Sustituida en Mix", "\n".join(m for m in msgs if m)[:300])
    except Exception as e:
        avisar("No se pudo sustituir", f"{os.path.basename(mix_rel)}\n{e}", urgente=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
