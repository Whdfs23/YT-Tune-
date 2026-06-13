import os
import re
import socket
import threading
import uuid
import time
from collections import defaultdict
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
import yt_dlp

app = Flask(__name__)
CORS(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}
VALID_BITRATES = ["64", "128", "192", "256", "320"]

# ── Rate limiting ────────────────────────────────────────────────────────────
# Per IP: max 10 conversions per 24 hours
RATE_LIMIT = 10
RATE_WINDOW = 86400  # 24 jam dalam detik
ip_requests = defaultdict(list)
ip_lock = threading.Lock()

def check_rate_limit(ip: str) -> tuple[bool, int]:
    """Returns (allowed, remaining)"""
    now = time.time()
    with ip_lock:
        # Hapus request yang sudah lebih dari 24 jam
        ip_requests[ip] = [t for t in ip_requests[ip] if now - t < RATE_WINDOW]
        count = len(ip_requests[ip])
        if count >= RATE_LIMIT:
            return False, 0
        ip_requests[ip].append(now)
        return True, RATE_LIMIT - count - 1


def get_client_ip():
    # Support proxy headers (Railway pakai ini)
    return (
        request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        or request.remote_addr
        or "unknown"
    )


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "_", name)


def do_convert(job_id: str, url: str, bitrate: str):
    jobs[job_id]["status"] = "processing"
    try:
        output_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": bitrate,
                }
            ],
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title", "audio")
            jobs[job_id]["title"] = sanitize_filename(title)
            jobs[job_id]["duration"] = info.get("duration_string", "")
            jobs[job_id]["thumbnail"] = info.get("thumbnail", "")
            jobs[job_id]["channel"] = info.get("channel", info.get("uploader", ""))

        mp3_path = os.path.join(DOWNLOAD_DIR, f"{job_id}.mp3")
        if os.path.exists(mp3_path):
            jobs[job_id]["status"] = "done"
            jobs[job_id]["file"] = mp3_path
        else:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["error"] = "MP3 file not found after conversion."
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"] = str(e)


# ── Auto cleanup thread ──────────────────────────────────────────────────────
def cleanup_worker():
    """Hapus file MP3 yang sudah lebih dari 30 menit"""
    while True:
        time.sleep(600)
        now = time.time()
        to_delete = []
        for job_id, job in list(jobs.items()):
            if job.get("status") == "done":
                filepath = job.get("file", "")
                if filepath and os.path.exists(filepath):
                    age = now - os.path.getmtime(filepath)
                    if age > 1800:  # 30 menit
                        try:
                            os.remove(filepath)
                        except Exception:
                            pass
                        to_delete.append(job_id)
        for job_id in to_delete:
            jobs.pop(job_id, None)

threading.Thread(target=cleanup_worker, daemon=True).start()


# ── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    html_path = os.path.join(BASE_DIR, "index.html")
    return send_file(html_path)


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.get_json()
    url = (data or {}).get("url", "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400
    try:
        ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return jsonify({
                "title": info.get("title", ""),
                "duration": info.get("duration_string", ""),
                "thumbnail": info.get("thumbnail", ""),
                "channel": info.get("channel", info.get("uploader", "")),
            })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/convert", methods=["POST"])
def convert():
    ip = get_client_ip()
    allowed, remaining = check_rate_limit(ip)
    if not allowed:
        return jsonify({
            "error": f"Batas harian tercapai. Kamu bisa konversi maksimal {RATE_LIMIT}x per hari. Coba lagi besok!"
        }), 429

    data = request.get_json()
    url = (data or {}).get("url", "").strip()
    bitrate = str((data or {}).get("bitrate", "128")).replace("k", "").replace("K", "")

    if not url:
        return jsonify({"error": "URL is required"}), 400
    if bitrate not in VALID_BITRATES:
        return jsonify({"error": f"Invalid bitrate. Choose from: {', '.join(VALID_BITRATES)}k"}), 400

    job_id = str(uuid.uuid4())
    jobs[job_id] = {"status": "queued", "bitrate": bitrate}

    t = threading.Thread(target=do_convert, args=(job_id, url, bitrate), daemon=True)
    t.start()
    return jsonify({"job_id": job_id, "remaining": remaining})


@app.route("/api/status/<job_id>", methods=["GET"])
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    resp = {
        "status": job["status"],
        "title": job.get("title", ""),
        "duration": job.get("duration", ""),
        "thumbnail": job.get("thumbnail", ""),
        "channel": job.get("channel", ""),
        "bitrate": job.get("bitrate", ""),
    }
    if job["status"] == "error":
        resp["error"] = job.get("error", "Unknown error")
    return jsonify(resp)


@app.route("/api/download/<job_id>", methods=["GET"])
def download(job_id):
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        return jsonify({"error": "File not ready"}), 404
    filepath = job.get("file")
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "File sudah dihapus (expired). Konversi ulang ya!"}), 404
    filename = f"{job.get('title', 'audio')}_{job.get('bitrate', '128')}k.mp3"
    return send_file(filepath, as_attachment=True, download_name=filename, mimetype="audio/mpeg")


@app.route("/api/cleanup/<job_id>", methods=["DELETE"])
def cleanup(job_id):
    job = jobs.pop(job_id, None)
    if job and job.get("file") and os.path.exists(job["file"]):
        os.remove(job["file"])
    return jsonify({"ok": True})


@app.route("/api/stats", methods=["GET"])
def stats():
    """Endpoint sederhana untuk cek status server"""
    return jsonify({
        "status": "ok",
        "active_jobs": len([j for j in jobs.values() if j.get("status") in ["queued", "processing"]]),
        "total_jobs": len(jobs),
    })


# ── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    PORT = int(os.environ.get("PORT", 5123))  # Railway inject PORT via env
    is_cloud = os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RENDER")

    if not is_cloud:
        local_ip = get_local_ip()
        print("\n" + "="*52)
        print("  🎵  YTune Backend  —  READY")
        print("="*52)
        print(f"  Laptop / PC  : http://localhost:{PORT}")
        print(f"  HP / device  : http://{local_ip}:{PORT}")
        print("  (HP harus terhubung WiFi yang sama)")
        print("="*52)
        print("  Tekan CTRL+C untuk menghentikan server\n")

    app.run(host="0.0.0.0", port=PORT, debug=False)
