from flask import Flask, request, jsonify, send_file, Response
from flask_cors import CORS
import subprocess
import sys
from pathlib import Path
import zipfile
import time
import json
import threading
import logging
import os
import uuid

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(
    app,
    # Seul le front local peut appeler l'API (elle utilise les cookies X)
    origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    expose_headers=["X-Download-Warning", "X-File-Count"],
)

DOWNLOAD_DIR = Path.home() / "Downloads" / "twitter_media"
PROGRESS: dict = {}  # job_id → progression
PROGRESS_LOCK = threading.Lock()
ACTIVE_PROCESSES: dict[str, subprocess.Popen] = {}  # job_id → processus en cours
CANCELLED: set[str] = set()  # job_id annulés
COOKIES_PATH = "C:/Users/ASUS/Desktop/twitterX_media_down/cookies.txt"
DOWNLOAD_TIMEOUT = 300  # secondes

# Filtre gallery-dl selon le type de média
MEDIA_FILTERS: dict[str, str | None] = {
    "images": 'extension in ("jpg", "jpeg", "png", "webp")',
    # X convertit les GIFs en .mp4 : seul le champ "type" permet de les distinguer
    "videos": 'extension in ("mp4", "mov", "avi", "mkv") and type != "animated_gif"',
    "gifs":   'type == "animated_gif"',
    "all":    None,
}


# ── Helpers ────────────────────────────────────────────────────────────────────

def set_progress(job_id: str, status: str, message: str, count: int | None = None):
    with PROGRESS_LOCK:
        prev = PROGRESS.get(job_id, {})
        PROGRESS[job_id] = {
            "status":  status,
            "message": message,
            "count":   count if count is not None else prev.get("count", 0),
            "speed":   prev.get("speed", 0),
            "elapsed": prev.get("elapsed", 0),
        }


def media_files(user_dir: Path) -> list[Path]:
    """Fichiers complets du dossier (les .part sont des téléchargements interrompus)."""
    if not user_dir.exists():
        return []
    return [f for f in user_dir.rglob("*") if f.is_file() and f.suffix != ".part"]


def cleanup_progress(job_id: str, delay: int = 30):
    """Supprime l'entrée PROGRESS après un délai pour éviter les fuites mémoire."""
    def _clean():
        time.sleep(delay)
        with PROGRESS_LOCK:
            PROGRESS.pop(job_id, None)
        CANCELLED.discard(job_id)
    threading.Thread(target=_clean, daemon=True).start()


def count_files(job_id: str, user_dir: Path):
    """Thread qui compte les fichiers et calcule la vitesse pendant le téléchargement."""
    start      = time.time()
    prev_count = 0
    prev_time  = start

    while True:
        with PROGRESS_LOCK:
            status = PROGRESS.get(job_id, {}).get("status")
        if status != "downloading":
            break

        now = time.time()
        if user_dir.exists():
            count = len(media_files(user_dir))
            dt    = now - prev_time
            speed = round((count - prev_count) / dt, 1) if dt > 0 else 0

            with PROGRESS_LOCK:
                if job_id in PROGRESS:
                    PROGRESS[job_id]["count"]   = count
                    PROGRESS[job_id]["speed"]   = speed
                    PROGRESS[job_id]["elapsed"] = int(now - start)

            prev_count = count
            prev_time  = now

        time.sleep(0.5)


# ── SSE Progress ───────────────────────────────────────────────────────────────

@app.route("/progress/<job_id>")
def progress(job_id: str):
    def event_stream():
        timeout = 400
        elapsed = 0

        # Attendre que PROGRESS soit initialisé (max 5s)
        for _ in range(10):
            with PROGRESS_LOCK:
                if job_id in PROGRESS:
                    break
            time.sleep(0.5)
        else:
            yield f"data: {json.dumps({'status': 'error', 'message': 'Session introuvable'})}\n\n"
            return

        last = None
        while elapsed < timeout:
            with PROGRESS_LOCK:
                current = PROGRESS.get(job_id)

            if current != last and current is not None:
                yield f"data: {json.dumps(current)}\n\n"
                last = dict(current)

            if current and current["status"] in ["done", "error"]:
                break

            time.sleep(0.5)
            elapsed += 0.5
        else:
            yield f"data: {json.dumps({'status': 'error', 'message': 'Timeout SSE dépassé'})}\n\n"

    return Response(event_stream(), mimetype="text/event-stream")


# ── Cancel ────────────────────────────────────────────────────────────────────

@app.route("/cancel/<job_id>", methods=["POST"])
def cancel_download(job_id: str):
    CANCELLED.add(job_id)
    proc = ACTIVE_PROCESSES.get(job_id)
    if proc and proc.poll() is None:  # processus encore actif
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        logger.info(f"Processus annulé pour {job_id}")

    set_progress(job_id, "error", "Téléchargement annulé")
    cleanup_progress(job_id)
    ACTIVE_PROCESSES.pop(job_id, None)
    return jsonify({"ok": True})


# ── Download Media ─────────────────────────────────────────────────────────────

@app.route("/media", methods=["POST"])
def download_media():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Corps JSON invalide"}), 400

    username   = data.get("username", "").lstrip("@").strip().lower()
    media_type = data.get("mediaType", "all")  # "all" | "images" | "videos" | "gifs"

    if not username:
        return jsonify({"error": "username requis"}), 400

    if not username.replace("_", "").isalnum() or len(username) > 50:
        return jsonify({"error": "username invalide"}), 400

    # Un identifiant par téléchargement, même si le compte est relancé aussitôt
    try:
        job_id = str(uuid.UUID(data.get("jobId") or str(uuid.uuid4())))
    except (ValueError, AttributeError, TypeError):
        return jsonify({"error": "jobId invalide"}), 400

    if media_type not in MEDIA_FILTERS:
        return jsonify({"error": "Type de média invalide"}), 400

    if not Path(COOKIES_PATH).exists():
        return jsonify({"error": "Fichier cookies introuvable"}), 500

    # Un dossier par type de média : le ZIP ne contient que ce qui a été demandé
    target_dir = DOWNLOAD_DIR if media_type == "all" else DOWNLOAD_DIR / media_type
    target_dir.mkdir(parents=True, exist_ok=True)

    user_dir = target_dir / "twitter" / username
    zip_path = DOWNLOAD_DIR / f"{username}-{media_type}-media.zip"

    # Supprimer un ancien ZIP pour éviter de servir un fichier périmé
    if zip_path.exists():
        try:
            zip_path.unlink()
        except OSError as e:
            logger.warning(f"Impossible de supprimer l'ancien ZIP : {e}")

    set_progress(job_id, "starting", "Initialisation…")
    files_before = len(media_files(user_dir))
    warning = None  # "partial" | "rate-limit" | "timeout"

    cmd = [
        sys.executable, "-m", "gallery_dl",
        "--cookies", COOKIES_PATH,
        "-d", str(target_dir),
    ]

    filter_expr = MEDIA_FILTERS[media_type]
    if filter_expr:
        cmd += ["--filter", filter_expr]

    cmd.append(f"https://x.com/{username}")

    try:
        set_progress(job_id, "downloading", "Téléchargement des médias…")

        threading.Thread(
            target=count_files,
            args=(job_id, user_dir),
            daemon=True
        ).start()

        # Popen (au lieu de run) pour pouvoir annuler via /cancel
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        ACTIVE_PROCESSES[job_id] = proc
        if job_id in CANCELLED:  # annulé avant le lancement du processus
            proc.terminate()

        try:
            _, stderr_output = proc.communicate(timeout=DOWNLOAD_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr_output = proc.communicate()
            warning = "timeout"

        ACTIVE_PROCESSES.pop(job_id, None)

        # Sous Windows, terminate() renvoie 1 : le code retour ne suffit pas
        if job_id in CANCELLED:
            set_progress(job_id, "error", "Téléchargement annulé")
            cleanup_progress(job_id)
            return jsonify({"error": "Annulé"}), 499

        stderr = stderr_output or ""
        files = media_files(user_dir)

        if warning == "timeout":
            if not files:
                msg = f"Timeout après {DOWNLOAD_TIMEOUT}s"
                set_progress(job_id, "error", msg)
                cleanup_progress(job_id)
                return jsonify({"error": msg}), 504

        elif proc.returncode != 0:
            fatal = True

            if "NameResolutionError" in stderr or "getaddrinfo failed" in stderr:
                msg = "Impossible de joindre x.com — vérifiez votre connexion ou configurez un proxy"
            elif "NotFoundError" in stderr:
                msg = f"Utilisateur '@{username}' introuvable sur X"
            elif "AuthenticationError" in stderr or "cookies" in stderr.lower():
                msg = "Cookies invalides ou expirés"
            elif "RateLimitError" in stderr:
                msg = "Limite de requêtes atteinte — réessayez plus tard"
            else:
                msg = "Échec du téléchargement"
                fatal = False  # souvent quelques médias supprimés ou inaccessibles
                logger.error(f"gallery-dl stderr : {stderr}")

            # On garde ce qui a été récupéré, sauf si une erreur bloquante
            # n'a laissé que les fichiers d'un téléchargement précédent
            if not files or (fatal and len(files) <= files_before):
                set_progress(job_id, "error", msg)
                cleanup_progress(job_id)
                return jsonify({"error": msg}), 500

            warning = "rate-limit" if "RateLimitError" in stderr else "partial"

        if not files:
            set_progress(job_id, "error", "Aucun média trouvé")
            cleanup_progress(job_id)
            return jsonify({"error": "Aucun média trouvé pour cet utilisateur"}), 404

        set_progress(job_id, "zipping", "Création du ZIP…")

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for file in files:
                zipf.write(file, file.relative_to(user_dir))

        set_progress(job_id, "done", "Téléchargement terminé")
        cleanup_progress(job_id)

        response = send_file(
            zip_path,
            as_attachment=True,
            download_name=f"{username}-{media_type}-media.zip",
            mimetype="application/zip"
        )
        response.headers["X-File-Count"] = str(len(files))
        if warning:
            response.headers["X-Download-Warning"] = warning
        return response

    except zipfile.BadZipFile as e:
        logger.error(f"Erreur ZIP : {e}")
        set_progress(job_id, "error", "Erreur lors de la création du ZIP")
        cleanup_progress(job_id)
        return jsonify({"error": "Erreur ZIP"}), 500

    except Exception as e:
        logger.exception(f"Erreur inattendue pour {username}")
        set_progress(job_id, "error", "Erreur interne du serveur")
        cleanup_progress(job_id)
        return jsonify({"error": "Erreur interne"}), 500


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")