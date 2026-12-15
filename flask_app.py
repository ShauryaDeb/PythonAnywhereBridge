"""Canvas assignment API and PythonAnywhere GitHub deployment bridge."""
import base64
import hmac
import os
import py_compile
import shutil
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
app = Flask(__name__)

CANVAS_URL = os.environ.get("CANVAS_URL", "https://bc.instructure.com").rstrip("/")
CANVAS_TOKEN = os.environ.get("CANVAS_TOKEN")
LOCKER_API_KEY = os.environ.get("LOCKER_API_KEY")
DEPLOY_API_KEY = os.environ.get("DEPLOY_API_KEY")
DEPLOY_REPO = os.environ.get("DEPLOY_REPO", "ShauryaDeb/PythonAnywhereBridge")
DEPLOY_BRANCH = os.environ.get("DEPLOY_BRANCH", "main")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
PA_API_TOKEN = os.environ.get("PA_API_TOKEN") or os.environ.get("API_TOKEN")
PA_USERNAME = os.environ.get("PA_USERNAME")
PA_DOMAIN = os.environ.get("PA_DOMAIN")
PA_API_BASE = os.environ.get("PA_API_BASE", "https://www.pythonanywhere.com").rstrip("/")
DEPLOY_TARGET = BASE_DIR / "flask_app.py"
BACKUP_DIR = BASE_DIR / ".deploy_backups"
DEPLOY_LOCK = threading.Lock()


def canvas_get(endpoint, params=None):
    """Fetch all pages from the Canvas API."""
    if not CANVAS_TOKEN:
        raise RuntimeError("CANVAS_TOKEN is not configured")
    url = f"{CANVAS_URL}/api/v1/{endpoint.lstrip('/')}"
    headers = {"Authorization": f"Bearer {CANVAS_TOKEN}"}
    results = []
    with requests.Session() as session:
        while url:
            response = session.get(url, headers=headers, params=params, timeout=20)
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                results.extend(data)
            else:
                return data
            url = response.links.get("next", {}).get("url")
            params = None
    return results


@app.get("/getassignments")
def get_assignments():
    if not LOCKER_API_KEY:
        return jsonify({"error": "Server API key not configured"}), 500
    if not hmac.compare_digest(request.headers.get("X-API-Key", ""), LOCKER_API_KEY):
        return jsonify({"error": "Unauthorized"}), 401
    try:
        courses = canvas_get("courses", params={"enrollment_state": "active", "per_page": 100})
        assignments = []
        now = datetime.now(timezone.utc)
        for course in courses:
            course_id = course["id"]
            course_name = course.get("name", "Unknown Course")
            course_assignments = canvas_get(
                f"courses/{course_id}/assignments",
                params={"include[]": "submission", "per_page": 100},
            )
            for assignment in course_assignments:
                due_at = assignment.get("due_at")
                submission = assignment.get("submission") or {}
                submitted = (
                    submission.get("submitted_at") is not None
                    or submission.get("workflow_state") == "graded"
                )
                if submitted:
                    continue
                if due_at:
                    due_date = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
                    if due_date < now:
                        continue
                assignments.append({
                    "id": assignment["id"],
                    "course_id": course_id,
                    "course": course_name,
                    "name": assignment.get("name"),
                    "due_at": due_at,
                    "points_possible": assignment.get("points_possible"),
                    "submitted": submitted,
                    "url": assignment.get("html_url"),
                })
        assignments.sort(key=lambda item: item["due_at"] or "9999-12-31")
        return jsonify({"count": len(assignments), "assignments": assignments})
    except requests.HTTPError as error:
        return jsonify({
            "error": "Canvas API request failed",
            "status": error.response.status_code if error.response is not None else None,
        }), 502
    except Exception:
        app.logger.exception("Failed to retrieve assignments")
        return jsonify({"error": "Failed to retrieve assignments"}), 500


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "PythonAnywhereBridge", "version": "1.1.0"})


def fetch_github_source():
    """Read the approved file from the approved GitHub branch."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    url = f"https://api.github.com/repos/{DEPLOY_REPO}/contents/flask_app.py"
    response = requests.get(
        url, headers=headers, params={"ref": DEPLOY_BRANCH}, timeout=25
    )
    response.raise_for_status()
    data = response.json()
    if data.get("type") != "file" or data.get("encoding") != "base64":
        raise RuntimeError("GitHub did not return a supported source file")
    content = base64.b64decode(data["content"])
    if len(content) > 512_000:
        raise RuntimeError("File exceeds the deployment size limit")
    return content, data.get("sha")


def reload_pythonanywhere():
    if not all((PA_API_TOKEN, PA_USERNAME, PA_DOMAIN)):
        raise RuntimeError("PA_API_TOKEN, PA_USERNAME, PA_DOMAIN must be set")
    url = (
        f"{PA_API_BASE}/api/v0/user/{quote(PA_USERNAME, safe='')}"
        f"/webapps/{quote(PA_DOMAIN, safe='')}/reload/"
    )
    response = requests.post(
        url, headers={"Authorization": f"Token {PA_API_TOKEN}"}, timeout=20
    )
    response.raise_for_status()


@app.post("/deploy")
def deploy():
    """Fetch, syntax-check, back up, replace, and reload flask_app.py."""
    if not DEPLOY_API_KEY:
        return jsonify({"error": "Deployment API key not configured"}), 503
    if not hmac.compare_digest(
        request.headers.get("X-Deploy-Key", ""), DEPLOY_API_KEY
    ):
        return jsonify({"error": "Unauthorized"}), 401
    if not DEPLOY_LOCK.acquire(blocking=False):
        return jsonify({"error": "Deployment in progress"}), 409

    staged = None
    try:
        content, sha = fetch_github_source()
        BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=".deploy-", suffix=".py", dir=BASE_DIR, delete=False
        ) as tmp:
            staged = Path(tmp.name)
            tmp.write(content)

        # Compile to a temporary .pyc without importing or executing source.
        compiled = Path(str(staged) + "c")
        try:
            py_compile.compile(str(staged), cfile=str(compiled), doraise=True)
        finally:
            compiled.unlink(missing_ok=True)

        if DEPLOY_TARGET.exists() and DEPLOY_TARGET.read_bytes() == content:
            return jsonify({"status": "unchanged", "github_blob_sha": sha})

        backup = None
        if DEPLOY_TARGET.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = BACKUP_DIR / f"flask_app_{stamp}_{uuid.uuid4().hex[:8]}.py"
            shutil.copy2(DEPLOY_TARGET, backup)

        os.replace(staged, DEPLOY_TARGET)
        staged = None
        try:
            reload_pythonanywhere()
        except Exception:
            if backup:
                shutil.copy2(backup, DEPLOY_TARGET)
                try:
                    reload_pythonanywhere()
                except Exception:
                    app.logger.exception("Rollback reload also failed")
            raise

        return jsonify({
            "status": "reload_requested",
            "github_blob_sha": sha,
            "backup": backup.name if backup else None,
            "note": "Check /health after the reload",
        })
    except Exception:
        app.logger.exception("Deployment failed")
        return jsonify({"error": "Deployment failed; check server logs"}), 502
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
        DEPLOY_LOCK.release()


if __name__ == "__main__":
    app.run(debug=False)
