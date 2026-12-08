import io
import json
import os
import re
import shutil
import smtplib
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from flask import Flask, current_app, jsonify, render_template, request, send_from_directory
from flask_cors import CORS
from werkzeug.exceptions import ClientDisconnected
from werkzeug.utils import secure_filename

app = Flask(__name__)
CORS(app)

BASE_DIR = Path(__file__).resolve().parent
SESSIONS_DIR = BASE_DIR / "sessions_data"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
RECEIVER_EMAIL = os.getenv("RECEIVER_EMAIL", "")

DEFAULT_SESSION_LINK = "https://www.github.com"
DEFAULT_SESSION_LINK_NAME = "github"
DEFAULT_SESSION_BG = "#0f172a"
DEFAULT_PORT = 6789
BG_SERVE_DIR = BASE_DIR / "imag"
BG_SERVE_DIR.mkdir(parents=True, exist_ok=True)

SESSION_TIMEOUT_SECONDS = 600
FINISH_CHECK_INTERVAL_SECONDS = 600
SESSION_ID_PATTERN = re.compile(r"^sess_[A-Za-z0-9_-]+$")
finish_lock = threading.RLock()


def _is_valid_session_id(session_id):
    return bool(session_id) and bool(SESSION_ID_PATTERN.match(session_id))


def _parse_float(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).strip())
    except (ValueError, TypeError):
        return None


def _resolve_port(value):
    try:
        port = int(str(value).strip())
        if 1 <= port <= 65535:
            return port
    except (ValueError, TypeError):
        pass
    return DEFAULT_PORT


def _generate_filename(image_file):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    unique = uuid.uuid4().hex[:8]
    safe_name = secure_filename(image_file.filename or "image") or "image"
    return f"{timestamp}_{unique}_{safe_name}"


def _ask_optional(question, default=""):
    try:
        answer = input(question)
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    cleaned = (answer or "").strip()
    return cleaned if cleaned != "" else default


def _resolve_bg_url(bg_value):
    value = (bg_value or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value

    bg_path = Path(value).expanduser()
    if bg_path.is_file():
        try:
            resolved = bg_path.resolve()
            bg_root = BG_SERVE_DIR.resolve()
            try:
                rel = resolved.relative_to(bg_root)
                return f"/bg/{rel.as_posix()}"
            except ValueError:
                ext = resolved.suffix or ".jpg"
                target_name = f"bg_{uuid.uuid4().hex[:10]}{secure_filename(resolved.stem) or 'img'}{ext}"
                shutil.copy2(resolved, BG_SERVE_DIR / target_name)
                return f"/bg/{target_name}"
        except OSError:
            return ""

    cleaned_rel = value.lstrip("/")
    if cleaned_rel.startswith("imag/"):
        cleaned_rel = cleaned_rel[5:]
    return f"/bg/{cleaned_rel}"


def _get_session_config():
    session_link = os.getenv("SESSION_LINK") or DEFAULT_SESSION_LINK
    session_link_name = os.getenv("SESSION_LINK_NAME") or DEFAULT_SESSION_LINK_NAME
    session_text = os.getenv("SESSION_TEXT") or ""
    session_bg = os.getenv("SESSION_BG") or ""
    port = _resolve_port(os.getenv("SESSION_PORT"))

    env_overrides = any((
        os.getenv("SESSION_LINK"),
        os.getenv("SESSION_LINK_NAME"),
        os.getenv("SESSION_TEXT"),
        os.getenv("SESSION_BG"),
        os.getenv("SESSION_PORT"),
    ))

    interactive = sys.stdin.isatty() and not env_overrides

    if interactive:
        print("\n=== إعدادات الجلسة قبل إنشاء رابط localhost (اضغط Enter لترك القيمة الافتراضية) ===")
        session_link = _ask_optional(
            f"1) رابط زر الرابط (افتراضي: {DEFAULT_SESSION_LINK}): ",
            DEFAULT_SESSION_LINK,
        )
        session_link_name = _ask_optional(
            f"2) اسم زر الرابط (افتراضي: {DEFAULT_SESSION_LINK_NAME}): ",
            DEFAULT_SESSION_LINK_NAME,
        )
        session_text = _ask_optional(
            "3) النص فوق زر submit (اتركه فارغاً ليبقى فارغاً): ",
            "",
        )
        session_bg = _ask_optional(
            "4) رابط أو مسار صورة خلفية الموقع (اتركه فارغاً للخلفية الزرقاء الافتراضية): ",
            "",
        )
        session_port = _ask_optional(
            f"5) رقم المنفذ / البورت (افتراضي: {DEFAULT_PORT}): ",
            str(DEFAULT_PORT),
        )
        port = _resolve_port(session_port)
        print("=============================================================================\n")

    resolved_bg = _resolve_bg_url(session_bg)
    app.config["SESSION_LINK"] = session_link
    app.config["SESSION_LINK_NAME"] = session_link_name
    app.config["SESSION_TEXT"] = session_text
    app.config["SESSION_BG"] = resolved_bg
    app.config["SESSION_PORT"] = port

    return {
        "session_link": session_link,
        "session_link_name": session_link_name,
        "session_text": session_text,
        "session_bg": resolved_bg,
        "port": port,
    }


def _load_logs(session_dir):
    log_path = session_dir / "session_log.json"
    if not log_path.exists():
        return []
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            logs = data.get("logs", data.get("records", []))
            return logs if isinstance(logs, list) else []
    except (json.JSONDecodeError, OSError):
        return []
    return []


def _save_logs(session_dir, logs):
    with open(session_dir / "session_log.json", "w", encoding="utf-8") as f:
        json.dump(logs, f, ensure_ascii=False, indent=2)


def _get_last_activity(logs):
    for log in reversed(logs):
        if not isinstance(log, dict):
            continue
        ts = log.get("timestamp")
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            continue
    return None


def _create_session_zip(session_dir):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        images_dir = session_dir / "images"
        if images_dir.is_dir():
            for image_path in sorted(images_dir.iterdir()):
                if image_path.is_file():
                    archive.write(str(image_path), arcname=image_path.relative_to(session_dir).as_posix())
        log_path = session_dir / "session_log.json"
        if log_path.is_file():
            archive.write(str(log_path), arcname="session_log.json")
    buffer.seek(0)
    return buffer.read()


def _send_session_email(session_id, session_dir, logs):
    zip_bytes = _create_session_zip(session_dir)

    body_lines = [
        f"Session ID: {session_id}",
        f"Number of photos: {len(logs)}",
        "",
        "Photos:",
    ]
    maps_links = []
    for log in logs:
        if not isinstance(log, dict):
            continue
        filename = log.get("filename") or "image"
        timestamp = log.get("timestamp") or ""
        lat = log.get("latitude")
        lon = log.get("longitude")
        maps_link = None
        if lat is not None and lon is not None:
            maps_link = f"https://www.google.com/maps?q={lat},{lon}"
            maps_links.append(maps_link)
        body_lines.append(f"- {filename} | {timestamp} | {maps_link or 'no location'}")

    body_lines.append("")
    body_lines.append("Google Maps links:")
    if maps_links:
        body_lines.extend(maps_links)
    else:
        body_lines.append("No locations recorded.")

    message = MIMEMultipart()
    message["Subject"] = f"Photo Session: {session_id}"
    message["From"] = SMTP_USER
    message["To"] = RECEIVER_EMAIL
    message.attach(MIMEText("\n".join(body_lines), "plain"))
    zip_attachment = MIMEApplication(zip_bytes, _subtype="octet-stream")
    zip_attachment.add_header("Content-Disposition", "attachment", filename=f"{session_id}.zip")
    message.attach(zip_attachment)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp_server:
        smtp_server.starttls()
        smtp_server.login(SMTP_USER, SMTP_PASS)
        smtp_server.sendmail(SMTP_USER, [RECEIVER_EMAIL], message.as_string())


def _finalize_session(session_id):
    with finish_lock:
        session_dir = SESSIONS_DIR / session_id
        if not session_dir.is_dir():
            return []
        logs = _load_logs(session_dir)
        _send_session_email(session_id, session_dir, logs)
        shutil.rmtree(session_dir, ignore_errors=True)
        return logs


@app.context_processor
def inject_session_config():
    return {
        "session_link": current_app.config.get("SESSION_LINK", DEFAULT_SESSION_LINK),
        "session_link_name": current_app.config.get("SESSION_LINK_NAME", DEFAULT_SESSION_LINK_NAME),
        "session_text": current_app.config.get("SESSION_TEXT", ""),
        "session_bg": current_app.config.get("SESSION_BG", ""),
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/files/<path:filename>")
def serve_session_file(filename):
    return send_from_directory(str(SESSIONS_DIR), filename)


@app.route("/bg/<path:filename>")
def serve_session_bg(filename):
    return send_from_directory(str(BG_SERVE_DIR), filename)


@app.route("/upload", methods=["POST"])
def upload():
    try:
        session_id = (request.form.get("session_id") or "").strip()
        if not session_id:
            return jsonify({"success": False, "error": "session_id is required"}), 400
        if not _is_valid_session_id(session_id):
            return jsonify({"success": False, "error": "invalid session_id"}), 400

        image_file = request.files.get("image")
        if image_file is None or image_file.filename == "":
            return jsonify({"success": False, "error": "image file is required"}), 400

        latitude = _parse_float(request.form.get("latitude"))
        longitude = _parse_float(request.form.get("longitude"))
        timestamp = (request.form.get("timestamp") or "").strip()
        if not timestamp:
            timestamp = datetime.now().isoformat()

        session_dir = SESSIONS_DIR / session_id
        images_dir = session_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        filename = _generate_filename(image_file)
        image_path = images_dir / filename
        image_file.save(str(image_path))

        logs = _load_logs(session_dir)
        logs.append({
            "filename": filename,
            "latitude": latitude,
            "longitude": longitude,
            "timestamp": timestamp,
            "session_id": session_id,
        })
        _save_logs(session_dir, logs)

        return jsonify({
            "success": True,
            "message": "Image uploaded successfully",
            "session_id": session_id,
            "filename": filename,
            "image_url": f"/files/{session_id}/images/{filename}",
        }), 200
    except ClientDisconnected:
        print("Client disconnected during /upload")
        return jsonify({"ok": False, "error": "client_disconnected"}), 499
    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/finish_session", methods=["POST"])
def finish_session():
    session_id = ""
    if request.form:
        session_id = (request.form.get("session_id") or "").strip()
    else:
        raw_body = (request.get_data(as_text=True) or "").strip()
        if not raw_body:
            return jsonify({"success": False, "error": "session_id is required"}), 400
        try:
            payload = json.loads(raw_body)
            if isinstance(payload, dict):
                session_id = str(payload.get("session_id") or "").strip()
            elif isinstance(payload, str):
                session_id = payload.strip()
        except (json.JSONDecodeError, ValueError):
            session_id = raw_body

    if not session_id:
        return jsonify({"success": False, "error": "session_id is required"}), 400
    if not _is_valid_session_id(session_id):
        return jsonify({"success": False, "error": "invalid session_id"}), 400
    try:
        logs = _finalize_session(session_id)
        return jsonify({"success": True, "message": "Session sent", "photos": len(logs)}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "routes": [str(r) for r in app.url_map.iter_rules()],
    })


def _auto_finish_loop():
    while True:
        time.sleep(FINISH_CHECK_INTERVAL_SECONDS)
        try:
            now = time.time()
            for session_dir in sorted(SESSIONS_DIR.iterdir()):
                if not session_dir.is_dir():
                    continue
                logs = _load_logs(session_dir)
                if not logs:
                    continue
                last_activity = _get_last_activity(logs)
                if last_activity is None:
                    continue
                if now - last_activity > SESSION_TIMEOUT_SECONDS:
                    try:
                        _finalize_session(session_dir.name)
                    except Exception:
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()


threading.Thread(target=_auto_finish_loop, daemon=True).start()


if __name__ == "__main__":
    config = _get_session_config()
    port = config["port"]

    def _open_browser():
        deadline = time.time() + 20
        url = f"http://127.0.0.1:{port}/"
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                    if response.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_open_browser, daemon=True).start()
    app.run(host="127.0.0.1", port=port, debug=True, use_reloader=False)