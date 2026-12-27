"""Web de la revisión de calidad de Mix (escritorio/revisar_calidad_mix.py). Se publica con SWAG + tinyauth, que añade el X-Token.

  GET  /revision/              la revisión (de Mix/.mover_mix/revision_calidad.json)
  GET  /revision/audio?p=      el audio de Mix o de una copia, para escucharlo
  POST /revision/actualizar    modo=nuevas (solo lo nuevo o cambiado) o todo
  POST /revision/sustituir     {mix, path}: cambia la canción y la revisa de nuevo
  GET  /revision/jobs/{id}
"""
import mimetypes
import os
import sys
import threading
import time
import traceback

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

from mover import LIBRARY_ROOTS, MIX, Mover, MoverError

CODE = os.environ.get("REVISION_CODE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "escritorio"))
# Mix en la ruta de pepecono: así la caché de análisis vale para el cron y para la web
REVISION_MIX = os.environ.get("REVISION_MIX", "/mnt/NFS/moode/Mixxx")
EXTRA = [p for p in os.environ.get("REVISION_EXTRA", "").split(":") if p]
WORKERS = int(os.environ.get("REVISION_WORKERS", "2"))
MEDIA = {'.flac': 'audio/flac', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.ogg': 'audio/ogg',
         '.opus': 'audio/ogg', '.wav': 'audio/wav', '.aiff': 'audio/aiff', '.aif': 'audio/aiff'}


def _rcm():
    if CODE not in sys.path:
        sys.path.insert(0, CODE)
    import revisar_calidad_mix
    return revisar_calidad_mix


def crear_router(auth, lock, jobs, new_job):
    r = APIRouter(prefix="/revision", dependencies=[Depends(auth)])

    @r.get("", include_in_schema=False)
    def sin_barra():
        return RedirectResponse("/revision/")

    @r.get("/", response_class=HTMLResponse)
    def pagina():
        rcm = _rcm()
        res = rcm.leer_datos(REVISION_MIX)
        if not res:
            res = {'fecha': 'todavía sin revisar', 'mix': REVISION_MIX, 'total': 0, 'filas': []}
        return rcm.pagina(res, web=True)

    @r.get("/audio")
    def audio(p: str):
        real = os.path.realpath(p)
        roots = [os.path.realpath(x) for x in [REVISION_MIX, MIX, *LIBRARY_ROOTS.values(), *EXTRA]]
        if not any(real.startswith(x + os.sep) for x in roots) or not os.path.isfile(real):
            raise HTTPException(404, "no encontrado")
        ext = os.path.splitext(real)[1].lower()
        return FileResponse(real, media_type=MEDIA.get(ext) or mimetypes.guess_type(real)[0]
                            or 'application/octet-stream')

    def _job(job_id, trabajo):
        job = jobs[job_id]
        job['state'] = 'running'
        try:
            job['messages'] = trabajo(job['log'].append) or []
            job['state'] = 'done'
        except MoverError as e:
            job['state'], job['error'] = 'error', str(e)
        except Exception as e:
            job['state'], job['error'] = 'error', f"{type(e).__name__}: {e}"
            job['log'].append(traceback.format_exc())
        job['finished'] = time.time()

    def _actualizar(modo, solo=(), log=print):
        res = _rcm().actualizar(REVISION_MIX, modo, solo=solo, extra=EXTRA or None, workers=WORKERS, log=log)
        con = sum(1 for f in res['filas'] if f['propuestas'])
        return [f"{len(res['filas'])} para revisar, {con} con otra copia mejor"]

    @r.post("/actualizar")
    def actualizar(modo: str = "nuevas"):
        if modo not in ("nuevas", "todo"):
            raise HTTPException(400, "modo: nuevas o todo")
        if any(j.get('revision') and j['state'] in ('queued', 'running') for j in jobs.values()):
            raise HTTPException(409, "ya hay una actualización en marcha")
        job_id = new_job(revision=modo)
        threading.Thread(target=_job, args=(job_id, lambda log: _actualizar(modo, log=log)), daemon=True).start()
        return {'job': job_id}

    class Sustituir(BaseModel):
        mix: str
        path: str

    @r.post("/sustituir")
    def sustituir(req: Sustituir):
        def trabajo(log):
            with lock:  # como el resto de operaciones que tocan Mix y sus .m3u
                msg, nuevo = Mover(log=log).sustituir(req.mix, req.path)
            # La nueva se revisa al momento: si aún tiene problemas sigue en la lista
            _actualizar("nuevas", solo=[os.path.join(REVISION_MIX, nuevo)], log=log)
            return [msg, nuevo]
        job_id = new_job(folder=os.path.dirname(req.mix))
        threading.Thread(target=_job, args=(job_id, trabajo), daemon=True).start()
        return {'job': job_id}

    @r.get("/jobs/{job_id}")
    def job(job_id: str):
        j = jobs.get(job_id)
        if not j:
            raise HTTPException(404, "trabajo desconocido")
        return {k: j[k] for k in ('state', 'messages', 'error')} | {'log': j['log'][-5:]}

    return r
