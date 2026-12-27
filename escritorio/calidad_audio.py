"""Calidad de un fichero de audio con ffmpeg (solo lee; nunca modifica nada).

Lo usan el diálogo de mover_mix_playerctl.py (panel de calidad y versiones) y
revisar_calidad_mix.py (revisión de toda Mix). Ideas tomadas de dj-hub
(https://github.com/sdecandelario/dj-hub): hash del audio sin etiquetas, errores de
decodificación, energía por encima de 16/19,5 kHz para cazar transcodificaciones y
volumen de las partes fuertes (percentil 95 de la sonoridad a corto plazo).

Los resultados se guardan en una caché sqlite por (ruta, tamaño, fecha de modificación).
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading

VERSION = 1  # subir si cambia lo que se mide: invalida la caché
CACHE = os.path.expanduser(os.environ.get("CALIDAD_CACHE", "~/.cache/mover_mix/calidad.sqlite"))
AUDIO_EXTS = ('.mp3', '.flac', '.m4a', '.wav', '.aiff', '.aif', '.ogg', '.opus', '.wma', '.ape', '.wv')
LOSSLESS = {'flac', 'alac', 'wavpack', 'ape', 'tta'} | {f'pcm_{x}' for x in
                                                        ('s16le', 's24le', 's32le', 's16be', 's24be', 's32be', 'f32le')}
TIMEOUT = 20 * 60

# Umbrales (calibrados con ficheros reales de Mix; ver revisar_calidad_mix.py --calibrar)
CORTE_SEGUNDOS = 2.0      # decodifica menos que lo que dice la cabecera: cortada
# Transcodificaciones: «escalón» = cuánto más cae la energía por encima de 19,5 kHz que por
# encima de 16 kHz. En 48 FLAC reales de Mix iba de 2 a 20 dB; un FLAC sacado de un MP3 de
# 128 da 30, el MP3 de 128 da 40. Uno sacado de un MP3 de 320 o V0 no se distingue (ni se oye).
ESCALON_SOSPECHOSO = 25
ESCALON_SEGURO = 35
HF19_MINIMO = 65          # y además casi nada por encima de 19,5 kHz (dB bajo la señal)
BITRATE_BAJO = 192        # kbps de un lossy por debajo de lo que se considera aceptable
VOLUMEN_GAP_LU = 4.0      # diferencia de volumen que cuenta entre versiones o frente a su carpeta

_lock = threading.Lock()


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 1, '', f'{args[0]}: tiempo agotado')


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ── caché ─────────────────────────────────────────────────────────────────────

def _db():
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    con = sqlite3.connect(CACHE, timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS calidad (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, "
                "version INTEGER, md5 TEXT, data TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS etiquetas (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, data TEXT)")
    return con


def etiquetas(path):
    """{'artist', 'title', 'album'} con mutagen, guardadas en caché (por NFS leerlas cuesta)."""
    try:
        size, mtime = _stat(path)
    except OSError:
        return {}
    with _lock:
        con = _db()
        row = con.execute("SELECT size, mtime, data FROM etiquetas WHERE path = ?", (path,)).fetchone()
        con.close()
    if row and row[0] == size and abs(row[1] - mtime) < 1:
        return json.loads(row[2])
    try:
        import mutagen
        t = (mutagen.File(path, easy=True) or {}).tags or {}
        first = lambda *ks: next((str(t[k][0]) for k in ks if t.get(k)), '')
        data = {'artist': first('artist', 'albumartist'), 'title': first('title'), 'album': first('album')}
    except Exception:
        data = {}
    with _lock:
        con = _db()
        con.execute("INSERT OR REPLACE INTO etiquetas VALUES (?, ?, ?, ?)", (path, size, mtime, json.dumps(data)))
        con.commit()
        con.close()
    return data


def _stat(path):
    st = os.stat(path)
    return st.st_size, st.st_mtime


def _cached(path, need_full):
    try:
        size, mtime = _stat(path)
    except OSError:
        return None, None, None
    with _lock:
        con = _db()
        row = con.execute("SELECT size, mtime, version, md5, data FROM calidad WHERE path = ?", (path,)).fetchone()
        con.close()
    if row and row[0] == size and abs(row[1] - mtime) < 1 and row[2] == VERSION:
        data = json.loads(row[4]) if row[4] else None
        if row[3] and (data or not need_full):
            return row[3], data, (size, mtime)
    return None, None, (size, mtime)


def _store(path, stat, md5, data):
    with _lock:
        con = _db()
        con.execute("INSERT OR REPLACE INTO calidad VALUES (?, ?, ?, ?, ?, ?)",
                    (path, stat[0], stat[1], VERSION, md5, json.dumps(data) if data else None))
        con.commit()
        con.close()


# ── medidas ───────────────────────────────────────────────────────────────────

def _audio_md5(path):
    """MD5 del audio codificado (sin etiquetas): dos copias con distinto nombre o etiquetas
    dan lo mismo; una conversión o una versión distinta, no."""
    p = _run(['ffmpeg', '-nostdin', '-v', 'error', '-i', path, '-map', '0:a:0', '-c', 'copy', '-f', 'md5', '-'])
    m = re.search(r'MD5=([0-9a-f]{32})', p.stdout + p.stderr)
    return m.group(1) if m else None


def audio_md5(path):
    md5, _, stat = _cached(path, need_full=False)
    if md5 or stat is None:
        return md5
    md5 = _audio_md5(path)
    if md5:
        _, data, _ = _cached(path, need_full=True)
        _store(path, stat, md5, data)
    return md5


def mismo_audio(md5, prefijo):
    """Ficheros ya analizados bajo «prefijo» (p. ej. Mix) con el mismo audio que md5."""
    with _lock:
        con = _db()
        rows = con.execute("SELECT path FROM calidad WHERE md5 = ? AND path LIKE ?",
                           (md5, prefijo.rstrip('/') + '/%')).fetchall()
        con.close()
    return [r[0] for r in rows if os.path.isfile(r[0])]


def _probe(path):
    p = _run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path])
    try:
        info = json.loads(p.stdout or '{}')
    except ValueError:
        info = {}
    fmt = info.get('format', {})
    a = next((s for s in info.get('streams', []) if s.get('codec_type') == 'audio'), {})
    br = _num(a.get('bit_rate')) or _num(fmt.get('bit_rate'))
    return {
        'codec': a.get('codec_name', ''),
        'sample_rate': int(_num(a.get('sample_rate')) or 0),
        'bits': int(_num(a.get('bits_per_raw_sample')) or _num(a.get('bits_per_sample')) or 0),
        'bitrate_kbps': round(br / 1000) if br else None,
        'duracion': _num(a.get('duration')) or _num(fmt.get('duration')),
        'probe_error': p.stderr.strip()[-500:] if p.returncode else '',
    }


def _medir(path, duracion):
    """Una sola decodificación: sonoridad EBU R128 (integrada, rango, pico real y la de
    cada 3 s), energía por encima de 16 y 19,5 kHz y errores del decodificador."""
    hp = lambda f: ','.join([f'highpass=f={f}:poles=2'] * 3)
    graph = ('[0:a:0]asplit=2[l][h];[l]ebur128=peak=true:framelog=info[lo];'
             '[h]aformat=channel_layouts=mono,asplit=3[a][b][c];'
             f'[b]{hp(16000)}[b2];[c]{hp(19500)}[c2];'
             '[a][b2][c2]amerge=inputs=3,astats=measure_overall=none:measure_perchannel=RMS_level[ho]')
    p = _run(['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-i', path, '-filter_complex', graph,
              '-map', '[lo]', '-f', 'null', '-', '-map', '[ho]', '-f', 'null', '-'])
    err = p.stderr
    res = {}
    # Errores: solo líneas «[componente @ ...]» que no sean de los filtros
    res['errores'] = [l.strip() for l in err.splitlines()
                      if l.lstrip().startswith('[') and 'Parsed_' not in l
                      and re.search(r'(?i)\b(error|invalid|corrupt|overread|truncat|lost sync)', l)][:20]
    if p.returncode and not res['errores']:
        res['errores'] = [l for l in err.strip().splitlines()[-3:]]
    frames = re.findall(r't:\s*([\d.]+).*?M:\s*(-?[\d.]+)\s+S:\s*(-?[\d.]+)', err)
    # El tiempo decodificado sale de todas las líneas, también las de silencio digital (M: nan)
    tiempos = re.findall(r'\] t:\s*([\d.]+)', err)
    res['decodificado'] = float(tiempos[-1]) + 0.1 if tiempos else None
    res['falta_ok'] = True
    short = sorted(float(s) for _, m, s in frames if float(m) > -70 and float(s) > -70)
    res['lufs_fuerte'] = round(short[min(len(short) - 1, int(0.95 * len(short)))], 1) if short else None
    summary = err[err.rfind('Summary:'):] if 'Summary:' in err else ''
    g = lambda pat: _num((re.search(pat, summary) or [None, None])[1])
    res['lufs'] = g(r'I:\s*(-?[\d.]+)\s*LUFS')
    res['lra'] = g(r'LRA:\s*(-?[\d.]+)\s*LU')
    res['pico_real'] = g(r'Peak:\s*(-?[\d.]+)\s*dBFS')
    levels = []
    for line in err.splitlines():
        if 'RMS level dB' in line:
            v = _num(line.rsplit(':', 1)[1])
            levels.append(v if v is not None else -math.inf)
    if len(levels) == 3 and math.isfinite(levels[0]):
        gap = lambda v: round(levels[0] - v, 1) if math.isfinite(v) else 150.0
        res['hf16'], res['hf19'] = gap(levels[1]), gap(levels[2])
    else:
        res['hf16'] = res['hf19'] = None
    if duracion and res['decodificado'] is not None:
        res['falta'] = round(duracion - res['decodificado'], 1)
    return res


def _decodificado(path):
    """Segundos que se decodifican de verdad (decodificación rápida, sin filtros)."""
    p = _run(['ffmpeg', '-nostdin', '-v', 'error', '-stats', '-i', path, '-map', '0:a:0', '-f', 'null', '-'])
    t = re.findall(r'time=(\d+):(\d+):([\d.]+)', p.stderr)
    return int(t[-1][0]) * 3600 + int(t[-1][1]) * 60 + float(t[-1][2]) if t else None


def analizar(path, usar_cache=True):
    """Todo lo que se mide de un fichero (dict). Lento la primera vez (una decodificación)."""
    path = os.path.realpath(path)
    md5, data, stat = _cached(path, need_full=True) if usar_cache else (None, None, None)
    if data:
        # Caché de antes de corregir el silencio final: rehacer solo la medida de duración
        if (data.get('falta') or 0) > CORTE_SEGUNDOS and not data.get('falta_ok'):
            dec = _decodificado(path)
            if dec is not None:
                data['decodificado'], data['falta'] = dec, round((data.get('duracion') or dec) - dec, 1)
            data['falta_ok'] = True
            _store(path, stat, md5, data)
        data['problemas'] = problemas(data)  # los umbrales pueden haber cambiado
        return data
    if stat is None:
        try:
            stat = _stat(path)
        except OSError as e:
            return {'path': path, 'problemas': [('error', f"No se puede leer: {e}")]}
    data = {'path': path, 'size': stat[0]}
    data.update(_probe(path))
    data.update(_medir(path, data.get('duracion')))
    data['lossless'] = data['codec'] in LOSSLESS
    data['problemas'] = problemas(data)
    md5 = md5 or _audio_md5(path)
    data['md5'] = md5
    _store(path, stat, md5, data)
    return data


def problemas(d):
    """[(tipo, texto)] de lo que está mal en el propio fichero (sin compararlo con otros).
    tipo: error, cortada, transcode, calidad."""
    out = []
    if d.get('probe_error') and not d.get('codec'):
        out.append(('error', f"no es audio válido: {d['probe_error'].splitlines()[0][:120]}"))
    if d.get('errores') and d.get('codec'):
        out.append(('error', f"{len(d['errores'])} errores al decodificar (p. ej. {d['errores'][0][:90]})"))
    if (d.get('falta') or 0) > CORTE_SEGUNDOS:
        out.append(('cortada', f"cortada: la cabecera dice {fmt_dur(d['duracion'])} pero solo suenan "
                               f"{fmt_dur(d['decodificado'])}"))
    hf16, hf19 = d.get('hf16'), d.get('hf19')
    escalon = (hf19 - hf16) if hf16 is not None and hf19 is not None else None
    cortado = escalon is not None and escalon >= ESCALON_SOSPECHOSO and hf19 >= HF19_MINIMO
    if d.get('lossless') and cortado:
        seguro = escalon >= ESCALON_SEGURO
        out.append(('transcode', f"{d['codec'].upper()} {'falso' if seguro else 'sospechoso'}: corte brusco entre "
                                 f"16 y 19,5 kHz ({escalon:.0f} dB), típico de un MP3/AAC convertido"))
    elif not d.get('lossless') and d.get('bitrate_kbps'):
        if cortado and d['bitrate_kbps'] >= 256:
            out.append(('transcode', f"{d['bitrate_kbps']} kbps pero cortado como uno de 128-192: recodificado"))
        elif d['bitrate_kbps'] < BITRATE_BAJO:
            out.append(('calidad', f"{d.get('codec', '').upper()} a {d['bitrate_kbps']} kbps"))
    return out


def fmt_dur(s):
    if s is None:
        return "?"
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def resumen(d):
    """Una línea: «FLAC 16/44 · 6:12 · −8.1 LUFS (fuerte −6.9) · pico +0.3»."""
    parts = []
    codec = (d.get('codec') or '?').upper()
    if d.get('lossless'):
        sr = d.get('sample_rate') or 0
        parts.append(f"{codec} {d.get('bits') or '?'}/{sr / 1000:g}" if sr else codec)
    else:
        parts.append(f"{codec} {d['bitrate_kbps']} kbps" if d.get('bitrate_kbps') else codec)
    parts.append(fmt_dur(d.get('duracion')))
    if d.get('lufs') is not None:
        loud = f" (fuerte {d['lufs_fuerte']:+.1f})" if d.get('lufs_fuerte') is not None else ""
        parts.append(f"{d['lufs']:+.1f} LUFS{loud}")
    if d.get('pico_real') is not None:
        parts.append(f"pico {d['pico_real']:+.1f}")
    return " · ".join(parts)


def volumen(d):
    """Lo que se compara entre versiones: el volumen de las partes fuertes (una intro larga
    y floja no engaña), o la sonoridad integrada si no hay."""
    return d.get('lufs_fuerte') if d.get('lufs_fuerte') is not None else d.get('lufs')


def mejor(a, b):
    """True si «a» es claramente mejor que «b» como fichero (para proponer sustituciones)."""
    grave = lambda d: sum(1 for t, _ in d.get('problemas', []) if t in ('error', 'cortada', 'transcode'))
    if grave(a) != grave(b):
        return grave(a) < grave(b)
    if a.get('lossless') != b.get('lossless'):
        return bool(a.get('lossless'))
    va, vb = volumen(a), volumen(b)
    return va is not None and vb is not None and va - vb >= VOLUMEN_GAP_LU


if __name__ == '__main__':
    import sys
    for f in [a for a in sys.argv[1:] if not a.startswith('--')]:
        d = analizar(f, usar_cache='--sin-cache' not in sys.argv)
        print(os.path.basename(f))
        print("  ", resumen(d), f"· hf16 {d.get('hf16')} hf19 {d.get('hf19')} · md5 {d.get('md5')}")
        for t, txt in d.get('problemas', []):
            print(f"   [{t}] {txt}")
