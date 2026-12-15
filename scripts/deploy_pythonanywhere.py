import ast
import os
import time
from pathlib import Path
import requests

source = Path("flask_app.py").read_bytes()
tree = ast.parse(source)
compile(tree, "flask_app.py", "exec")
version = next(n.value.value for n in ast.walk(tree) if isinstance(n, ast.Dict) for k,n in zip(n.keys,n.values) if isinstance(k,ast.Constant) and k.value=="version" and isinstance(n,ast.Constant) and isinstance(n.value,str))
token = os.environ.get("PA_API_TOKEN")
if not token:
    raise SystemExit("Configure PA_API_TOKEN in GitHub Actions secrets")
base = "https://www.pythonanywhere.com/api/v0/user/SillySamLikesJam"
file_url = base + "/files/path/home/SillySamLikesJam/mysite/flask_app.py"
reload_url = base + "/webapps/SillySamLikesJam.pythonanywhere.com/reload/"
health_url = "https://sillysamlikesjam.pythonanywhere.com/health"
session = requests.Session()
session.headers["Authorization"] = "Token " + token

def call(method,url,**kwargs):
    r = session.request(method,url,timeout=30,allow_redirects=False,**kwargs)
    if not 200 <= r.status_code < 300:
        raise RuntimeError(f"Management API {method} returned {r.status_code}")
    return r

def upload(data):
    call("POST",file_url,files={"content":("flask_app.py",data,"text/x-python")})
    if call("GET",file_url).content != data:
        raise RuntimeError("Uploaded file verification failed")

def healthy(expected=None):
    for _ in range(15):
        try:
            r=requests.get(health_url,timeout=8,headers={"Cache-Control":"no-cache"},allow_redirects=False)
            if r.status_code==200:
                d=r.json()
                if d.get("status")=="ok" and d.get("service")=="PythonAnywhereBridge" and (expected is None or d.get("version")==expected):
                    return True
        except (requests.RequestException,ValueError):
            pass
        time.sleep(4)
    return False

previous=call("GET",file_url).content
# Store a private recovery copy on PythonAnywhere before overwriting.
call("POST",base+"/files/path/home/SillySamLikesJam/mysite/.deploy_backups/github-previous.py",files={"content":("backup.py",previous,"text/x-python")})
try:
    upload(source)
    call("POST",reload_url)
    time.sleep(8)
    if not healthy(version):
        raise RuntimeError("New version failed health check")
    print("Deployment verified:",version)
except Exception:
    print("Deployment failed; restoring previous source")
    upload(previous)
    call("POST",reload_url)
    time.sleep(8)
    print("Rollback health:",healthy())
    raise
