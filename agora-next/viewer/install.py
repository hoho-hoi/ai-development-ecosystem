"""Put the viewer's functions into Open WebUI: install.py BASE_URL PIPE FILTER...

The viewer runs without login: signing in returns the built-in admin's token."""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

base, pipe, *filters = sys.argv[1:]
token = ""


def req(method, path, body=None):
    r = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(), method=method,
                               headers={"content-type": "application/json", "authorization": f"Bearer {token}"})
    with urllib.request.urlopen(r, timeout=30) as f:
        return json.load(f)


def install(fid, file, is_filter):
    code = Path(file).read_text(encoding="utf-8")
    head = dict(line.split(": ", 1) for line in code.split('"""')[1].strip().splitlines())
    form = {"id": fid, "name": head["title"], "content": code, "meta": {"description": head["description"]}}
    try:
        req("GET", f"/api/v1/functions/id/{fid}")
        req("POST", f"/api/v1/functions/id/{fid}/update", form)
    except urllib.error.HTTPError:  # not there yet
        req("POST", "/api/v1/functions/create", form)
    now = req("GET", f"/api/v1/functions/id/{fid}")
    if not now["is_active"]:
        req("POST", f"/api/v1/functions/id/{fid}/toggle", {})
    if is_filter and not now["is_global"]:  # so that every agent shows it
        req("POST", f"/api/v1/functions/id/{fid}/toggle/global", {})


token = req("POST", "/api/v1/auths/signin", {"email": "", "password": ""})["token"]
install("agora", pipe, False)
for f in filters:
    install(Path(f).stem, f, True)
print("models:", [m["id"] for m in req("GET", "/api/models")["data"]])
