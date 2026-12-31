"""API de mover_mix (para el móvil o el PC). Requiere MOVER_MIX_TOKEN."""
import hashlib
import hmac
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel

from mover import PENDIENTES, UPLOADS, Mover, MoverError, is_upload

TOKEN = os.environ.get("MOVER_MIX_TOKEN", "")
app = FastAPI(title="mover_mix", docs_url=None, redoc_url=None, openapi_url=None)

# Una sola operación a la vez: todas reescriben los .m3u de Mix
LOCK = threading.Lock()
JOBS = {}
threading.Thread(target=PENDIENTES.bucle, name="pendientes", daemon=True).start()


def auth(x_token: str = Header(default="")):
    if not TOKEN or not hmac.compare_digest(x_token, TOKEN):
        raise HTTPException(401, "token")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/analyze", dependencies=[Depends(auth)])
def analyze(id: Optional[str] = None, path: Optional[str] = None, length: Optional[float] = None,
            cue: Optional[int] = Query(default=None), artist: Optional[str] = None,
            title: Optional[str] = None, album: Optional[str] = None, date: Optional[str] = None,
            label: Optional[str] = None, pending: bool = False):
    """pending: la canción aún se está subiendo desde el PC; se analiza con las etiquetas que
    manda (sin cue) para que el diálogo no espere a la subida."""
    try:
        if pending:
            return Mover().analyze_tags({'artist': artist or '', 'title': title or '', 'album': album or '',
                                         'date': date or '', 'label': label or '', 'length': length,
                                         'filename': os.path.basename(path or '')})
        return Mover().analyze(id, length=length, cue_choice=cue, path=path, artist=artist, title=title,
                               album=album)
    except MoverError as e:
        raise HTTPException(400, str(e))


# ── subidas: canciones que solo están en los discos del PC. El cliente sube el audio
#    (y su .cue o carátula a la misma carpeta, con dir=) y usa la ruta devuelta en
#    /api/analyze y /api/move. La carpeta se borra al copiar a Mix, o al día siguiente.

UPLOAD_MAX = int(os.environ.get("UPLOAD_MAX_MB", "2048")) * 1024 * 1024


def _purge_uploads(max_age=86400):
    if not os.path.isdir(UPLOADS):
        return
    for d in os.listdir(UPLOADS):
        full = os.path.join(UPLOADS, d)
        try:
            if time.time() - os.path.getmtime(full) > max_age:
                shutil.rmtree(full, ignore_errors=True)
        except OSError:
            pass


@app.post("/api/upload", dependencies=[Depends(auth)])
async def upload(request: Request, name: str, dir: Optional[str] = None, size: Optional[int] = None):
    """size: tamaño del fichero en el PC; si no llega entero, se borra y da error. Devuelve el
    SHA-256 de lo recibido para que el PC lo compare con el suyo."""
    name = os.path.basename(name.replace("\\", "/")).strip()
    if not name or name.startswith("."):
        raise HTTPException(400, "nombre de fichero no válido")
    if dir is None:
        _purge_uploads()
        dir = uuid.uuid4().hex
    elif not re.fullmatch(r"[0-9a-f]{32}", dir) or not os.path.isdir(os.path.join(UPLOADS, dir)):
        raise HTTPException(400, "carpeta de subida desconocida")
    folder = os.path.join(UPLOADS, dir)
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, name)
    received = 0
    digest = hashlib.sha256()
    try:
        with open(dest, "wb") as fh:
            async for chunk in request.stream():
                received += len(chunk)
                if received > UPLOAD_MAX:
                    raise HTTPException(413, "fichero demasiado grande")
                digest.update(chunk)
                fh.write(chunk)
        if size is not None and received != size:
            raise HTTPException(400, f"subida incompleta: llegaron {received} de {size} bytes")
    except BaseException:
        if os.path.exists(dest):
            os.remove(dest)
        # Subida cortada por el cliente (cancelada) en su primer fichero: nadie conoce la carpeta
        try:
            os.rmdir(folder)
        except OSError:
            pass
        raise
    return {"dir": dir, "path": dest, "size": received, "sha256": digest.hexdigest()}


@app.get("/api/lookup", dependencies=[Depends(auth)])
def lookup(artist: str = "", title: str = "", album: str = "", length: Optional[float] = None):
    """Antes de subir: si Navidrome ya tiene la canción, ruta de la biblioteca y copias en Mix."""
    return Mover().lookup(artist, title, album, length)


@app.delete("/api/upload/{dir}", dependencies=[Depends(auth)])
def delete_upload(dir: str):
    """El cliente canceló (o falló) antes de copiar: borrar la subida ya, sin esperar al día."""
    if not re.fullmatch(r"[0-9a-f]{32}", dir):
        raise HTTPException(400, "carpeta de subida desconocida")
    # Si se está copiando ahora mismo se deja: execute() la borra al terminar
    if any(j.get('upload') == dir and j['state'] in ('queued', 'running') for j in JOBS.values()):
        return {"deleted": False}
    folder = os.path.join(UPLOADS, dir)
    existed = os.path.isdir(folder)
    shutil.rmtree(folder, ignore_errors=True)
    return {"deleted": existed}


@app.get("/api/pendientes", dependencies=[Depends(auth)])
def pendientes():
    """Canciones ya copiadas a las que les falta la fecha original o la carátula."""
    return PENDIENTES.lista()


class SustituirRequest(BaseModel):
    mix: str                      # ruta relativa a Mix de la canción a cambiar
    path: str                     # copia nueva (biblioteca, temp o una subida)


def _run_sustituir(job_id, req: SustituirRequest):
    job = JOBS[job_id]
    log = job['log'].append
    with LOCK:
        job['state'] = 'running'
        try:
            job['messages'] = Mover(log=log).sustituir(req.mix, req.path)
            job['state'] = 'done'
        except MoverError as e:
            job['state'], job['error'] = 'error', str(e)
        except Exception as e:
            job['state'], job['error'] = 'error', f"{type(e).__name__}: {e}"
            log(traceback.format_exc())
        job['finished'] = time.time()


@app.post("/api/sustituir", dependencies=[Depends(auth)])
def sustituir(req: SustituirRequest):
    upload = None
    if is_upload(req.path):
        upload = os.path.basename(os.path.dirname(os.path.realpath(req.path)))
    job_id = _new_job(folder=os.path.dirname(req.mix), upload=upload)
    threading.Thread(target=_run_sustituir, args=(job_id, req), daemon=True).start()
    return {'job': job_id}


class MoveRequest(BaseModel):
    id: Optional[str] = None      # id de Navidrome (móvil)
    path: Optional[str] = None    # o ruta (PC)
    folder: str
    comment: str = ""
    obsession: bool = False
    action: Optional[str] = None  # obsoleto: «move» solo se acepta si la canción ya está en Mix
    length: Optional[float] = None
    cue: Optional[int] = None
    dj: Optional[bool] = None     # ¿entra en la selección DJ? None = sin decidir (SELECCION_DJ_URL)


def _new_job(**extra):
    for k in [k for k, j in JOBS.items() if j.get('finished') and time.time() - j['finished'] > 86400]:
        JOBS.pop(k, None)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = {'state': 'queued', 'messages': [], 'error': None, 'log': [], 'folder': None, **extra}
    return job_id


def _run(job_id, req: MoveRequest):
    job = JOBS[job_id]
    log = job['log'].append
    with LOCK:
        job['state'] = 'running'
        try:
            job['messages'] = Mover(log=log).execute(req.id, req.folder, req.comment, req.obsession,
                                                     req.action, req.length, req.cue, path=req.path, dj=req.dj)
            job['state'] = 'done'
        except MoverError as e:
            job['state'], job['error'] = 'error', str(e)
        except Exception as e:
            job['state'], job['error'] = 'error', f"{type(e).__name__}: {e}"
            log(traceback.format_exc())
        job['finished'] = time.time()


@app.post("/api/move", dependencies=[Depends(auth)])
def move(req: MoveRequest):
    if not (req.id or req.path):
        raise HTTPException(400, "Falta la canción (id o ruta)")
    upload = None
    if req.path and is_upload(req.path):
        upload = os.path.basename(os.path.dirname(os.path.realpath(req.path)))
    job_id = _new_job(folder=req.folder, upload=upload)
    threading.Thread(target=_run, args=(job_id, req), daemon=True).start()
    return {'job': job_id}


@app.get("/api/jobs/{job_id}", dependencies=[Depends(auth)])
def job(job_id: str):
    j = JOBS.get(job_id)
    if not j:
        raise HTTPException(404, "trabajo desconocido")
    return {k: j[k] for k in ('state', 'messages', 'error', 'folder')} | {'log': j['log'][-20:]}


# ── vvmm (opcional): post de blog del disco que suena con el script vvmm
#    (https://github.com/volteret4/vvmm), montado en VVMM_DIR. Sin vista previa ni Spotify.

VVMM_DIR = os.environ.get("VVMM_DIR", "/vvmm")
VVMM_LOCK = threading.Lock()


class VvmmRequest(BaseModel):
    artist: str
    album: str = ""
    title: str
    tags: str


def _run_vvmm(job_id, req: VvmmRequest):
    job = JOBS[job_id]
    with VVMM_LOCK:
        job['state'] = 'running'
        cmd = ["python3", "main.py", "--no-preview", "--no-spotify", "--artist", req.artist,
               "--album", req.album, "--title", req.title, "--tags", req.tags]
        try:
            r = subprocess.run(cmd, cwd=VVMM_DIR, capture_output=True, text=True, timeout=1200,
                               stdin=subprocess.DEVNULL)
            out = (r.stdout + "\n" + r.stderr).strip().splitlines()
            job['log'] = out[-60:]
            keep = [l.split(" - ", 2)[-1] for l in out
                    if any(k in l for k in ("Post creado", "Archivo:", "Cambios subidos", "Error", "advertencias"))]
            job['messages'] = keep[-6:] or out[-3:]
            if r.returncode:
                job['state'], job['error'] = 'error', (keep[-1] if keep else f"vvmm salió con {r.returncode}")
            else:
                job['state'] = 'done'
        except subprocess.TimeoutExpired:
            job['state'], job['error'] = 'error', "vvmm: tiempo agotado (20 min)"
        except Exception as e:
            job['state'], job['error'] = 'error', f"{type(e).__name__}: {e}"
        job['finished'] = time.time()


@app.post("/api/vvmm", dependencies=[Depends(auth)])
def vvmm(req: VvmmRequest):
    if not os.path.isfile(os.path.join(VVMM_DIR, "main.py")):
        raise HTTPException(501, f"vvmm no está instalado en {VVMM_DIR}")
    if not req.tags.split():
        raise HTTPException(400, "Faltan los tags")
    job_id = _new_job(folder=f"vvmm: {req.artist} - {req.album or req.title}")
    threading.Thread(target=_run_vvmm, args=(job_id, req), daemon=True).start()
    return {'job': job_id}


# ── web de la revisión de calidad de Mix (revision.py)
from revision import crear_router  # noqa: E402

app.include_router(crear_router(auth, LOCK, JOBS, _new_job))
