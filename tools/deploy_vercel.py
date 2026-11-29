#!/usr/bin/env python3
"""Deploie vercel.json + src/ sur Vercel via l'API (sans push git).

Appele par .github/workflows/deploy.yml a chaque push sur `main` :

    VERCEL_TOKEN=... python tools/deploy_vercel.py

Le meme script tourne en local pour un deploiement a la demande.
"""
import base64
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("VERCEL_TOKEN", "")
ROOT = pathlib.Path(__file__).resolve().parent.parent
TEXT_EXT = {".json", ".html", ".css", ".js", ".svg", ".txt", ".md"}

if not TOKEN:
    print("VERCEL_TOKEN absent : deploiement Vercel saute.")
    sys.exit(0)

files = []
cibles = [ROOT / "vercel.json"] + sorted(
    p for p in (ROOT / "src").rglob("*") if p.is_file()
)
for p in cibles:
    rel = p.relative_to(ROOT).as_posix()
    brut = p.read_bytes()
    entree = {"file": rel, "mode": 420}
    if p.suffix.lower() in TEXT_EXT:
        entree["data"] = brut.decode("utf-8")
    else:
        entree["data"] = base64.b64encode(brut).decode()
        entree["encoding"] = "base64"
    files.append(entree)

payload = {
    "name": "portfolio-angelo",
    "target": "production",
    "files": files,
    "projectSettings": {
        "framework": None,
        "outputDirectory": "src",
        "buildCommand": None,
        "installCommand": None,
    },
}

requete = urllib.request.Request(
    "https://api.vercel.com/v13/deployments?forceNew=1",
    data=json.dumps(payload).encode(),
    headers={"Authorization": f"Bearer {TOKEN}",
             "Content-Type": "application/json"},
    method="POST",
)
try:
    with urllib.request.urlopen(requete, timeout=60) as r:
        corps = json.loads(r.read().decode())
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read().decode()[:800])
    sys.exit(1)

uid = corps.get("id")
print("deployment cree :", uid, "| projectId:", corps.get("projectId"))
if not uid:
    print(json.dumps(corps)[:600])
    sys.exit(1)

for _ in range(70):
    rq = urllib.request.Request(
        f"https://api.vercel.com/v13/deployments/{uid}",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(rq, timeout=30) as r:
        d = json.loads(r.read().decode())
    dep = d.get("deployment", d)
    etat = dep.get("readyState")
    print(" ", etat, flush=True)
    if etat in ("READY", "ERROR", "CANCELED"):
        print("url:", dep.get("url"))
        print("err:", dep.get("errorMessage") or "-")
        print("alias:", dep.get("alias") or "-")
        sys.exit(0 if etat == "READY" else 1)
    time.sleep(5)

print("delai depasse")
sys.exit(1)
