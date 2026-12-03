# -*- coding: utf-8 -*-
"""Tests du champ « Visiteurs » : lecture du user-agent et identite.

Le back-office doit afficher l'appareil, le systeme, le navigateur, la
ville et un identifiant de retour — jamais la chaine brute seule.

Lancez-le depuis n'importe quel dossier :
    python tests/test_visites.py
"""
import json
import os
import sys
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, "api")

os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
os.environ["DJANGO_DEBUG"] = "1"
os.environ["DJANGO_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "visites.sqlite3")

sys.path.insert(0, BASE)
sys.path.insert(0, os.path.dirname(__file__))

import django
django.setup()

from django.core.management import call_command
call_command("migrate", "--noinput", verbosity=0)

from django.contrib.auth import get_user_model
from django.test import Client

from core import ua
from core.models import Visit

FAILED = []


def check(label, condition, detail=""):
    mark = "OK  " if condition else "KO  "
    print(f"[{mark}] {label}" + (f"  -> {detail}" if not condition else ""))
    if not condition:
        FAILED.append(label)


# ---------------------------------------------------------------------------
# 1. Lecture du user-agent
# ---------------------------------------------------------------------------
UA_IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 "
    "Mobile/15E148 Safari/604.1"
)
UA_EDGE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
UA_SAMSUNG = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918B Build/UP1A.231005.007) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
    "Mobile Safari/537.36"
)
# Chrome reduit le user-agent public : plus de modele, seulement « K ».
UA_REDUIT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
UA_MAC = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UA_GOOGLEBOT = (
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
)

for brut, attendu in [
    (UA_IPHONE, ("iPhone", "iOS 18.1", "Safari 18")),
    (UA_EDGE, ("PC Windows", "Windows 10/11", "Edge 131")),
    (UA_SAMSUNG, ("Samsung SM-S918B", "Android 14", "Chrome 131")),
    (UA_REDUIT, ("Telephone Android", "Android 10", "Chrome 131")),
    (UA_MAC, ("Mac", "macOS", "Chrome 131")),
    (UA_GOOGLEBOT, ("Robot", "", "Googlebot")),
]:
    l = ua.lecture_complete(brut)
    obtenu = (l["appareil"], l["systeme"], l["navigateur"])
    check(f"UA {attendu[0]}", obtenu == attendu, f"obtenu {obtenu}")

check("modele nu marque", ua.depuis_modele("SM-G991B") == "Samsung SM-G991B",
      ua.depuis_modele("SM-G991B"))
check("jeton Chrome ignore", ua.depuis_modele("K") == "", ua.depuis_modele("K"))

# Un code constructeur Huawei seul (« LLD-AL20 ») ne designe rien : la
# marque est ajoutee a l'affichage, donc aussi aux visites deja en base.
for code, marque in [
    ("LLD-AL20", "Huawei LLD-AL20"),
    ("BKK-LX2", "Huawei BKK-LX2"),
    ("Samsung SM-G991B", "Samsung SM-G991B"),  # deja marquee : inchangee
    ("PC Windows", "PC Windows"),               # nom libre : inchange
    ("Google Pixel 9", "Google Pixel 9"),
]:
    check(f"marque {code}", ua.marque_modele(code) == marque,
          ua.marque_modele(code))

# Un script n'est pas un visiteur : il doit se lire « Script / Python »
# plutot que « Inconnu », et sortir des totaux du tableau de bord.
from core.views import BOT_PATTERN

UA_SCRIPTE = "Python-urllib/3.14"
l = ua.lecture_complete(UA_SCRIPTE)
check("UA script",
      (l["appareil"], l["systeme"], l["navigateur"]) == ("Script", "", "Python"), l)
check("script reconnu", ua.est_script(UA_SCRIPTE))
check("vrai navigateur n'est pas un script", not ua.est_script(UA_IPHONE))
check("script marque robot", bool(BOT_PATTERN.search(UA_SCRIPTE)))
check("vrai visiteur n'est pas robot", not BOT_PATTERN.search(UA_IPHONE))

# Nos agents de verification ne sont pas des visiteurs : ni enregistres,
# ni affiches. Sans ce garde-fou, chaque test ouvre une fausse ligne.
UA_OPENCODE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) OpenCode/2.0.29 Chrome/152.0.7977.130 Electron"
)
UA_HEADLESS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) HeadlessChrome/152.0.0.0 Safari/537.36"
)
UA_POWERSHELL = (
    "Mozilla/5.0 (Windows NT; Windows NT 10.0; en-US) "
    "WindowsPowerShell/5.1.26100.1"
)
for nom, brut in [
    ("OpenCode", UA_OPENCODE),
    ("Headless", UA_HEADLESS),
    ("PowerShell", UA_POWERSHELL),
]:
    check(f"automatisation {nom} detectee", ua.est_automatisation(brut), brut)
    check(f"vrai visiteur n'est pas {nom}",
          not ua.est_automatisation(UA_IPHONE), UA_IPHONE)


# ---------------------------------------------------------------------------
# 2. Enregistrement d'une visite enrichie
# ---------------------------------------------------------------------------
client = Client(HTTP_USER_AGENT=UA_IPHONE)

with mock.patch("core.views.geolocaliser",
                return_value=("Antananarivo", "Madagascar")) as geo:
    reponse = client.post(
        "/api/visits/",
        data='{"path":"/projets","referrer":"https://www.google.com/",'
             '"visitor_id":"abc-123_XYZ","screen":"1920x1080",'
             '"language":"fr-FR","timezone":"Europe/Paris"}',
        content_type="application/json",
    )

check("visite acceptee", reponse.status_code == 201, reponse.status_code)
check("geolocalisation demandee", geo.called)
visite = Visit.objects.get()
check("appareil en base", visite.device == "iPhone", visite.device)
check("systeme en base", visite.system == "iOS 18.1", visite.system)
check("navigateur en base", visite.browser == "Safari 18", visite.browser)
check("visiteur conserve", visite.visitor_id == "abc-123_XYZ", visite.visitor_id)
check("ville conservee", visite.city == "Antananarivo", visite.city)
check("pays conserve", visite.country == "Madagascar", visite.country)
check("ecran conserve", visite.screen == "1920x1080", visite.screen)
check("fuseau conserve", visite.timezone == "Europe/Paris", visite.timezone)
check("IP anonymisee", str(visite.ip).endswith(".0.0"), visite.ip)

# Un agent de test n'est pas un visiteur : la requete est refusee et
# rien n'est ecrit en base. Nouveau client = nouvelle session, pour
# contourner le verrou « une visite par session » du client precedent.
avant = Visit.objects.count()
client_test = Client(HTTP_USER_AGENT=UA_HEADLESS)
with mock.patch("core.views.geolocaliser") as geo_test:
    reponse = client_test.post(
        "/api/visits/",
        data='{"path":"/"}',
        content_type="application/json",
    )
check("automatisation refusee", reponse.status_code == 202,
      reponse.status_code)
check("automatisation non enregistree", Visit.objects.count() == avant,
      Visit.objects.count())
check("automatisation sans geolocalisation", not geo_test.called)

# Un visiteur identifie deux fois porte le meme identifiant : c'est ce
# qui permet d'afficher « Retour ».
Visit.objects.create(path="/", visitor_id="abc-123_XYZ", user_agent=UA_IPHONE,
                     ip="41.210.7.9")
Visit.objects.create(path="/", visitor_id="autre", user_agent=UA_EDGE,
                     ip="102.213.8.4")

# ---------------------------------------------------------------------------
# 3. Lecture cote back-office
# ---------------------------------------------------------------------------
User = get_user_model()
if not User.objects.filter(username="angelo").exists():
    User.objects.create_user(username="angelo", password="x")
client.force_login(User.objects.get(username="angelo"))

# La retrogeolocalisation appelle un service externe : on le remplace
# pour que la suite reste hors ligne et deterministe.
with mock.patch("core.views.geolocaliser",
                return_value=("Toamasina", "Madagascar")) as retro:
    reponse = client.get("/api/admin/visits/?limit=10")
    check("admin repond", reponse.status_code == 200, reponse.status_code)
    lignes = {l["id"]: l for l in reponse.json()["results"]}
    check("visites sans ville geolocalisees", retro.called)

premiere = lignes[visite.id]
check("admin renvoie l'appareil", premiere["device"] == "iPhone", premiere)
check("admin renvoie la ville", premiere["city"] == "Antananarivo", premiere)
check("admin renvoie le total", premiere["visits_total"] == 2, premiere)
check("admin renvoie l'ecran", premiere["screen"] == "1920x1080", premiere)
check("visiteur solitaire = 1",
      next(l for l in lignes.values() if l["visitor_id"] == "autre")["visits_total"] == 1)

# ---------------------------------------------------------------------------
# 4. Visite d'avant la fonctionnalite : identite vide en base
# ---------------------------------------------------------------------------
Visit.objects.filter(pk=visite.pk).update(
    visitor_id="", device="", system="", browser="",
    screen="", language="", timezone="", city="", country="",
)
with mock.patch("core.views.geolocaliser",
                return_value=("Toamasina", "Madagascar")):
    reponse = client.get("/api/admin/visits/?limit=10")
ancienne = {l["id"]: l for l in reponse.json()["results"]}[visite.id]
check("ancienne visite : appareil relu",
      ancienne["device"] == "iPhone" and ancienne["browser"] == "Safari 18",
      ancienne)
check("ancienne visite : total a zero", ancienne["visits_total"] == 0, ancienne)

# ---------------------------------------------------------------------------
# 5. Marque ajoutee a l'affichage d'un code constructeur deja en base
# ---------------------------------------------------------------------------
Visit.objects.filter(pk=visite.pk).update(device="LLD-AL20")
with mock.patch("core.views.geolocaliser", return_value=("", "")):
    reponse = client.get("/api/admin/visits/?limit=10")
marquee = {l["id"]: l for l in reponse.json()["results"]}[visite.id]
check("code Huawei marque a l'affichage",
      marquee["device"] == "Huawei LLD-AL20", marquee["device"])
Visit.objects.filter(pk=visite.pk).update(device="iPhone")

# ---------------------------------------------------------------------------
# 6. Suppression d'une visite depuis le back-office
# ---------------------------------------------------------------------------
reponse = client.delete(f"/api/admin/visits/{visite.pk}/")
check("suppression : 200", reponse.status_code == 200, reponse.status_code)
check("suppression : sortie de la base",
      not Visit.objects.filter(pk=visite.pk).exists())
check("suppression : reponse exploitable",
      bool(reponse.json().get("detail")), reponse.json())

reponse = client.delete(f"/api/admin/visits/{visite.pk}/")
check("suppression d'une visite inconnue : 404",
      reponse.status_code == 404, reponse.status_code)

cible = Visit.objects.first()
reponse = client.get(f"/api/admin/visits/{cible.pk}/")
check("DELETE exige : 405 sur GET",
      reponse.status_code == 405, reponse.status_code)

# Sans session, rien ne part.
hors = Client()
reponse = hors.delete(f"/api/admin/visits/{cible.pk}/")
check("suppression refusee hors admin",
      reponse.status_code == 401, reponse.status_code)
check("visite intacte hors admin", Visit.objects.filter(pk=cible.pk).exists())

# ---------------------------------------------------------------------------
# 7. Mise en cache : publique pour le CDN, interdite pour le back-office
# ---------------------------------------------------------------------------
reponse = client.get("/api/projects/")
cache_public = reponse.headers.get("Cache-Control", "")
check("projets : reponse publique cachable",
      cache_public.startswith("public,"), cache_public)
check("projets : conservee par le CDN de Vercel",
      "s-maxage=300" in cache_public, cache_public)
check("projets : servie sans attendre Render apres expiration",
      "stale-while-revalidate" in cache_public, cache_public)

with mock.patch("core.views.geolocaliser", return_value=("", "")):
    reponse = client.get("/api/admin/visits/")
cache_admin = reponse.headers.get("Cache-Control", "")
check("admin : mise en cache interdite", "no-store" in cache_admin,
      cache_admin)

# ---------------------------------------------------------------------------
# 8. Instantane statique : le visiteur voit tout sans appel reseau
# ---------------------------------------------------------------------------
fichier_instantane = os.path.join(ROOT, "src", "data", "contenu.js")
check("instantane : fichier present", os.path.exists(fichier_instantane),
      fichier_instantane)

donnees = None
if os.path.exists(fichier_instantane):
    with open(fichier_instantane, encoding="utf-8") as flux:
        texte = flux.read()
    morceau = texte.split("window.__CONTENU__ = ", 1)[-1].rstrip().rstrip(";")
    try:
        donnees = json.loads(morceau)
        check("instantane : JSON valide", True)
    except json.JSONDecodeError as exc:
        check("instantane : JSON valide", False, str(exc))

if donnees is not None:
    projets_fr = (donnees.get("projets") or {}).get("fr") or []
    projets_en = (donnees.get("projets") or {}).get("en") or []
    check("instantane : projets fr presents", len(projets_fr) > 0,
          str(len(projets_fr)))
    check("instantane : projets en presents", len(projets_en) > 0,
          str(len(projets_en)))
    check("instantane : profil present", bool(donnees.get("profil")))
    depots = donnees.get("depots")
    check("instantane : depots (liste ou null)",
          depots is None or isinstance(depots, list), type(depots).__name__)

    # Chaque image citee doit exister dans le depot : sinon la carte
    # afficherait une image cassee au premier affichage.
    images = [donnees["profil"].get("photo")]
    images += [projet.get("image") for projet in projets_fr]
    absentes = [
        url for url in images
        if url and url.startswith("/assets/")
        and not os.path.exists(os.path.join(ROOT, "src", url.lstrip("/")))
    ]
    check("instantane : images en place", not absentes, ",".join(absentes))

# L'ordre des scripts garantit que window.__CONTENU__ existe quand
# script.js appelle init().
with open(os.path.join(ROOT, "src", "index.html"), encoding="utf-8") as flux:
    html = flux.read()
position_instantane = html.find("data/contenu.js")
position_front = html.find("js/script.js")
check("index.html : instantane charge avant script.js",
      position_instantane != -1 and position_front != -1
      and position_instantane < position_front,
      f"contenu={position_instantane} script={position_front}")

with open(os.path.join(ROOT, "src", "js", "script.js"),
          encoding="utf-8") as flux:
    front = flux.read()
check("script.js : lit l'instantane", "__CONTENU__" in front)

print()
if FAILED:
    print(f"RESULTAT: {len(FAILED)} TEST(S) ECHOUENT")
    sys.exit(1)
print("RESULTAT: TOUS LES TESTS PASSENT")
