import os
import shutil
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

import requests
import yt_dlp
from flask import Flask, Response, jsonify, request, send_file

app = Flask(__name__)

# Le site autorisé à utiliser ce serveur
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://resumo-green.vercel.app")
# Seuls ces sites sont acceptés (évite que le serveur serve à autre chose)
ALLOWED_HOSTS = ("facebook.com", "fb.watch", "fb.com", "tiktok.com")
MAX_BYTES = 300 * 1024 * 1024  # 300 Mo maximum par téléchargement
MAX_JOBS = 3          # téléchargements en même temps au maximum
JOB_TTL = 330         # une place bloquée est libérée d'office après 5,5 min

# Relais Groq : quand le navigateur ne peut pas appeler Groq directement, l'appli envoie le son ici,
# et c'est ce serveur qui le transmet à Groq. La clé Groq de la personne n'est ni enregistrée ni écrite dans les journaux.
GROQ_URL = os.environ.get("GROQ_URL", "https://api.groq.com/openai/v1/audio/transcriptions")
GROQ_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")   # seuls ces modèles sont acceptés
GROQ_FORMATS = ("text", "json", "verbose_json")
GROQ_MAX = 25 * 1024 * 1024    # Groq refuse plus de 25 Mo par fichier
app.config["MAX_CONTENT_LENGTH"] = GROQ_MAX + 1024 * 1024
_jobs = {}
_lock = threading.Lock()


def take_slot():
    now = time.time()
    with _lock:
        for k in [k for k, t in _jobs.items() if now - t > JOB_TTL]:
            del _jobs[k]
        if len(_jobs) >= MAX_JOBS:
            return None
        k = uuid.uuid4().hex
        _jobs[k] = now
        return k


def free_slot(k):
    with _lock:
        _jobs.pop(k, None)


def host_ok(url):
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    h = u.hostname.lower()
    return any(h == d or h.endswith("." + d) for d in ALLOWED_HOSTS)


@app.after_request
def cors(resp):
    origin = request.headers.get("Origin", "")
    if origin == ALLOWED_ORIGIN or origin.startswith("http://localhost"):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Expose-Headers"] = "Retry-After"
        if request.method == "OPTIONS":
            # « Pré-vérification » que le navigateur fait avant d'envoyer la clé Groq dans l'en-tête X-Groq-Key
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "X-Groq-Key, Content-Type"
            resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


@app.errorhandler(413)
def too_big(_):
    return jsonify(error="Fichier trop lourd pour Groq (25 Mo au maximum)."), 413


@app.get("/")
def home():
    return "Résumo serveur OK"


@app.post("/groq/transcribe")
def groq_transcribe():
    key = request.headers.get("X-Groq-Key", "").strip()
    if not key:
        return jsonify(error="Clé Groq manquante."), 401
    f = request.files.get("file")
    if f is None:
        return jsonify(error="Aucun fichier reçu."), 400
    model = request.form.get("model", GROQ_MODELS[0])
    fmt = request.form.get("response_format", "text")
    if model not in GROQ_MODELS or fmt not in GROQ_FORMATS:
        return jsonify(error="Réglage non pris en charge."), 400
    try:
        temperature = min(max(float(request.form.get("temperature", "0")), 0.0), 1.0)
    except ValueError:
        temperature = 0.0
    slot = take_slot()
    if slot is None:
        return jsonify(error="Serveur occupé, réessaie dans une minute."), 503
    try:
        up = requests.post(
            GROQ_URL,
            headers={"Authorization": "Bearer " + key},
            files={"file": (f.filename or "audio.mp3", f.stream, f.mimetype or "application/octet-stream")},
            data={"model": model, "response_format": fmt, "temperature": str(temperature)},
            timeout=(10, 240),
        )
    except requests.Timeout:
        return jsonify(error="Groq ne répond pas (délai dépassé)."), 504
    except requests.RequestException:
        return jsonify(error="Le serveur n'arrive pas à joindre Groq."), 502
    finally:
        free_slot(slot)

    ctype = up.headers.get("Content-Type", "text/plain").split(";")[0].strip().lower()
    if up.status_code >= 400 and ctype != "application/json":
        # Réponse d'erreur qui n'est pas du JSON (page d'un pare-feu, par exemple) : on la remplace par un message lisible
        return jsonify(error=f"Groq a répondu {up.status_code}."), up.status_code
    resp = Response(up.content, status=up.status_code, mimetype=ctype)
    if up.headers.get("Retry-After"):
        resp.headers["Retry-After"] = up.headers["Retry-After"]
    return resp


@app.get("/audio")
def audio():
    url = request.args.get("url", "").strip()
    if not host_ok(url):
        return jsonify(error="Lien non pris en charge (Facebook ou TikTok seulement)."), 400
    slot = take_slot()
    if slot is None:
        return jsonify(error="Serveur occupé, réessaie dans une minute."), 429

    tmp = tempfile.mkdtemp()
    handed_over = False
    try:
        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmp, "media.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": MAX_BYTES,
            "socket_timeout": 30,
            "retries": 2,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = os.listdir(tmp)
        if not files:
            return jsonify(error="Vidéo introuvable ou trop lourde (limite 300 Mo)."), 502
        resp = send_file(os.path.join(tmp, files[0]), as_attachment=False)
        # Nettoyage une fois la réponse envoyée
        resp.call_on_close(lambda: (shutil.rmtree(tmp, ignore_errors=True), free_slot(slot)))
        handed_over = True
        return resp
    except yt_dlp.utils.DownloadError:
        return jsonify(error="Impossible de récupérer cette vidéo (privée, supprimée, ou bloquée par le site)."), 502
    except Exception:
        return jsonify(error="Erreur du serveur."), 500
    finally:
        if not handed_over:
            shutil.rmtree(tmp, ignore_errors=True)
            free_slot(slot)
