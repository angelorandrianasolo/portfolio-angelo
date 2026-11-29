#!/usr/bin/env python3
"""Declenche le deploiement de l'API sur Render et attend la fin.

Appele par .github/workflows/deploy.yml a chaque push sur `main` :

    RENDER_API_KEY=... python tools/deploy_render.py

Si Render a deja pris la main sur le meme commit (deploiement natif), on
se contente d'attendre : un seul build par push, pas deux.
"""
import json
import os
import sys
import time
import urllib.request

SERVICE = os.environ.get("RENDER_SERVICE_ID", "srv-dc3s08mi0phs738csb7g")
BASE = f"https://api.render.com/v1/services/{SERVICE}/deploys"
KEY = os.environ.get("RENDER_API_KEY", "")
SHA = os.environ.get("GITHUB_SHA", "")
ATTENTE = 15       # secondes entre deux lectures
DELAI_MAX = 15 * 60

# Statuts qui signifient « c'est fini, dans un sens ou dans l'autre ».
TERMINE_OK = {"live"}
TERMINE_KO = {"build_failed", "deploy_failed", "canceled"}


def appel(method, path="", corps=None):
    requete = urllib.request.Request(
        BASE + path,
        data=json.dumps(corps).encode() if corps is not None else None,
        headers={
            "Authorization": f"Bearer {KEY}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(requete, timeout=45) as reponse:
        return json.loads(reponse.read().decode() or "{}")


def deploys():
    """Les deploys recents, du plus recent au plus ancien."""
    return [ligne["deploy"] for ligne in appel("GET", "?limit=10")]


def pour_sha(sha):
    """Le deploy deja lance pour ce commit, s'il existe."""
    if not sha:
        return None
    for d in deploys():
        identifiant = str(d.get("commit", {}).get("id") or "")
        if identifiant.startswith(sha[:7]):
            return d
    return None


def main():
    if not KEY:
        print("RENDER_API_KEY absent : deploiement Render saute.")
        return 0

    existant = pour_sha(SHA)
    if existant:
        print("Render a deja ce commit :", existant["id"])
        deploy_id = existant["id"]
    else:
        try:
            reponse = appel("POST", "", {})
        except Exception as erreur:  # noqa: BLE001 — on veut le corps brut
            print("declenchement refuse :", erreur)
            return 1
        deploy_id = (reponse.get("deploy") or {}).get("id")
        if not deploy_id:
            print("declenchement refuse :", json.dumps(reponse)[:400])
            return 1
        print("deploiement cree :", deploy_id)

    fin = time.time() + DELAI_MAX
    while time.time() < fin:
        courant = next(
            (d for d in deploys() if d.get("id") == deploy_id), None
        )
        if courant:
            statut = courant.get("status", "")
            print(" ", statut, flush=True)
            if statut in TERMINE_OK:
                print("API en ligne sur",
                      courant.get("commit", {}).get("id"))
                return 0
            if statut in TERMINE_KO:
                print("ECHEC du deploiement :", statut)
                return 1
        time.sleep(ATTENTE)

    print("delai de 15 minutes depasse sans finir")
    return 1


if __name__ == "__main__":
    sys.exit(main())
