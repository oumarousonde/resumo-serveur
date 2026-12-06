import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlparse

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
_jobs = {}
_lock = threading.Lock()

# --- Relais Groq : le navigateur envoie le son ici, le serveur le transmet à Groq (utile si le navigateur ne peut pas appeler Groq lui-même) ---
GROQ_URL = os.environ.get("GROQ_URL", "https://api.groq.com/openai/v1/audio/transcriptions")
MAX_RELAY_BYTES = 26 * 1024 * 1024   # Groq refuse plus de 25 Mo par fichier (+ marge pour les champs du formulaire)
MAX_RELAYS = 3                       # transmissions en même temps au maximum
RELAY_TTL = 200                      # une place bloquée est libérée d'office après 200 s
_relays = {}
app.config["MAX_CONTENT_LENGTH"] = MAX_RELAY_BYTES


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


def take_relay():
    now = time.time()
    with _lock:
        for k in [k for k, t in _relays.items() if now - t > RELAY_TTL]:
            del _relays[k]
        if len(_relays) >= MAX_RELAYS:
            return None
        k = uuid.uuid4().hex
        _relays[k] = now
        return k


def free_relay(k):
    with _lock:
        _relays.pop(k, None)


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
        if request.method == "OPTIONS":
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "X-Groq-Key, Content-Type"
            resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


@app.errorhandler(413)
def too_big(_e):
    return jsonify(error="Fichier trop gros (25 Mo maximum par morceau)."), 413


@app.get("/")
def home():
    return "Résumo serveur OK"


@app.post("/groq/transcribe")
def groq_transcribe():
    """Transmet un morceau de son à Groq avec la clé Groq de l'utilisateur (X-Groq-Key). La clé n'est ni enregistrée ni écrite dans les journaux."""
    key = request.headers.get("X-Groq-Key", "").strip()
    if not key.startswith("gsk_") or len(key) > 200:
        return jsonify(error="Clé Groq manquante ou invalide."), 400
    ctype = request.headers.get("Content-Type", "")
    if not ctype.startswith("multipart/form-data"):
        return jsonify(error="Envoi invalide."), 400
    slot = take_relay()
    if slot is None:
        return jsonify(error="Relais occupé, réessaie dans quelques secondes."), 503
    try:
        body = request.get_data()
        req = urllib.request.Request(
            GROQ_URL,
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": ctype,
                "User-Agent": "Resumo-relay/1.0",
                "Accept": "application/json, text/plain",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=170) as r:
                return Response(r.read(), status=r.status, content_type=r.headers.get("Content-Type", "text/plain"))
        except urllib.error.HTTPError as e:
            return Response(e.read(), status=e.code, content_type=e.headers.get("Content-Type", "application/json"))
        except (urllib.error.URLError, TimeoutError, OSError):
            return jsonify(error="Groq ne répond pas depuis le serveur."), 502
    finally:
        free_relay(slot)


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
