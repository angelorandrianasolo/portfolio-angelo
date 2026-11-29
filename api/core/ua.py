# -*- coding: utf-8 -*-
"""Lecture du user-agent : appareil, systeme d'exploitation, navigateur.

Le but est d'afficher une ligne lisible dans le back-office
(« iPhone · iOS 18 · Chrome 131 ») plutot que la chaine brute, qui fait
plusieurs centaines de caracteres et personne ne la lit.

Aucune dependance externe : quelques expressions regulaires suffisent, et
le resultat est ecrit en base a l'enregistrement de la visite (puis relu
a la volee pour les visites anterieures a cette fonctionnalite).
"""
import re

# Jetons que Chrome/Edge substituent au nom du modele depuis la reduction
# du user-agent (« Android 10; K »). Ce ne sont pas des appareils.
_JETONS_MODELE = {
    "k", "u", "g", "v", "build", "generic", "unknown",
    "mobile", "tablet", "sm-x", "wv",
}

# Windows NT -> version commerciale. NT 10.0 couvre a la fois Windows 10
# et 11 : les deux partagent la meme chaine dans le user-agent.
_WINDOWS_NT = [
    ("10.0", "Windows 10/11"),
    ("6.4", "Windows 10"),
    ("6.3", "Windows 8.1"),
    ("6.2", "Windows 8"),
    ("6.1", "Windows 7"),
    ("6.0", "Windows Vista"),
    ("5.2", "Windows Server 2003"),
    ("5.1", "Windows XP"),
]


# Robots connus : leur nom vaut mieux que « Inconnu » dans la colonne
# navigateur. Liste courte volontairement : un robot inconnu restera
# marque comme tel par la pastille « Robot » du back-office.
_ROBOTS = {
    "googlebot": "Googlebot",
    "bingbot": "Bingbot",
    "yandexbot": "YandexBot",
    "duckduckbot": "DuckDuckBot",
    "baiduspider": "Baiduspider",
    "applebot": "Applebot",
    "petalbot": "PetalBot",
    "slurp": "Yahoo Slurp",
    "facebookexternalhit": "Facebook",
    "twitterbot": "X / Twitter",
    "ahrefsbot": "AhrefsBot",
    "semrushbot": "SemrushBot",
    "mj12bot": "MJ12bot",
    "gptbot": "GPTBot",
    "ccbot": "CCBot",
    "bytespider": "ByteSpider",
}


def robot(ua: str) -> str:
    """Nom du robot designe par le user-agent, ou « » si ce n'en est pas un."""
    bas = (ua or "").lower()
    for jeton, nom in _ROBOTS.items():
        if jeton in bas:
            return nom
    return ""


# Un script n'est pas un visiteur : Python-urllib, curl, requests… Ces
# agents arrivent en rafale quand un test vise la mise en production.
_SCRIPTS = re.compile(
    r"python-|python/|curl/|wget/|httpx/|scrapy|aiohttp|requests/",
    re.I,
)


def est_script(ua: str) -> bool:
    """True si le user-agent vient d'un script plutot que d'un navigateur."""
    return bool(_SCRIPTS.search(ua or ""))


# Nos propres agents de verification : le site est ouvert pendant les
# tests (Playwright, navigateur d'OpenCode, PowerShell). Ce ne sont ni
# des visiteurs ni des robots dont on veuille la trace — ces passages
# ne doivent jamais apparaitre dans le tableau des visiteurs.
_AUTOMATISATION = re.compile(
    r"opencode/|headlesschrome|playwright|windowspowershell",
    re.I,
)


def est_automatisation(ua: str) -> bool:
    """True pour un agent de test interne : rien a enregistrer."""
    return bool(_AUTOMATISATION.search(ua or ""))


def _version(pattern: str, ua: str, entier: bool = True) -> str:
    """Renvoie la version capturee par `pattern`, sans la partie mineure.

    `entier=True` garde seulement le numero majeur (« Chrome/131.0.0.0 »
    -> « 131 ») : les versions completes varient a chaque build et
    n'apprennent rien a qui lit le tableau.
    """
    match = re.search(pattern, ua)
    if not match:
        return ""
    version = match.group(1)
    return version.split(".")[0] if entier else version


def systeme(ua: str) -> str:
    """Systeme d'exploitation lisible (« Windows 10/11 », « iOS 18.1 »)."""
    # Windows Phone avant Android : son user-agent contient les deux.
    if "Windows Phone" in ua:
        return "Windows Phone"
    if "Android" in ua:
        match = re.search(r"Android\s+([\d.]+)", ua)
        return "Android " + match.group(1).rstrip(".") if match else "Android"
    if "iPhone OS" in ua or ("CPU OS" in ua and "iPad" in ua):
        match = re.search(r"(?:iPhone OS|CPU OS)\s+(\d+)[._](\d+)", ua)
        if not match:
            return "iPadOS" if "iPad" in ua else "iOS"
        base = "iPadOS" if "iPad" in ua else "iOS"
        return f"{base} {match.group(1)}.{match.group(2)}"
    if "Mac OS X" in ua or "Macintosh" in ua:
        # Chrome annonce toujours 10_15_7, meme sous macOS 15 : afficher
        # « macOS 10.15 » serait faux. On se limite au nom du systeme.
        return "macOS"
    if "CrOS" in ua:
        return "ChromeOS"
    match = re.search(r"Windows NT (\d+\.\d+)", ua)
    if match:
        for code, nom in _WINDOWS_NT:
            if match.group(1) == code:
                return nom
        return "Windows"
    if "X11" in ua or "Linux" in ua:
        return "Linux"
    return ""


def navigateur(ua: str) -> str:
    """Navigateur lisible (« Chrome 131 », « Safari 18 »)."""
    # Un robot n'a pas de navigateur : son nom identifie mieux la ligne.
    nom_robot = robot(ua)
    if nom_robot:
        return nom_robot
    # Les forks se detectent avant Chrome : tous citent « Chrome/ ».
    if re.search(r"Edg(?:A|iOS)?/", ua):
        version = _version(r"Edg(?:A|iOS)?/([\d.]+)", ua)
        return f"Edge {version}" if version else "Edge"
    if "OPR/" in ua or "Opera" in ua:
        version = _version(r"OPR/([\d.]+)", ua)
        return f"Opera {version}" if version else "Opera"
    if "SamsungBrowser" in ua:
        version = _version(r"SamsungBrowser/([\d.]+)", ua)
        return f"Samsung Internet {version}" if version else "Samsung Internet"
    if "Firefox/" in ua or "FxiOS/" in ua:
        version = _version(r"(?:Firefox|FxiOS)/([\d.]+)", ua)
        return f"Firefox {version}" if version else "Firefox"
    if "CriOS/" in ua:
        version = _version(r"CriOS/([\d.]+)", ua)
        return f"Chrome {version}" if version else "Chrome (iOS)"
    if "Chrome/" in ua:
        version = _version(r"Chrome/([\d.]+)", ua)
        return f"Chrome {version}" if version else "Chrome"
    if "Safari/" in ua and "Version/" in ua:
        version = _version(r"Version/([\d.]+)", ua)
        return f"Safari {version}" if version else "Safari"
    if "curl/" in ua.lower():
        return "curl"
    if "python" in ua.lower() or "requests" in ua.lower():
        return "Python"
    if "wget" in ua.lower():
        return "Wget"
    return ""


def _modele_android(ua: str) -> str:
    """Nom du modele porte par le user-agent Android, s'il y en a un."""
    match = re.search(
        r"Android[^;)]*;\s*([^;)]+?)(?:\s*Build/[^;)]*)?[;)]",
        ua,
    )
    if not match:
        return ""
    modele = match.group(1).strip()
    if not modele or modele.lower() in _JETONS_MODELE:
        return ""
    if len(modele) > 60:  # chaine parasite : on prefere rien afficher
        return ""
    return modele


def appareil(ua: str) -> str:
    """Appareil lisible (« iPhone », « Samsung SM-G991B », « PC Windows »)."""
    if robot(ua):
        return "Robot"
    if est_script(ua):
        # « Script » plutot que « Inconnu » : la colonne dit alors ce que
        # la pastille « Robot » confirme, et « Python » reste en navigateur.
        return "Script"
    if "iPhone" in ua:
        return "iPhone"
    if "iPad" in ua:
        return "iPad"
    if "Windows Phone" in ua:
        return "Windows Phone"
    if "Android" in ua:
        modele = _modele_android(ua)
        if modele:
            return marque_modele(modele)
        if "Tablet" in ua or "Mobile" not in ua:
            return "Tablette Android"
        return "Telephone Android"
    if "CrOS" in ua:
        return "Chromebook"
    if "Macintosh" in ua or "Mac OS X" in ua:
        return "Mac"
    if "Windows NT" in ua:
        return "PC Windows"
    if "X11" in ua or "Linux" in ua:
        return "PC Linux"
    return ""


def marque_modele(modele: str) -> str:
    """Ajoute la marque a un code modele nu (« SM-G991B » -> « Samsung … »).

    Le navigateur ne fournit que le code constructeur ; sans la marque,
    « SM-G991B » ne parle a personne dans le tableau de bord.
    """
    marques = [
        (r"^(SM-|GT-|SCH-|SGH-|SCG\d|SHV|SGP|Galaxy)", "Samsung"),
        (r"^Pixel", "Google"),
        (r"^(Redmi|POCO|Mi \d|M\d{4}|Xiaomi)", "Xiaomi"),
        (r"^(ONEPLUS|CPH\d|AC20\d)", "OnePlus"),
        (r"^(LM-|LG-|LGM-)", "LG"),
        (r"^(RMX|realme)", "realme"),
        (r"^(vivo|V\d{4}|PD\d{4})", "vivo"),
        (r"^Nokia", "Nokia"),
        # Codes constructeurs Huawei/Honor : sans la marque, « LLD-AL20 »
        # ne designe rien pour qui lit le tableau.
        (r"^(HUAWEI|ANE-|ELS-|VOG-|JNY-|LLD-|BKK-|CLT-|BLA-|STK-|"
         r"POT-|MRD-|DUA-)", "Huawei"),
        (r"^MOTO|XT\d{4}", "Motorola"),
    ]
    for motif, marque in marques:
        if re.match(motif, modele, re.I):
            if modele.lower().startswith(marque.lower()):
                return modele
            return f"{marque} {modele}"
    return modele


def depuis_modele(modele: str) -> str:
    """Convertit le modele precise par le navigateur (`userAgentData`).

    Chrome/Edge le donnent en `navigator.userAgentData` quand le
    user-agent public a ete reduit (« Android 10; K »). Renvoie une
    chaine vide si la valeur est inutilisable, pour que l'appelant
    retombe sur la lecture du user-agent.
    """
    valeur = (modele or "").strip()
    if not valeur or valeur.lower() in _JETONS_MODELE or len(valeur) > 60:
        return ""
    return marque_modele(valeur)


def lecture_complete(ua: str) -> dict:
    """Les trois informations d'un coup : appareil, systeme, navigateur."""
    return {
        "appareil": appareil(ua or ""),
        "systeme": systeme(ua or ""),
        "navigateur": navigateur(ua or ""),
    }
