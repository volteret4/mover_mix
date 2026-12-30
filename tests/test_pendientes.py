"""python3 -m unittest discover tests   (necesita ffmpeg, mutagen y requests)"""
import http.server
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

D = tempfile.mkdtemp()
MB = {"estado": 503, "espera": 0}


class Falso(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(MB["espera"])
        b = (b'{"recordings":[{"id":"r","title":"Cancion","first-release-date":"1971-02-01","artist-credit":[{"name":"Grupo"}]}]}'
             if "/recording" in self.path else b'{"releases":[]}')
        try:
            self.send_response(MB["estado"])
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except OSError:
            pass

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Falso)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update(HOME=D, MIX_PATH=f"{D}/mix", MFUZZ_DB="/no", NAVIDROME_DB="/no", DISCOGS_TOKEN="", DISCOGS_ENV_FILE="",
                  MB_BASE_URL=f"http://127.0.0.1:{srv.server_port}/ws/2", ESPERA_FECHA="3")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mover  # noqa: E402
import pendientes  # noqa: E402
from mutagen import File  # noqa: E402


class Prueba(unittest.TestCase):
    def setUp(self):
        self.src = f"{D}/orig/x.flac"
        os.makedirs(f"{D}/orig", exist_ok=True)
        os.makedirs(f"{D}/mix/A", exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-metadata", "artist=Grupo", "-metadata",
                        "title=Cancion", "-metadata", "album=Disco", "-metadata", "date=2015", self.src], check=True)

    def copia(self):
        m, t = mover.Mover(log=lambda s: None), time.time()
        f = m.set_tags(m.copy_file(self.src, "A"))
        aviso = m.apuntar_pendientes(f)
        return f, aviso, time.time() - t

    def test_mb_colgado_no_bloquea_y_se_termina_luego(self):
        MB.update(estado=200, espera=30)
        f, aviso, dt = self.copia()
        self.assertTrue(os.path.isfile(f))
        self.assertLess(dt, 9)
        self.assertEqual(aviso, "Se terminará luego: carátula y fecha")
        self.assertEqual(File(f)["date"], ["2015"])
        # Se mueve de carpeta y MusicBrainz vuelve
        os.makedirs(f"{D}/mix/B", exist_ok=True)
        nuevo = f.replace("/A/", "/B/")
        os.rename(f, nuevo)
        MB.update(estado=200, espera=0)
        mover.terminar_pendiente(nuevo, "fecha")
        self.assertEqual(File(nuevo)["date"], ["1971-02-01"])
        os.remove(nuevo)

    def test_mb_rapido_queda_hecho_al_copiar(self):
        MB.update(estado=200, espera=0)
        f, aviso, _ = self.copia()
        self.assertEqual(File(f)["date"], ["1971-02-01"])
        self.assertIn("1971", os.path.basename(f))
        self.assertEqual(aviso, "Se terminará luego: carátula")
        os.remove(f)

    def test_cola(self):
        hechas, ok = [], [False]
        p = pendientes.Pendientes(f"{D}/p.json", f"{D}/mix", lambda r, t: hechas.append((r, t)) or ok[0])
        for n in ("A/uno.mp3", "A/borrada.mp3"):
            open(f"{D}/mix/{n}", "w").close()
            p.apuntar(f"{D}/mix/{n}", {"fecha"})
        os.remove(f"{D}/mix/A/borrada.mp3")
        os.makedirs(f"{D}/mix/B", exist_ok=True)
        os.rename(f"{D}/mix/A/uno.mp3", f"{D}/mix/B/uno.mp3")
        p.pasada(1000)
        self.assertEqual(hechas, [(f"{D}/mix/B/uno.mp3", "fecha")])
        self.assertEqual(p.lista(), {"A/uno.mp3": {"tareas": ["fecha"], "intentos": 1, "proximo": 1300}})
        p.pasada(1100)   # aún no toca
        self.assertEqual(len(hechas), 1)
        ok[0] = True
        p.pasada(1301)
        self.assertEqual(p.lista(), {})

    def test_503_se_reintenta(self):
        MB.update(estado=503, espera=0)
        os.environ["MB_ESPERA"] = "1"
        r = subprocess.run([sys.executable, f"{mover.HERE}/fecha_original_mix.py", "--solo-archivo", "--quiet", self.src], capture_output=True)
        self.assertEqual(r.returncode, 75)


if __name__ == "__main__":
    unittest.main()
