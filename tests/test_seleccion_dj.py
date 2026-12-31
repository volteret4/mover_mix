"""python3 -m unittest tests.test_seleccion_dj   (necesita mutagen y requests; sin red)"""
import http.server
import json
import os
import sys
import threading
import unittest
import urllib.parse
from unittest import mock

os.environ.setdefault("MFUZZ_DB", "/no")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import mover  # noqa: E402

RECIBIDO = []


class Falsa(http.server.BaseHTTPRequestHandler):
    def _responder(self, d):
        b = json.dumps(d).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        RECIBIDO.append(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["nombre"])
        self._responder({"estado": "queda", "r": 87})

    def do_POST(self):
        RECIBIDO.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._responder({"estado": ""})

    def log_message(self, *a):
        pass


class SeleccionDJ(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Falsa)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        RECIBIDO.clear()
        self.m = mover.Mover(log=lambda *_: None)

    def con(self, url):
        return mock.patch.object(mover, "SELECCION_DJ_URL", url)

    def test_sin_configurar_no_se_pregunta(self):
        with self.con(""):
            self.assertIsNone(self.m.seleccion_dj(["a.flac"]))
            self.assertIsNone(self.m.decidir_dj("/mix/a.flac", antes="b.flac"))
            self.assertIn("falta", self.m.decidir_dj("/mix/a.flac", True))

    def test_consulta_y_decision(self):
        with self.con(self.url):
            self.assertEqual(self.m.seleccion_dj(["a & b.flac", "c.flac"]), {"estado": "queda", "r": 87})
            self.assertIn("añadida", self.m.decidir_dj("/mix/x/a.flac", True))
            self.assertIn("fuera", self.m.decidir_dj("/mix/x/a.flac", False))
        self.assertEqual(RECIBIDO, [["a & b.flac", "c.flac"], {"nombre": "a.flac", "estado": "queda"},
                                    {"nombre": "a.flac", "estado": "sale"}])

    def test_sin_respuesta_solo_se_avisa_si_cambia_el_nombre(self):
        with self.con(self.url):
            self.assertIsNone(self.m.decidir_dj("/mix/a.flac"))
            self.assertIsNone(self.m.decidir_dj("/mix/a.flac", antes="a.flac"))
            self.assertIsNone(self.m.decidir_dj("/mix/a.flac", antes="b.flac"))
        self.assertEqual(RECIBIDO, [{"nombre": "a.flac", "antes": "b.flac"}])

    def test_si_la_web_no_contesta_la_copia_sigue(self):
        with self.con("http://127.0.0.1:9"):
            self.assertEqual(self.m.seleccion_dj(["a.flac"]), {"estado": "", "r": None})
            self.assertIn("error", self.m.decidir_dj("/mix/a.flac", True))


if __name__ == "__main__":
    unittest.main()
