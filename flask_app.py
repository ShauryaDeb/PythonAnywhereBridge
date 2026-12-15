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
    return jsonify({"status": "ok", "service": "PythonAnywhereBridge", "version": "1.2.0"})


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



# Stateless JSON-RPC MCP bridge; no additional dependencies.
import re
import json
from flask import send_from_directory

MCP_API_KEY = os.environ.get("MCP_API_KEY")
PROJECT_ROOT = BASE_DIR / "projects"
PROJECT_LOCK = threading.RLock()
TOOLS = {}

def tool(name, description, properties, required):
    def register(fn):
        TOOLS[name] = (fn, {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False}})
        return fn
    return register

S = {"type": "string"}
def project_path(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
        raise ValueError("Use a lowercase project slug")
    root = PROJECT_ROOT.resolve()
    p = root / name
    if p.is_symlink() or p.resolve().parent != root:
        raise ValueError("Invalid project path")
    return p

def safe_file(root, path):
    if not isinstance(path, str) or not path or any(
        not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part)
        for part in path.split("/")
    ):
        raise ValueError("Invalid file path")
    p = root / path
    if not p.resolve().is_relative_to(root.resolve()):
        raise ValueError("Path escapes project")
    if p.suffix.lower() not in {".html", ".css", ".js", ".json", ".txt", ".md", ".svg", ".py"}:
        raise ValueError("Unsupported file extension")
    return p

def url_for_project(name):
    return "https://" + PA_DOMAIN + "/apps/" + name + "/"

@tool("create_project", "Create a project workspace.", {"name": S}, ["name"])
def create_project(name):
    p = project_path(name)
    p.mkdir(parents=True, exist_ok=False)
    return {"project": name}

@tool("write_files", "Write project files. Python files are stored but never executed or publicly served.",
      {"name": S, "files": {"type": "object", "additionalProperties": S}}, ["name", "files"])
def write_files(name, files):
    root = project_path(name)
    if not root.is_dir():
        raise ValueError("Project not found")
    if not isinstance(files, dict) or len(files) > 50:
        raise ValueError("Maximum 50 files")
    staged = [(safe_file(root, path), value) for path, value in files.items()]
    if any(not isinstance(v, str) or len(v.encode()) > 512000 for _, v in staged):
        raise ValueError("Maximum 512 KB per file")
    if sum(len(v.encode()) for _, v in staged) > 2000000:
        raise ValueError("Maximum 2 MB per request")
    for p, value in staged:
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as tmp:
            tmp.write(value.encode())
            temp = tmp.name
        os.replace(temp, p)
    return {"written": list(files)}

@tool("read_file", "Read a project source file.", {"name": S, "path": S}, ["name", "path"])
def read_file(name, path):
    p = safe_file(project_path(name), path)
    if p.stat().st_size > 512000:
        raise ValueError("File too large")
    return {"content": p.read_text()}

@tool("list_files", "List project files.", {"name": S}, ["name"])
def list_files(name):
    root = project_path(name)
    if not root.is_dir():
        raise ValueError("Project not found")
    return {"files": sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())[:500]}

@tool("list_projects", "List project workspaces.", {}, [])
def list_projects():
    PROJECT_ROOT.mkdir(exist_ok=True)
    return {"projects": [{"name": p.name, "url": url_for_project(p.name)}
        for p in sorted(PROJECT_ROOT.iterdir()) if p.is_dir() and not p.is_symlink()]}

@tool("deploy_project", "Publish static project and return its URL. Files become public.",
      {"name": S}, ["name"])
def deploy_project(name):
    root = project_path(name)
    if not (root / "index.html").is_file():
        raise ValueError("index.html required")
    (root / ".published").touch()
    return {"url": url_for_project(name), "status": "published"}

@tool("delete_project", "Move a project to private trash; requires explicit confirmation.",
      {"name": S, "confirm": {"type": "boolean"}}, ["name", "confirm"])
def delete_project(name, confirm):
    if confirm is not True:
        raise ValueError("Confirmation required")
    root = project_path(name)
    trash = BASE_DIR / ".project_trash"
    trash.mkdir(mode=0o700, exist_ok=True)
    root.rename(trash / (name + "-" + uuid.uuid4().hex))
    return {"status": "moved_to_trash"}

@tool("check_python", "Syntax-check a Python project file without executing it.",
      {"name": S, "path": S}, ["name", "path"])
def check_python(name, path):
    p = safe_file(project_path(name), path)
    if p.suffix != ".py":
        raise ValueError("Python file required")
    compile(p.read_text(), p.name, "exec")
    return {"status": "valid_syntax"}

@app.get("/apps/<name>/")
@app.get("/apps/<name>/<path:filename>")
def hosted_project(name, filename="index.html"):
    try:
        root = project_path(name)
        p = safe_file(root, filename)
        if not (root / ".published").is_file() or p.suffix.lower() not in {
            ".html", ".css", ".js", ".json", ".txt", ".svg"
        }:
            return "", 404
        response = send_from_directory(root, filename)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-popups; default-src https: data: blob: 'unsafe-inline'; connect-src https:; base-uri 'none'"
        return response
    except (ValueError, OSError):
        return "", 404

@app.route("/mcp", methods=["GET", "POST", "DELETE"])
def mcp():
    if not MCP_API_KEY:
        return jsonify({"error": "MCP_API_KEY not configured"}), 503
    if not hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + MCP_API_KEY):
        return jsonify({"error": "Unauthorized"}), 401
    if request.method != "POST":
        return "", 405
    if request.content_length and request.content_length > 3000000:
        return "", 413
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
        return jsonify({"jsonrpc":"2.0","id":None,"error":{"code":-32600,"message":"Invalid request"}})
    method = data.get("method")
    params = data.get("params") or {}
    rid = data.get("id")
    def result(value):
        return jsonify({"jsonrpc":"2.0","id":rid,"result":value})
    def error(code, message):
        return jsonify({"jsonrpc":"2.0","id":rid,"error":{"code":code,"message":message}})
    if "id" not in data:
        return "", 202
    if method == "initialize":
        version = params.get("protocolVersion")
        return result({"protocolVersion": version if version in {"2025-03-26","2025-06-18","2025-11-25"} else "2025-03-26",
            "capabilities":{"tools":{}}, "serverInfo":{"name":"PythonAnywhereBridge","version":"1.2.0"}})
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result({"tools":[spec for _, spec in TOOLS.values()]})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return error(-32602, "Unknown tool")
        try:
            with PROJECT_LOCK:
                value = TOOLS[name][0](**(params.get("arguments") or {}))
            return result({"content":[{"type":"text","text":json.dumps(value)}]})
        except Exception as exc:
            app.logger.warning("MCP tool failed: %s", name)
            message = str(exc) if isinstance(exc, (ValueError, SyntaxError)) else "Project operation failed"
            return result({"isError":True,"content":[{"type":"text","text":message}]})
    return error(-32601, "Method not found")


if __name__ == "__main__":
    app.run(debug=False)
