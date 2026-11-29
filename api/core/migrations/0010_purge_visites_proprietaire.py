# -*- coding: utf-8 -*-
"""Supprime les visites du proprietaire, garde les autres visiteurs.

Le proprietaire consulte le site depuis deux appareils seulement :
l'ordinateur (Windows) et son Galaxy A06 (Android). A Antananarivo,
chaque passage dont le navigateur n'annonce pas de modele vient de la
— ce ne sont pas des visiteurs, ce sont les siens.

En revanche deux visiteurs d'Antananarivo utilisent un Huawei dont le
navigateur annonce le modele : `BKK-LX2` et `LLD-AL20`. Ce sont de
vrais visiteurs : ils sont conserves. Un visiteur avec un iPhone ou
n'importe quel autre modele annonce l'est egalement.

Nettoyage de donnees comme 0008 et 0009 : il s'applique seul au
prochain deploiement (`manage.py migrate` tourne dans le Dockerfile).
"""
from django.db import migrations


def _est_visite_proprietaire(visite) -> bool:
    """True pour un passage fait par le proprietaire du site."""
    if (visite.city or "") != "Antananarivo":
        return False

    appareil = (visite.device or "").lower()
    ua = (visite.user_agent or "").lower()

    # Pas de modele annonce : l'ordinateur ou le Galaxy A06, les deux
    # appareils du proprietaire.
    if appareil in ("pc windows", "telephone android"):
        return True

    # Modele connu : seul le Galaxy A06 (SM-A065F, SM-A065G...) est le sien.
    if "sm-a06" in appareil or "sm-a06" in ua:
        return True

    # Champ appareil vide (visite enregistree avant la lecture du
    # user-agent) : on retombe sur l'UA, en exigeant qu'aucun modele
    # n'y soit annonce — un `Build/` designe un autre telephone.
    if not appareil:
        if "windows nt" in ua and "mobile" not in ua:
            return True
        if "android" in ua and "build/" not in ua:
            return True

    return False


def purge(apps, schema_editor):
    """Supprime les passages du proprietaire, une fois pour toutes."""
    Visit = apps.get_model("core", "Visit")
    cibles = [
        visite.pk
        for visite in Visit.objects.all().only(
            "pk", "city", "device", "user_agent"
        )
        if _est_visite_proprietaire(visite)
    ]
    if cibles:
        Visit.objects.filter(pk__in=cibles).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0009_purge_visites_test"),
    ]

    operations = [
        # Reverse impossible : les lignes supprimees ne reviennent pas.
        migrations.RunPython(purge, migrations.RunPython.noop),
    ]
