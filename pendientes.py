"""Lo que no pudo terminarse al copiar porque Internet tardaba (fecha original, carátula).

La copia no espera: la canción queda en Mix y aquí se apunta lo que falta, en disco, para que
sobreviva a un reinicio. Un hilo lo reintenta cada vez más espaciado. Se escribe solo en las
etiquetas; el archivo no se renombra (Mixxx perdería cues y análisis)."""
import json
import os
import threading
import time

# Esperas entre intentos (s): 5 min, 30 min, 2 h, 6 h y luego una vez al día hasta sumar unos 10 días
ESPERAS = [300, 1800, 7200, 21600] + [86400] * 10


class Pendientes:
    def __init__(self, fichero, raiz, hacer):
        """hacer(ruta, tarea) -> True si ya está hecho (o no tiene arreglo), False si hay que reintentar."""
        self.fichero, self.raiz, self.hacer = fichero, raiz, hacer
        self.lock = threading.Lock()
        self.aviso = threading.Event()

    def _leer(self):
        try:
            with open(self.fichero, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _guardar(self, datos):
        os.makedirs(os.path.dirname(self.fichero), exist_ok=True)
        tmp = self.fichero + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.fichero)

    def lista(self):
        with self.lock:
            return self._leer()

    def apuntar(self, ruta, tareas):
        if not tareas:
            return
        with self.lock:
            d = self._leer()
            d[os.path.relpath(ruta, self.raiz)] = {"tareas": sorted(tareas), "intentos": 0, "proximo": 0}
            self._guardar(d)
        self.aviso.set()

    def _localizar(self, rel):
        """La canción puede haber cambiado de carpeta dentro de Mix desde que se apuntó."""
        ruta = os.path.join(self.raiz, rel)
        if os.path.isfile(ruta):
            return ruta
        nombre = os.path.basename(rel)
        return next((os.path.join(r, nombre) for r, _, fs in os.walk(self.raiz) if nombre in fs), None)

    def pasada(self, ahora=None):
        ahora = time.time() if ahora is None else ahora
        for rel, p in self.lista().items():
            if p["proximo"] > ahora:
                continue
            ruta = self._localizar(rel)
            quedan = [t for t in p["tareas"] if ruta and not self.hacer(ruta, t)]
            with self.lock:
                d = self._leer()
                if d.get(rel) != p:   # se ha vuelto a apuntar mientras tanto
                    continue
                if quedan and p["intentos"] < len(ESPERAS):
                    d[rel] = {"tareas": quedan, "intentos": p["intentos"] + 1, "proximo": ahora + ESPERAS[p["intentos"]]}
                else:
                    del d[rel]
                    print(f"Pendiente {'abandonado' if quedan else 'terminado' if ruta else 'ya no está en Mix'}: {rel}", flush=True)
                self._guardar(d)

    def bucle(self):
        while True:
            self.aviso.clear()
            try:
                self.pasada()
            except Exception as e:
                print(f"Pendientes: {type(e).__name__}: {e}", flush=True)
            self.aviso.wait(60)
