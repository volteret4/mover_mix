#!/usr/bin/env python3
"""Manejador de los enlaces nicobuscar://buscar?artist=…&album=… (botón «⇩ Soulseek» de
charts_sellos, _creditos, _orpheus y _artistas): busca el disco en Nicotine+ con el plugin
«Búsqueda externa» y abre Nicotine+ si no estaba abierto.

Se registra como manejador con nicobuscar.desktop (x-scheme-handler/nicobuscar)."""
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from enlaces_busqueda import buscar_nicotine  # noqa: E402


def limpiar(t):
    # En Soulseek «-palabra» excluye resultados y la puntuación estorba
    return ' '.join(re.sub(r'''[][(){}"'.,:;!?&/_+*\-]''', ' ', t or '').split())


def main():
    if len(sys.argv) < 2:
        sys.exit('Uso: nicobuscar.py "nicobuscar://buscar?artist=…&album=…"')
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(sys.argv[1]).query)
    artist, album = limpiar(q.get('artist', [''])[0]), limpiar(q.get('album', [''])[0])
    if not (artist or album):
        sys.exit('Enlace sin artista ni disco')
    buscar_nicotine(artist, album)  # slskd_buscar.sh ya avisa con notify-send


if __name__ == '__main__':
    main()
