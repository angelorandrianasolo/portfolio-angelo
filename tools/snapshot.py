#!/usr/bin/env python3
"""Fabrique l'instantane statique du site : zero reseau pour le visiteur.

Le front charge `src/data/contenu.js` des la premiere seconde — projets
(fr + en), depots GitHub et profil y sont copies tels que l'API les
renvoie, avec le portrait et les couvertures telecharges, redimensionnes
et convertis en WebP dans `src/assets/`. Le navigateur rafraichit ensuite
en arriere-plan, sans jamais bloquer l'affichage.

Usage :
    python tools/snapshot.py

A regenerer (et a committer) quand le contenu du back-office change :
Vercel deploie le depot, pas l'espace de travail d'Integration Continue.

En cas d'echec (API endormie, reseau), l'instantane precedent est conserve
et l'outil sort sans erreur : le site continue de servir ce qu'il a.
"""
import datetime
import hashlib
import io
import json
import os
import pathlib
import sys
import urllib.request

API = "https://portfolio-api-cg44.onrender.com"
GITHUB_API = "https://api.github.com"
GITHUB_USER = os.environ.get("GITHUB_USERNAME", "angelorandrianasolo")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SORTIE = SRC / "data" / "contenu.js"
COUVERTURES = SRC / "assets" / "couvertures"

ENTETES = {"User-Agent": "snapshot-portfolio/1.0"}

# Dimensions affichees : avatar 285 px, couverture ~400 px de large.
# On sert deux fois la taille ecran (retina) — au-dela, le navigateur
# paie des kilo-octets pour rien.
BOITE_PORTRAIT = (700, 700)
BOITE_COUVERTURE = (1200, 1200)


def charger(url, entetes=None):
    """Octets d'une URL — les medias de l'API sont relatifs (/media/...)."""
    if url.startswith("/"):
        url = API + url
    requete = urllib.request.Request(url, headers=entetes or ENTETES)
    with urllib.request.urlopen(requete, timeout=90) as reponse:
        return reponse.read()


def json_url(url, entetes=None):
    return json.loads(charger(url, entetes).decode("utf-8"))


def empreinte(octets):
    """Hache le contenu : un fichier change = une URL change = cache vide."""
    return hashlib.sha1(octets).hexdigest()[:8]


def extension(url):
    suffixe = pathlib.Path(url.split("?")[0]).suffix.lower()
    if suffixe in (".png", ".webp", ".jpg", ".jpeg", ".gif", ".svg"):
        return suffixe
    return ".png"


def optimiser(octets, boite):
    """Redimensionne et convertit en WebP. Sans Pillow : l'original."""
    try:
        from PIL import Image
    except ImportError:
        return octets, None
    try:
        image = Image.open(io.BytesIO(octets))
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        image.thumbnail(boite, Image.Resampling.LANCZOS)
        sortie = io.BytesIO()
        image.save(sortie, "WEBP", quality=82, method=6)
        return sortie.getvalue(), ".webp"
    except Exception:  # noqa: BLE001 — WebP indisponible : on garde l'original
        return octets, None


def couverture_projet(projet):
    """Image de couverture utilisee par la carte du projet."""
    if projet.get("image"):
        return projet["image"]
    for photo in projet.get("photos") or []:
        url = (photo or {}).get("thumb") or (photo or {}).get("url")
        if url:
            return url
    return None


def cle_projet(projet):
    return str(projet.get("slug") or projet.get("id"))


def depots_github():
    """Depots publics : proxy Render d'abord, GitHub en direct ensuite.

    Renvoie la liste, ou None si les deux sources echouent — le front
    se chargera alors de les chercher lui-meme au chargement.
    """
    try:
        payload = json_url(f"{API}/api/github/repos/")
        if (isinstance(payload.get("results"), list)
                and not payload.get("detail")):
            return payload["results"]
    except Exception:  # noqa: BLE001
        pass

    try:
        brut = json.loads(charger(
            f"{GITHUB_API}/users/{GITHUB_USER}/repos"
            "?sort=updated&direction=desc&per_page=8",
            {"User-Agent": "snapshot-portfolio",
             "Accept": "application/vnd.github+json"},
        ).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None

    if not isinstance(brut, list):
        return None

    # Meme forme que la vue `github_repos` de l'API.
    return [{
        "name": repo.get("name"),
        "description": repo.get("description") or "",
        "url": repo.get("html_url"),
        "homepage": repo.get("homepage") or "",
        "language": repo.get("language") or "",
        "stars": repo.get("stargazers_count", 0),
        "forks": repo.get("forks_count", 0),
        "topics": repo.get("topics") or [],
        "updated_at": repo.get("pushed_at"),
        "is_fork": bool(repo.get("fork")),
    } for repo in brut if isinstance(repo, dict) and not repo.get("fork")][:8]


def main():
    # 1. Lecture de l'API. Un echec conserve l'instantane en place.
    try:
        fr = json_url(f"{API}/api/projects/?lang=fr").get("results") or []
        en = json_url(f"{API}/api/projects/?lang=en").get("results") or []
        profil = json_url(f"{API}/api/public/")
        if not fr:
            raise ValueError("aucun projet renvoye par l'API")
    except Exception as exc:  # noqa: BLE001
        print(f"snapshot : lecture impossible ({exc}) — instantane "
              f"precedent conserve.", file=sys.stderr)
        return 0

    depots = depots_github()

    # 2. Images. Telechargement integral d'abord : si l'un echoue, le
    #    fichier precedent (et les images qu'il reference) reste valide.
    couvertures = {}
    try:
        for projet in fr:
            source = couverture_projet(projet)
            if not source:
                continue
            octets, suffixe = optimiser(charger(source), BOITE_COUVERTURE)
            suffixe = suffixe or extension(source)
            nom = f"{cle_projet(projet)}-{empreinte(octets)}{suffixe}"
            COUVERTURES.mkdir(parents=True, exist_ok=True)
            (COUVERTURES / nom).write_bytes(octets)
            couvertures[cle_projet(projet)] = f"/assets/couvertures/{nom}"

        portrait = None
        if profil.get("photo"):
            octets, suffixe = optimiser(charger(profil["photo"]),
                                        BOITE_PORTRAIT)
            suffixe = suffixe or extension(profil["photo"])
            nom = f"profil-{empreinte(octets)}{suffixe}"
            (SRC / "assets").mkdir(parents=True, exist_ok=True)
            (SRC / "assets" / nom).write_bytes(octets)
            portrait = f"/assets/{nom}"
    except Exception as exc:  # noqa: BLE001
        print(f"snapshot : images impossibles ({exc}) — instantane "
              f"precedent conserve.", file=sys.stderr)
        return 0

    # 3. Les deux langues pointent vers les copies locales, et le
    #    portrait aussi : le premier affichage ne touche jamais Render.
    for liste in (fr, en):
        for projet in liste:
            locale = couvertures.get(cle_projet(projet))
            if locale:
                projet["image"] = locale
    if portrait:
        profil = dict(profil)
        profil["photo"] = portrait

    # 4. Ecriture du fichier lu par le front.
    contenu = {
        "genere": datetime.datetime.now(datetime.timezone.utc)
                  .isoformat(timespec="seconds"),
        "profil": profil,
        "projets": {"fr": fr, "en": en},
        "depots": depots,
    }
    en_tete = (
        "/* Instantane genere par tools/snapshot.py — ne pas editer a la\n"
        "   main. Projets, depots et profil s'affichent sans aucun appel\n"
        "   reseau ; le front rafraichit en arriere-plan depuis l'API. */\n"
    )
    corps = json.dumps(contenu, ensure_ascii=False, separators=(",", ":"))
    SORTIE.parent.mkdir(parents=True, exist_ok=True)
    SORTIE.write_text(en_tete + "window.__CONTENU__ = " + corps + ";\n",
                      encoding="utf-8")

    print(f"snapshot : {len(fr)} projets (fr/en), "
          f"{len(depots) if depots is not None else 'N/A'} depots, "
          f"portrait {'oui' if portrait else 'non'} -> "
          f"{SORTIE.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
