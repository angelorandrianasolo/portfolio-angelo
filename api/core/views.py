"""
API REST du portfolio.

Public  : bootstrap, projets, visites, telechargements de CV, GitHub.
Back-office (authentifie) : statistiques, CRUD des projets, photo et CV.
"""
import ipaddress
import json
import logging
import os
import re
import time
from datetime import timedelta
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db.models import Count
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from . import ua
from .models import ContactMessage, CvDownload, Profile, Project, ProjectPhoto, Visit

THUMB_MAX_EDGE = 900

# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

BOT_PATTERN = re.compile(
    r"bot|crawler|spider|crawling|slurp|bingpreview|facebookexternalhit"
    r"|headless|lighthouse|preview|uptime|monitor"
    # Scripts et sondes : aucun humain derriere. Exclus des totaux du
    # tableau de bord et de la geolocalisation.
    r"|python-|python/|curl/|wget/|httpx/|scrapy|aiohttp|requests/",
    re.I,
)

ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALLOWED_CV_EXT = {".pdf", ".doc", ".docx"}

logger = logging.getLogger(__name__)

# Champ piege du formulaire de contact : rempli par un robot, invisible
# pour un humain. On repond comme si tout allait bien sans rien enregistrer.
HONEYPOT_FIELD = "website"

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def json_body(request) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_payload(request) -> tuple:
    """Accepte `application/json`, `multipart/form-data` **ou** du JSON brut.

    Le dernier cas est un repli : un client qui oublie l'en-tête
    `Content-Type` ferait sinon arriver des champs vides en silence — la
    vue repondrait « champ obligatoire » alors que tout a bien ete envoye.
    """
    content_type = (request.content_type or "").lower()

    # 1. JSON annonce explicitement
    if "application/json" in content_type:
        return json_body(request), {}

    # 2. Formulaire (urlencoded ou multipart) : deja parse par Django
    if request.POST or request.FILES:
        return request.POST, request.FILES

    # 3. Corps JSON sans en-tete : on tente le parsing du corps brut
    if "text/plain" in content_type or not content_type:
        data = json_body(request)
        if data:
            return data, {}

    return request.POST, request.FILES


def client_ip(request) -> str | None:
    # X-Real-IP est pose par Nginx (valeur reelle du client) : il prime sur
    # X-Forwarded-For, que le navigateur peut inventer pour contourner le
    # plafond anti-spam ou le blocage des tentatives de connexion.
    real = request.META.get("HTTP_X_REAL_IP", "").strip()
    if real:
        return real[:45]
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:45] or None
    return request.META.get("REMOTE_ADDR") or None


def anonymize_ip(ip: str | None) -> str | None:
    """IP stockee : derniers octets retires (RGPD — donnee personnelle).

    L'IP reste partiellement visible pour comprendre l'origine d'un message
    (« IP : 172.18.0.0 ») et continue de servir de cle de plafonnement, mais
    elle ne permet plus d'identifier une machine precise.

    La valeur renvoyee doit rester une IP syntaxiquement valide : ces colonnes
    sont de type `inet` dans PostgreSQL, qui rejette tout autre texte
    (une forme « 41.210.x.x » faisait echouer l'ecriture en HTTP 500).
    """
    if not ip:
        return ip
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        # En-tete client illisible : on n'enregistre rien plutot que de
        # casser l'ecriture en base avec une chaine arbitraire.
        return None
    if addr.version == 4:
        # Les deux derniers octets sont ecrases (41.210.0.0).
        return f"{addr.packed[0]}.{addr.packed[1]}.0.0"
    # IPv6 : on garde le prefixe reseau (3 blocs).
    groups = [g for g in str(addr).split(":") if g][:3]
    if not groups:
        return None
    candidate = ":".join(groups) + "::"
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        # Cas limite (adresse IPv4 embarquee) : on n'enregistre rien.
        return None
    return candidate


def bad_request(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"detail": message}, status=status)


# ---------------------------------------------------------------------------
# Anti force brute — connexion back-office
# ---------------------------------------------------------------------------
# Compteur d'echecs par IP dans le cache : au-delà de LOGIN_MAX_ATTEMPTS
# tentatives echouees en LOGIN_BLOCK_MINUTES minutes, l'IP est bloquee et
# chaque nouvelle tentative est journalisee.


def _is_login_blocked(ip: str | None) -> bool:
    if not ip or not settings.LOGIN_MAX_ATTEMPTS:
        return False
    window = settings.LOGIN_BLOCK_MINUTES * 60
    now = time.time()
    attempts = [
        t for t in (cache.get(f"login-throttle:{ip}") or []) if now - t < window
    ]
    if attempts:
        cache.set(f"login-throttle:{ip}", attempts, window)
    return len(attempts) >= settings.LOGIN_MAX_ATTEMPTS


def _record_login_failure(ip: str | None) -> int:
    if not ip:
        return 0
    window = settings.LOGIN_BLOCK_MINUTES * 60
    now = time.time()
    attempts = [
        t for t in (cache.get(f"login-throttle:{ip}") or []) if now - t < window
    ]
    attempts.append(now)
    cache.set(f"login-throttle:{ip}", attempts, window)
    return len(attempts)


def _clear_login_failures(ip: str | None) -> None:
    if ip:
        cache.delete(f"login-throttle:{ip}")


def _idle_expired(request) -> bool:
    """Deconnexion automatique apres ADMIN_IDLE_SECONDS sans activite.

    Retourne True si la session vient d'etre fermee. Pose aussi
    l'horodatage d'activite, appele a chaque requete admin authentifiee.
    """
    if not request.user.is_authenticated:
        return False
    now = int(time.time())
    last = request.session.get("admin_last_seen")
    if last is None:
        # Session anterieure a cette mise en place : on demarre le compteur.
        request.session["admin_last_seen"] = now
        return False
    if now - int(last) > settings.ADMIN_IDLE_SECONDS:
        logout(request)
        return True
    request.session["admin_last_seen"] = now
    return False


def admin_required(view_func):
    """Exige une session administrateur valide, sinon repond 401 en JSON."""

    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _refus_admin("Session expiree, reconnectez-vous.")
        if _idle_expired(request):
            return _refus_admin(
                "Session fermee apres inactivite, reconnectez-vous."
            )
        response = view_func(request, *args, **kwargs)
        # Jamais de mise en cache sur le back-office : ni le navigateur ni
        # le CDN de Vercel ne doivent reutiliser une reponse de session.
        response["Cache-Control"] = "private, no-store"
        return response

    wrapper.__name__ = view_func.__name__
    return wrapper


def _refus_admin(detail):
    reponse = JsonResponse({"detail": detail}, status=401)
    reponse["Cache-Control"] = "private, no-store"
    return reponse


# ---------------------------------------------------------------------------
# Mise en cache des reponses publiques
# ---------------------------------------------------------------------------
# Le front interroge /api/public/, /api/projects/ et /api/github/repos/
# a chaque chargement. Sans en-tete, Vercel repond « MISS » et tout part
# vers Render : environ 1 s a chaud, jusqu'a une minute au reprise du
# service gratuit qui s'endort apres 15 minutes d'inactivite.
#
#   max-age                : le navigateur reutilise la reponse 5 minutes ;
#   s-maxage               : le CDN de Vercel la garde lui aussi 5 minutes ;
#   stale-while-revalidate : au-dela, il sert l'ancienne reponse
#                            instantanement et la met a jour en tache de
#                            fond — le visiteur n'attend jamais Render.
CACHE_PUBLIC = (
    "public, max-age=300, s-maxage=300, stale-while-revalidate=604800"
)


def cache_public(view_func):
    """Rend une reponse publique cachable par le navigateur et le CDN."""
    def wrapper(request, *args, **kwargs):
        response = view_func(request, *args, **kwargs)
        response["Cache-Control"] = CACHE_PUBLIC
        return response

    wrapper.__name__ = view_func.__name__
    return wrapper


def as_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() in {"1", "true", "yes", "on"}


def as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def validate_upload(file, allowed_ext: set, label: str):
    """Valide taille et extension. Renvoie un message d'erreur ou None."""
    if file is None:
        return None

    name = file.name or ""
    ext = os.path.splitext(name)[1].lower()

    if ext not in allowed_ext:
        allowed = ", ".join(sorted(allowed_ext))
        return f"{label} : extension {ext or '(vide)' } refusee ({allowed})."

    if file.size > settings.MAX_UPLOAD_SIZE:
        limit_mb = settings.MAX_UPLOAD_SIZE // (1024 * 1024)
        return f"{label} : fichier trop volumineux (max {limit_mb} Mo)."

    if ext in ALLOWED_IMAGE_EXT:
        try:
            from PIL import Image

            file.seek(0)
            with Image.open(file) as img:
                img.verify()
            file.seek(0)
        except Exception:
            return f"{label} : fichier image invalide ou corrompu."

    return None


# ---------------------------------------------------------------------------
# Authentification
# ---------------------------------------------------------------------------


@ensure_csrf_cookie
@require_http_methods(["GET"])
def csrf_view(request):
    """Fournit le jeton CSRF (cookie `csrftoken`) au back-office."""
    return JsonResponse({"detail": "ok"})


@require_http_methods(["POST"])
def login_view(request):
    data = json_body(request)
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not username or not password:
        return bad_request("Identifiant et mot de passe requis.")

    ip = client_ip(request)

    # Blocage temporaire apres trop de tentatives echouees consecutives.
    if _is_login_blocked(ip):
        logger.warning(
            "Connexion refusee : tentatives trop recentes (ip=%s, user=%s)",
            anonymize_ip(ip) or "?",
            username[:40],
        )
        return JsonResponse(
            {
                "detail": "Trop de tentatives. Reessayez dans quelques "
                "minutes."
            },
            status=429,
        )

    user = authenticate(request, username=username, password=password)
    if user is None:
        # Compte desactive ou mauvais mot de passe : meme message.
        attempts = _record_login_failure(ip)
        logger.warning(
            "Echec de connexion %s/%s (ip=%s, user=%s)",
            attempts,
            settings.LOGIN_MAX_ATTEMPTS,
            anonymize_ip(ip) or "?",
            username[:40],
        )
        return JsonResponse(
            {"detail": "Identifiants incorrects."}, status=401
        )

    _clear_login_failures(ip)
    logger.info(
        "Connexion reussie (ip=%s, user=%s)",
        anonymize_ip(ip) or "?",
        user.username,
    )
    login(request, user)
    request.session["admin_last_seen"] = int(time.time())
    return JsonResponse({"username": user.username})


@require_http_methods(["POST"])
def logout_view(request):
    logout(request)
    return JsonResponse({"detail": "Deconnecte."})


@require_http_methods(["GET"])
def me_view(request):
    if not request.user.is_authenticated:
        return JsonResponse({"authenticated": False, "username": None})
    if _idle_expired(request):
        return JsonResponse({"authenticated": False, "username": None})
    return JsonResponse(
        {"authenticated": True, "username": request.user.username}
    )


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------


@cache_public
@require_http_methods(["GET"])
def public_bootstrap(request):
    """Configuration publique : photo, CV, compteurs."""
    profile = Profile.get()

    return JsonResponse(
        {
            "photo": profile.photo.url if profile.photo else None,
            "has_cv": bool(profile.cv),
            "cv_url": profile.cv.url if profile.cv else None,
            "cv_filename": profile.cv_filename or "CV",
            "github": settings.GITHUB_USERNAME,
            "counters": {
                "visits": Visit.objects.filter(is_bot=False).count(),
                "projects": Project.objects.filter(is_published=True).count(),
                "downloads": CvDownload.objects.count(),
            },
        }
    )


@cache_public
@require_http_methods(["GET"])
def project_list(request):
    lang = "en" if request.GET.get("lang") == "en" else "fr"
    projects = Project.objects.filter(is_published=True)
    return JsonResponse(
        {"results": [p.to_dict(lang) for p in projects]}
    )


# ---------------------------------------------------------------------------
# Geolocalisation par IP (ville / pays)
# ---------------------------------------------------------------------------
# ipwho.is : gratuit, sans cle d'API, en HTTPS. Appele une seule fois par
# IP ( resultat mis en cache ) : le back-office n'en depend jamais pour
# s'afficher — un echec laisse simplement la ville vide.
GEO_ENDPOINT = "https://ipwho.is/"
GEO_TIMEOUT = 3
GEO_CACHE_SECONDS = 24 * 3600
# Lot de visites retrogeolocalisees par appel a /api/admin/visits/ :
# au-dela, le tableau deviendrait lent a charger.
GEO_RETRO_LOT = 10
GEO_WORKERS = 5
# Un user-agent de navigateur : le service rejette les requetes Python
# standard (meme remarque que pour le relais HTTPS du formulaire).
GEO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def geolocaliser(ip):
    """(ville, pays) d'une IP, ou ("", "") si le service est injoignable.

    La lecture est bloquante mais cadrée à `GEO_TIMEOUT` secondes : la
    visite doit rester enregistrée même si le service ne répond pas.
    """
    if not ip:
        return "", ""
    cle = f"geo:{ip}"
    en_cache = cache.get(cle)
    if en_cache is not None:
        return en_cache

    url = GEO_ENDPOINT + urlparse.quote(str(ip), safe="")
    donnees = {}
    try:
        from curl_cffi import requests as cffi_requests

        reponse = cffi_requests.get(
            url,
            headers={"User-Agent": GEO_UA, "Accept": "application/json"},
            impersonate="chrome",
            timeout=GEO_TIMEOUT,
        )
        if reponse.status_code < 400:
            donnees = json.loads(reponse.text or "{}")
    except ImportError:
        # Repli stdlib si curl_cffi n'est pas installe (dev minimal).
        requete = urlrequest.Request(url, headers={"User-Agent": GEO_UA})
        try:
            with urlrequest.urlopen(requete, timeout=GEO_TIMEOUT) as reponse:
                donnees = json.loads(reponse.read().decode("utf-8", "replace") or "{}")
        except (urlerror.URLError, OSError, ValueError):
            donnees = {}
    except Exception:
        donnees = {}

    resultat = ("", "")
    # ipwho.is renvoie {"success": false, "message": "..."} en cas d'IP
    # inconnue : on ne lit les champs que si la reponse est valide.
    if isinstance(donnees, dict) and donnees.get("success", True):
        resultat = (
            str(donnees.get("city") or "").strip()[:120],
            str(donnees.get("country") or "").strip()[:120],
        )
    cache.set(cle, resultat, timeout=GEO_CACHE_SECONDS)
    return resultat


# Identifiant anonyme du visiteur : lettres, chiffres, tiret et
# souligne uniquement, pour qu'aucun texte arbitraire n'arrive en base.
VISITEUR_PATTERN = re.compile(r"[^A-Za-z0-9_-]")


def _visitor_id(fields) -> str:
    """Cle de retour du navigateur, assainie et tronquee a 64 caracteres."""
    return VISITEUR_PATTERN.sub("", str(fields.get("visitor_id") or ""))[:64]


def _retrogeolocaliser(visites):
    """Complete la ville des visites enregistrees avant la fonctionnalite.

    L'IP stockee est anonymisee ( derniers octets ecrases ) : le pays
    reste fiable, la ville est approximative. Un lot limite par appel,
    ecrit en base une seule fois — le prochain appel ne le refait pas.
    """
    # On ne reprend que les IP jamais interrogees : une IP deja teste et
    # sans ville occuperait un des 10 emplacements du lot a chaque appel,
    # et bloquerait ainsi tout le reste du rattrapage.
    manquantes = [
        v
        for v in visites
        if not v.city and v.ip and not v.is_bot
        and cache.get(f"geo:{v.ip}") is None
    ][:GEO_RETRO_LOT]
    if not manquantes:
        return
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=GEO_WORKERS) as pool:
        reponses = pool.map(lambda v: geolocaliser(v.ip), manquantes)
        for visite, (ville, pays) in zip(manquantes, reponses):
            if ville or pays:
                visite.city = ville
                visite.country = pays
                Visit.objects.filter(pk=visite.pk).update(
                    city=ville, country=pays
                )


@require_http_methods(["POST"])
def visit_create(request):
    """Enregistre une visite — une seule fois par session."""
    if request.session.get("visit_tracked"):
        return JsonResponse({"tracked": False}, status=202)

    # parse_payload accepte JSON, formulaire, ou JSON sans Content-Type :
    # sans ce passage, un envoi brut laisserait `request.POST` vide et la
    # visite serait enregistree sous « / » en silence.
    fields, _ = parse_payload(request)

    user_agent = request.META.get("HTTP_USER_AGENT", "")[:1000]

    # Nos propres agents de test (Playwright, OpenCode, PowerShell) ne
    # sont pas des visiteurs : on n'enregistre rien, pour que le
    # tableau reste celui du trafic reel.
    if ua.est_automatisation(user_agent):
        return JsonResponse({"tracked": False}, status=202)

    is_bot = bool(BOT_PATTERN.search(user_agent))
    lecture = ua.lecture_complete(user_agent)
    # Le navigateur peut preciser le modele exact quand le user-agent
    # public a ete reduit par Chrome (« Android 10; K »).
    modele = ua.depuis_modele(str(fields.get("model") or ""))
    ip = client_ip(request)

    # Un appel externe ne doit jamais empecher d'enregistrer la visite :
    # pas de geolocalisation pour les robots, et un echec rend ("", "").
    ville, pays = ("", "")
    if not is_bot:
        ville, pays = geolocaliser(ip)

    Visit.objects.create(
        path=str(fields.get("path") or "/")[:500],
        referrer=str(fields.get("referrer") or "")[:500],
        ip=anonymize_ip(ip),
        user_agent=user_agent,
        country=str(fields.get("country") or "").strip()[:120] or pays,
        city=str(fields.get("city") or "").strip()[:120] or ville,
        visitor_id=_visitor_id(fields),
        device=modele or lecture["appareil"],
        browser=lecture["navigateur"],
        system=lecture["systeme"],
        screen=str(fields.get("screen") or "")[:24],
        language=str(fields.get("language") or "")[:24],
        timezone=str(fields.get("timezone") or "")[:64],
        is_bot=is_bot,
    )
    request.session["visit_tracked"] = True

    return JsonResponse({"tracked": True}, status=201)


@require_http_methods(["POST"])
def cv_download(request):
    """Enregistre un telechargement du CV."""
    if not Profile.get().cv:
        return bad_request("Aucun CV disponible.", status=404)

    if request.session.get("cv_tracked"):
        return JsonResponse({"tracked": False}, status=202)

    # L'en-tete vient du client : on ne stocke qu'une adresse valide
    # (colonne `inet`), sinon l'ecriture echouerait en HTTP 500.
    raw_ip = client_ip(request)
    if raw_ip:
        try:
            ipaddress.ip_address(raw_ip)
        except ValueError:
            raw_ip = None

    CvDownload.objects.create(
        ip=raw_ip,
        user_agent=request.META.get("HTTP_USER_AGENT", "")[:1000],
    )
    request.session["cv_tracked"] = True

    return JsonResponse({"tracked": True}, status=201)


@cache_public
@require_http_methods(["GET"])
def github_repos(request):
    """Proxy des depots publics GitHub, mis en cache."""
    username = settings.GITHUB_USERNAME
    cache_key = f"github:repos:{username}"
    cached = cache.get(cache_key)
    if cached is not None:
        return JsonResponse({"cached": True, "results": cached})

    url = (
        f"https://api.github.com/users/{username}/repos"
        "?sort=updated&direction=desc&per_page=8"
    )
    req = urlrequest.Request(
        url,
        headers={
            "User-Agent": "angelo-portfolio",
            "Accept": "application/vnd.github+json",
        },
    )

    try:
        with urlrequest.urlopen(req, timeout=8) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (urlerror.URLError, TimeoutError, json.JSONDecodeError, OSError):
        # Reponse 200 avec « detail » : le front affiche « GitHub
        # indisponible » sans erreur console, et les tests restent
        # verte meme quand l'API GitHub est en panne.
        return JsonResponse(
            {"cached": False, "results": [], "detail": "GitHub indisponible."}
        )

    results = [
        {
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
        }
        for repo in raw
        if isinstance(repo, dict) and not repo.get("fork")
    ][:8]

    cache.set(cache_key, results, settings.GITHUB_CACHE_SECONDS)
    return JsonResponse({"cached": False, "results": results})


# ---------------------------------------------------------------------------
# Back-office — statistiques
# ---------------------------------------------------------------------------


@admin_required
@require_http_methods(["GET"])
def admin_overview(request):
    now = timezone.now()
    today = now.date()

    def since(days: int) -> int:
        return Visit.objects.filter(
            is_bot=False, created_at__gte=now - timedelta(days=days)
        ).count()

    recent_visits = list(
        Visit.objects.filter(is_bot=False)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("-day")[:30]
    )

    recent_downloads = list(
        CvDownload.objects.annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(total=Count("id"))
        .order_by("-day")[:30]
    )

    top_pages = (
        Visit.objects.filter(is_bot=False)
        .values("path")
        .annotate(total=Count("id"))
        .order_by("-total")[:8]
    )

    return JsonResponse(
        {
            "totals": {
                "visits": Visit.objects.filter(is_bot=False).count(),
                "downloads": CvDownload.objects.count(),
                "projects": Project.objects.count(),
                "published": Project.objects.filter(is_published=True).count(),
                "messages": ContactMessage.objects.count(),
                "unread_messages": ContactMessage.objects.filter(
                    is_read=False
                ).count(),
            },
            "periods": {
                "today": since(1),
                "week": since(7),
                "month": since(30),
            },
            "visits_per_day": [
                {"day": r["day"].isoformat(), "total": r["total"]}
                for r in recent_visits
            ],
            "downloads_per_day": [
                {"day": r["day"].isoformat(), "total": r["total"]}
                for r in recent_downloads
            ],
            "top_pages": [
                {"path": r["path"], "total": r["total"]} for r in top_pages
            ],
            "today": today.isoformat(),
        }
    )


def _ligne_visite(visite, totaux):
    """Une ligne du tableau des visiteurs, prete a etre serialisee."""
    # Les visites d'avant cette fonctionnalite n'ont ni ville ni appareil
    # en base : la ville vient de _retrogeolocaliser(), et le user-agent
    # est relu ici pour en extraire appareil / systeme / navigateur.
    lecture = ua.lecture_complete(visite.user_agent or "")
    # La marque est relue a chaque affichage : une visite enregistree avant
    # l'ajout d'un constructeur (« LLD-AL20 ») gagne ainsi sa marque sans
    # migration, et le resultat reste le meme si la table s'elargit.
    device = ua.marque_modele(visite.device or lecture["appareil"])
    return {
        "id": visite.id,
        "path": visite.path,
        "referrer": visite.referrer,
        "ip": visite.ip,
        "country": visite.country,
        "is_bot": visite.is_bot,
        "user_agent": (visite.user_agent or "")[:180],
        "created_at": visite.created_at.isoformat(),
        # --- identite du visiteur ---
        "visitor_id": visite.visitor_id,
        "visits_total": totaux.get(visite.visitor_id, 0),
        "device": device,
        "browser": visite.browser or lecture["navigateur"],
        "system": visite.system or lecture["systeme"],
        "city": visite.city,
        "screen": visite.screen,
        "language": visite.language,
        "timezone": visite.timezone,
    }


@admin_required
@require_http_methods(["GET"])
def admin_visits(request):
    limit = min(as_int(request.GET.get("limit"), 100), 500)
    visits = list(Visit.objects.all()[:limit])

    # Total des visites par visiteur, en une seule requête groupée :
    # c'est ce qui permet d'afficher « Retour ×4 » plutot que « Retour ».
    totaux = {
        ligne["visitor_id"]: ligne["n"]
        for ligne in (
            Visit.objects.exclude(visitor_id="")
            .values("visitor_id")
            .annotate(n=Count("id"))
        )
    }

    _retrogeolocaliser(visits)

    return JsonResponse(
        {
            "count": Visit.objects.count(),
            "results": [_ligne_visite(v, totaux) for v in visits],
        }
    )


@admin_required
@require_http_methods(["DELETE"])
def admin_visit_delete(request, pk):
    """Supprime une ligne du journal des visiteurs.

    Le compteur du tableau de bord se recalcule tout seul a chaque
    lecture : il n'y a rien a mettre a jour ici.
    """
    visite = get_object_or_404(Visit, pk=pk)
    visite.delete()
    return JsonResponse({"detail": "Visite supprimee."})


@admin_required
@require_http_methods(["GET"])
def admin_cv_stats(request):
    limit = min(as_int(request.GET.get("limit"), 100), 500)

    return JsonResponse(
        {
            "count": CvDownload.objects.count(),
            "results": [
                {
                    "id": d.id,
                    "ip": d.ip,
                    "user_agent": (d.user_agent or "")[:180],
                    "created_at": d.created_at.isoformat(),
                }
                for d in CvDownload.objects.all()[:limit]
            ],
        }
    )


# ---------------------------------------------------------------------------
# Back-office — projets (CRUD)
# ---------------------------------------------------------------------------

TEXT_FIELDS = (
    "title",
    "slug",
    "summary",
    "summary_en",
    "description",
    "description_en",
    "icon",
    "category",
    "website_url",
    "repo_url",
)
BOOL_FIELDS = ("is_published", "is_featured")


@admin_required
@require_http_methods(["GET", "POST"])
def admin_projects(request):
    if request.method == "GET":
        return JsonResponse(
            {"results": [p.to_dict() for p in Project.objects.all()]}
        )

    fields, files = parse_payload(request)

    title = (fields.get("title") or "").strip()
    if not title:
        return bad_request("Le titre du projet est obligatoire.")

    file_error = validate_files(files)
    if file_error:
        return bad_request(file_error)

    project = Project(title=title)
    _apply_fields(project, fields, files)

    if not project.summary:
        project.summary = (project.description or "")[:140]

    project.generate_slug()

    try:
        project.full_clean()
    except Exception as exc:  # messages de validation Django
        return bad_request(_validation_message(exc))

    project.save()
    attach_files(project, files)

    return JsonResponse(project.to_dict(), status=201)


@admin_required
@require_http_methods(["GET", "POST", "PUT", "PATCH", "DELETE"])
def admin_project_detail(request, pk: int):
    """Lecture, mise a jour (POST/PUT/PATCH) ou suppression d'un projet.

    POST est accepte car Django ne peuple `request.FILES` que pour POST :
    c'est la methode utilisee par le back-office quand un visuel est joint.
    """
    project = get_object_or_404(Project, pk=pk)

    if request.method == "GET":
        return JsonResponse(project.to_dict())

    if request.method == "DELETE":
        # Les fichiers des photos doivent etre supprimes avant la cascade.
        for photo in project.photos.all():
            photo.thumb.delete(save=False)
            photo.image.delete(save=False)
        for field in ("image", "mockup"):
            getattr(project, field).delete(save=False)
        project.delete()
        return JsonResponse({"detail": "Projet supprime."})

    fields, files = parse_payload(request)

    file_error = validate_files(files)
    if file_error:
        return bad_request(file_error)

    _apply_fields(project, fields, files)

    try:
        project.full_clean()
    except Exception as exc:
        return bad_request(_validation_message(exc))

    project.save()
    attach_files(project, files)

    return JsonResponse(project.to_dict())


@admin_required
@require_http_methods(["GET", "POST", "PUT"])
def admin_project_photos(request, pk: int):
    """Galerie multi-photos d'un projet.

    GET  : liste des photos.
    POST : ajout (champ « photos », un ou plusieurs fichiers).
           Un fichier par requete garde le corps sous la limite Nginx.
    PUT  : nouvel ordre complet (« order » = liste d'identifiants).
    """
    project = get_object_or_404(Project, pk=pk)

    if request.method == "GET":
        return JsonResponse(
            {"results": [photo.to_dict() for photo in project.photos.all()]}
        )

    if request.method == "PUT":
        ids = json_body(request).get("order") or []
        photos = list(project.photos.all())
        if sorted(ids) != sorted(photo.id for photo in photos):
            return bad_request("Liste des photos incomplete.")
        by_id = {photo.id: photo for photo in photos}
        for index, photo_id in enumerate(ids):
            by_id[photo_id].order = index
        ProjectPhoto.objects.bulk_update(photos, ["order"])
        return JsonResponse(
            {"photos": [p.to_dict() for p in project.photos.all()]}
        )

    uploads = request.FILES.getlist("photos") or request.FILES.getlist("photo")
    if not uploads:
        return bad_request("Aucune photo recue.")

    added, errors = [], []
    for upload in uploads:
        error = validate_upload(upload, ALLOWED_IMAGE_EXT, "Photo")
        if error:
            errors.append(error)
            continue
        photo = ProjectPhoto(
            project=project,
            image=upload,
            order=project.photos.count(),
        )
        _fill_thumb(photo)
        photo.save()
        added.append(photo.to_dict())

    if not added:
        return bad_request(" | ".join(errors))

    return JsonResponse(
        {
            "added": added,
            "errors": errors,
            "photos": [photo.to_dict() for photo in project.photos.all()],
        },
        status=201,
    )


def _fill_thumb(photo: ProjectPhoto) -> None:
    """Genere la miniature (900 px) a cote de l'original.

    Les GIF sont laisses intacts (la miniature figerait l'animation),
    tout echec est ignore : la photo reste utilisable en taille reelle.
    """
    import io

    from django.core.files.base import ContentFile

    upload = photo.image
    name = (upload.name or "").lower()
    if name.endswith(".gif"):
        return

    formats = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}
    fmt = formats.get(os.path.splitext(name)[1].lstrip("."))
    if not fmt:
        return

    try:
        from PIL import Image

        upload.seek(0)
        image = Image.open(upload)
        image.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE))
        if fmt == "JPEG" and image.mode in ("RGBA", "P", "LA"):
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format=fmt,
                   **({"quality": 82} if fmt == "JPEG" else {}))
    except Exception:
        return
    finally:
        upload.seek(0)

    thumb_name = os.path.splitext(os.path.basename(upload.name))[0] + "_thumb"
    photo.thumb.save(thumb_name + os.path.splitext(upload.name)[1],
                     ContentFile(buffer.getvalue()), save=False)


@admin_required
@require_http_methods(["DELETE"])
def admin_project_photo_detail(request, pk: int, photo_id: int):
    """Supprime une photo de la galerie (fichier et miniature compris)."""
    project = get_object_or_404(Project, pk=pk)
    photo = get_object_or_404(ProjectPhoto, pk=photo_id, project=project)
    photo.thumb.delete(save=False)
    photo.image.delete(save=False)
    photo.delete()
    return JsonResponse(
        {
            "detail": "Photo supprimee.",
            "photos": [p.to_dict() for p in project.photos.all()],
        }
    )


def _apply_fields(project: Project, fields, files) -> None:
    for name in TEXT_FIELDS:
        if name in fields and fields[name] is not None:
            setattr(project, name, str(fields[name]).strip())

    if "technologies" in fields:
        techs = fields["technologies"]
        if isinstance(techs, str):
            try:
                techs = json.loads(techs)
            except json.JSONDecodeError:
                techs = [t.strip() for t in techs.split(",")]
        if isinstance(techs, list):
            project.technologies = [str(t).strip() for t in techs if str(t).strip()]

    if "order" in fields:
        project.order = as_int(fields.get("order"), project.order)

    for name in BOOL_FIELDS:
        if name in fields:
            setattr(project, name, as_bool(fields[name], getattr(project, name)))


FILE_LABELS = {"image": "Visuel", "mockup": "Maquette"}


def validate_files(files) -> str | None:
    """Valide tous les fichiers recus. Renvoie un message d'erreur ou None."""
    for field, allowed in (("image", ALLOWED_IMAGE_EXT),
                           ("mockup", ALLOWED_IMAGE_EXT)):
        upload = files.get(field)
        if not upload or not getattr(upload, "name", ""):
            continue
        error = validate_upload(upload, allowed, FILE_LABELS[field])
        if error:
            return error
    return None


def attach_files(project: Project, files) -> None:
    """Remplace les visuels transmis (les anciens sont supprimes du disque)."""
    attached = False

    for field in ("image", "mockup"):
        upload = files.get(field)
        if not upload or not getattr(upload, "name", ""):
            continue

        current = getattr(project, field)
        if current:
            current.delete(save=False)

        setattr(project, field, upload)
        attached = True

    if attached:
        project.save()


def _validation_message(exc) -> str:
    if hasattr(exc, "message_dict"):
        return " | ".join(
            f"{field} : {' ; '.join(msgs)}"
            for field, msgs in exc.message_dict.items()
        )
    messages = getattr(exc, "messages", None)
    if messages:
        return " ".join(str(m) for m in messages)
    return str(exc)


# ---------------------------------------------------------------------------
# Back-office — profil (photo et CV)
# ---------------------------------------------------------------------------


@admin_required
@require_http_methods(["GET", "PATCH"])
def admin_profile(request):
    profile = Profile.get()

    if request.method == "PATCH":
        payload = json_body(request)
        if "contact_email" not in payload:
            return bad_request("Champ contact_email attendu.")

        value = str(payload.get("contact_email") or "").strip()
        if value:
            try:
                validate_email(value)
            except ValidationError:
                return bad_request("Adresse e-mail invalide.")

        profile.contact_email = value
        profile.save(update_fields=["contact_email", "updated_at"])

    return JsonResponse(profile.to_dict())


@admin_required
@require_http_methods(["POST"])
def admin_profile_photo(request):
    if "photo" not in request.FILES:
        return bad_request("Aucune image recue.")

    profile = Profile.get()
    error = validate_upload(
        request.FILES["photo"], ALLOWED_IMAGE_EXT, "Photo de profil"
    )
    if error:
        return bad_request(error)

    if profile.photo:
        profile.photo.delete(save=False)

    profile.photo = request.FILES["photo"]
    profile.save()

    return JsonResponse(profile.to_dict())


@admin_required
@require_http_methods(["DELETE"])
def admin_profile_photo_delete(request):
    profile = Profile.get()
    if profile.photo:
        profile.photo.delete(save=False)
    profile.photo = None
    profile.save()
    return JsonResponse(profile.to_dict())


@admin_required
@require_http_methods(["POST"])
def admin_profile_cv(request):
    if "cv" not in request.FILES:
        return bad_request("Aucun fichier recu.")

    profile = Profile.get()
    error = validate_upload(request.FILES["cv"], ALLOWED_CV_EXT, "CV")
    if error:
        return bad_request(error)

    if profile.cv:
        profile.cv.delete(save=False)

    profile.cv = request.FILES["cv"]
    profile.cv_filename = os.path.splitext(
        request.FILES["cv"].name or "CV"
    )[0][:160]
    profile.save()

    return JsonResponse(profile.to_dict())


@admin_required
@require_http_methods(["DELETE"])
def admin_profile_cv_delete(request):
    profile = Profile.get()
    if profile.cv:
        profile.cv.delete(save=False)
    profile.cv = None
    profile.cv_filename = "CV"
    profile.save()
    return JsonResponse(profile.to_dict())


# ---------------------------------------------------------------------------
# Compte administrateur — changement d'identifiant / mot de passe
# ---------------------------------------------------------------------------

MIN_PASSWORD_LENGTH = 8


@admin_required
@require_http_methods(["PATCH"])
def admin_account(request):
    """Modifie l'identifiant et/ou le mot de passe depuis le back-office.

    Le mot de passe ACTUEL est toujours exigé : une session volée ou
    laissée ouverte ne permet donc pas de prendre le contrôle du compte.
    """
    fields, _ = parse_payload(request)
    user = request.user

    current_password = str(fields.get("current_password") or "")
    username = fields.get("username")
    new_password = fields.get("new_password")

    if not current_password or not user.check_password(current_password):
        return bad_request("Mot de passe actuel incorrect.")

    if username is None and new_password is None:
        return bad_request("Aucune modification fournie.")

    errors = []

    if username is not None:
        username = str(username).strip()
        if len(username) < 3:
            errors.append("L'identifiant doit contenir au moins 3 caracteres.")
        elif (
            get_user_model()
            .objects.filter(username__iexact=username)
            .exclude(pk=user.pk)
            .exists()
        ):
            errors.append("Cet identifiant est deja utilise.")

    if new_password is not None:
        new_password = str(new_password)
        if len(new_password) < MIN_PASSWORD_LENGTH:
            errors.append(
                f"Le mot de passe doit contenir au moins {MIN_PASSWORD_LENGTH} "
                "caracteres."
            )
        elif new_password == current_password:
            errors.append("Le nouveau mot de passe doit etre different de l'actuel.")

    if errors:
        return bad_request(" ".join(errors))

    updated = []

    if username is not None:
        user.username = username
        updated.append("identifiant")

    if new_password is not None:
        user.set_password(new_password)
        updated.append("mot de passe")

    user.save()

    if new_password is not None:
        # Conserve les donnees de session mais change son identifiant
        # (protection contre la fixation de session). L'admin reste connecte.
        request.session.cycle_key()

    return JsonResponse({"username": user.username, "updated": updated})


# ---------------------------------------------------------------------------
# Contact — formulaire public
# ---------------------------------------------------------------------------


def _contact_recipient() -> str:
    """Destinataire des e-mails de contact.

    Priorite a l'adresse saisie dans le back-office (Profile.contact_email),
    sinon repli sur la variable CONTACT_RECIPIENT du fichier .env.
    """
    custom = (Profile.get().contact_email or "").strip()
    return custom or settings.CONTACT_RECIPIENT


def _forward_email(name: str, email: str, subject: str, body: str) -> bool:
    """Envoie un e-mail via un relais HTTPS (formsubmit.co).

    Render bloque les ports SMTP sortants : ce canal HTTPS le remplace.
    Retourne True si le relais a accepte le message.
    """
    endpoint = settings.CONTACT_FORWARD_URL
    if not endpoint:
        return False

    payload = urlparse.urlencode(
        {
            "name": name,
            "email": email,
            "subject": subject,
            "message": body,
            "_subject": subject,
            "_captcha": "false",
        }
    )
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://portfolio-angelo-sage.vercel.app/",
        "Origin": "https://portfolio-angelo-sage.vercel.app",
    }
    try:
        # curl_cffi imite l'empreinte TLS d'un vrai navigateur : sans elle,
        # Cloudflare (relais) repond 403 aux requetes Python depuis Render.
        from curl_cffi import requests as cffi_requests

        resp = cffi_requests.post(
            endpoint,
            data=payload,
            headers=headers,
            impersonate="chrome",
            timeout=20,
        )
        if resp.status_code >= 400:
            logger.error(
                "Relais HTTPS a rejete la requete (HTTP %s)", resp.status_code
            )
            return False
        data = json.loads(resp.text or "{}")
    except ImportError:
        # Repli stdlib si curl_cffi n'est pas installe (dev minimal).
        req = urlrequest.Request(
            endpoint,
            data=payload.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except (urlerror.URLError, OSError, ValueError):
            logger.exception("Echec du relais HTTPS d'envoi d'email")
            return False
    except Exception:
        logger.exception("Echec du relais HTTPS d'envoi d'email")
        return False

    # Reponse du relais : {"success": "true"|"false", "message": "..."}
    return str(data.get("success", "")).lower() == "true"


@require_http_methods(["POST"])
def contact_create(request):
    """Recoit un message du formulaire public.

    Le message est TOUJOURS enregistre : si l'envoi d'email echoue (SMTP
    non configure, coupure...), il reste lisible dans le back-office.
    """
    fields, _ = parse_payload(request)

    # Champ piege : on simule un succes pour ne pas informer le robot.
    if str(fields.get(HONEYPOT_FIELD) or "").strip():
        return JsonResponse({"detail": "Message envoye, merci !"}, status=201)

    name = str(fields.get("name") or "").strip()[:120]
    email = str(fields.get("email") or "").strip()[:254]
    subject = str(fields.get("subject") or "").strip()[:200]
    message = str(fields.get("message") or "").strip()

    if not name:
        return bad_request("Votre nom est obligatoire.")
    if not EMAIL_PATTERN.match(email):
        return bad_request("Adresse email invalide.")
    if len(message) < 10:
        return bad_request("Le message doit contenir au moins 10 caracteres.")
    if len(message) > 5000:
        return bad_request("Le message est trop long (5000 caracteres maximum).")

    # IP anonymisee (RGPD) : elle sert de cle de plafonnement et reste
    # lisible dans le back-office, sans identifier la machine precise.
    ip = anonymize_ip(client_ip(request))

    # Anti-spam : plafond par IP sur la derniere heure.
    if ip and settings.CONTACT_MAX_PER_HOUR:
        recent = ContactMessage.objects.filter(
            ip=ip, created_at__gte=timezone.now() - timedelta(hours=1)
        ).count()
        if recent >= settings.CONTACT_MAX_PER_HOUR:
            return JsonResponse(
                {"detail": "Trop de messages envoyes. Reessayez plus tard."},
                status=429,
            )

    email_sent = False

    # Le backend « console » n'envoie rien : il ecrit simplement dans les
    # logs et ne leve aucune erreur. Sans ce controle, email_sent passerait
    # a True et le back-office afficherait « Email envoye » a tort.
    # Un backend SMTP exige en plus des identifiants renseignes, sinon
    # l'envoi echouerait a coup. Les autres backends (locmem pour les
    # tests, file…) fonctionnent sans identifiants.
    backend = settings.EMAIL_BACKEND
    if "console" in backend:
        mail_ready = False
    elif "smtp" in backend:
        mail_ready = bool(settings.EMAIL_HOST_USER) and bool(
            settings.EMAIL_HOST_PASSWORD
        )
    else:
        mail_ready = True

    body = (
        f"Message de {name} <{email}>\n"
        f"Recu le {timezone.localtime():%d/%m/%Y a %H:%M}\n"
        f"IP : {ip or 'inconnue'}\n"
        f"\n{'-' * 60}\n\n{message}\n"
    )
    mail_subject = subject or f"Nouveau message de {name}"

    # 1) Relais HTTPS (prioritaire) : Render bloque les ports SMTP, ce
    #    canal passe par le port 443 et fonctionne toujours.
    if settings.CONTACT_FORWARD_URL:
        email_sent = _forward_email(name, email, mail_subject, body)

    # 2) Repli SMTP direct (utile en local, ou si le relais echoue).
    if not email_sent and mail_ready:
        try:
            send_mail(
                mail_subject,
                body,
                settings.DEFAULT_FROM_EMAIL,
                [_contact_recipient()],
                fail_silently=False,
            )
            email_sent = True
        except Exception:
            # Le message reste consultable dans le back-office.
            logger.exception("Echec d'envoi d'email pour un message de contact")
    elif not email_sent and not settings.CONTACT_FORWARD_URL:
        logger.info(
            "SMTP non configure : message conserve dans le back-office seul "
            "(voir la section « Formulaire de contact » du README)."
        )

    ContactMessage.objects.create(
        name=name,
        email=email,
        subject=subject,
        message=message,
        ip=ip,
        user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:1000],
        email_sent=email_sent,
    )

    return JsonResponse(
        {
            "detail": "Message envoye, merci ! Je vous reponds rapidement.",
            "email_sent": email_sent,
        },
        status=201,
    )


# ---------------------------------------------------------------------------
# Contact — lecture cote back-office
# ---------------------------------------------------------------------------


@admin_required
@require_http_methods(["GET"])
def admin_messages(request):
    limit = min(as_int(request.GET.get("limit"), 100), 500)
    results = list(ContactMessage.objects.all()[:limit])
    return JsonResponse(
        {
            "count": ContactMessage.objects.count(),
            "unread": ContactMessage.objects.filter(is_read=False).count(),
            # Vrai uniquement si un envoi reeel est possible.
            "email_configured": (
                bool(settings.CONTACT_FORWARD_URL)
                or (
                    settings.EMAIL_BACKEND.endswith("smtp.EmailBackend")
                    and bool(settings.EMAIL_HOST_USER)
                    and bool(settings.EMAIL_HOST_PASSWORD)
                )
            ),
            "recipient": _contact_recipient(),
            "results": [m.to_dict() for m in results],
        }
    )


@admin_required
@require_http_methods(["PATCH", "DELETE"])
def admin_message_detail(request, pk):
    message = get_object_or_404(ContactMessage, pk=pk)

    if request.method == "DELETE":
        message.delete()
        return JsonResponse({"detail": "Message supprime."})

    fields, _ = parse_payload(request)
    if "is_read" in fields:
        message.is_read = as_bool(fields.get("is_read"), message.is_read)
        message.save(update_fields=["is_read"])

    return JsonResponse(message.to_dict())
