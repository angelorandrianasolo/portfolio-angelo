#!/usr/bin/env python3
"""Declenche le deploiement de l'API sur Render et attend la fin.

Appele par .github/workflows/deploy.yml a chaque push sur `main` :

    RENDER_API_KEY=... python tools/deploy_render.py

Deux precautions, apprises en production :

  * Render ne garantit pas la forme de la reponse au POST (la cle
    « deploy » n'y etait pas) : on ne s'y appuie pas, on retrouve le
    deploy dans la liste via son commit ;
  * une lecture transitoirement en echec (429, 502, coupure) ne doit
    pas faire tomber le job : chaque appel est retente.

Si Render a deja pris ce meme commit (deploiement natif), on attend son
resultat au lieu de lancer un second build.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

SERVICE = os.environ.get("RENDER_SERVICE_ID", "srv-dc3s08mi0phs738csb7g")
BASE = f"https://api.render.com/v1/services/{SERVICE}/deploys"
KEY = os.environ.get("RENDER_API_KEY", "")
SHA = os.environ.get("GITHUB_SHA", "")
ATTENTE = 15        # secondes entre deux lectures
DELAI_MAX = 15 * 60
ESSAIS = 5          # tentatives par appel avant d'abandonner

# Statuts qui signifient « c'est fini, dans un sens ou dans l'autre ».
TERMINE_OK = {"live"}
TERMINE_KO = {"build_failed", "deploy_failed", "canceled"}


def appel(method, path="", corps=None):
    """Appel Render, retente sur les erreurs transitoires."""
    dernier = None
    for tentative in range(ESSAIS):
        try:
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
        except urllib.error.HTTPError as erreur:
            dernier = erreur
            # Un 4xx (hors 429) est une requete fausse : reessayer ne
            # changera rien, on laisse tomber vite.
            if erreur.code < 500 and erreur.code != 429:
                raise
        except (urllib.error.URLError, OSError, ValueError) as erreur:
            dernier = erreur
        time.sleep(3 * (tentative + 1))
    raise dernier


def deploys():
    """Les deploys recents, du plus recent au plus ancien."""
    return [ligne["deploy"] for ligne in appel("GET", "?limit=10")]


def pour_sha(sha):
    """Le deploy de ce commit, s'il existe deja."""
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

    if pour_sha(SHA):
        print("Render a deja ce commit, on attend son resultat.")
    else:
        appel("POST", "", {})
        print("deploiement demande pour", (SHA or "?")[:7], flush=True)

    fin = time.time() + DELAI_MAX
    delai_apparition = time.time() + 90
    while time.time() < fin:
        try:
            courant = pour_sha(SHA)
        except Exception as erreur:  # noqa: BLE001 — lecture a reessayer
            print("  lecture en echec, on reessaie :", erreur, flush=True)
            time.sleep(ATTENTE)
            continue

        if courant is None:
            # Le POST doit faire apparaitre le deploy en quelques
            # secondes : au-dela, la requete n'a rien cree.
            if SHA and time.time() > delai_apparition:
                print("ECHEC : aucun deploy pour", SHA[:7], "apres 90 s")
                return 1
            time.sleep(ATTENTE)
            continue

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
