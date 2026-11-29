# -*- coding: utf-8 -*-
"""Supprime les visites de test, conserve les vrais visiteurs.

Apres le nettoyage des scripts (0008), le tableau contenait encore
45 passages issus de nos propres essais, repartis en quatre familles
toutes identifiables sans ambiguite :

  * IP privee (pont Docker `172.18.x`), IP de documentation
    (`2001:db8:`) ou absente : aucun visiteur reel ne vient de la ;
  * agent d'automatisation (Playwright « HeadlessChrome », OpenCode,
    PowerShell) — les mems que `core.ua.est_automatisation`, qui
    empeche desormais leur enregistrement ;
  * chemins de test : `/test*`, `/verification*`, `/?nocache=*`.

En revanche sont conserves tout ce qui vient de l'exterieur : clics
Facebook (`?fbclid=`), robots de recherche, telephones et
ordinateurs reels, y compris depuis Madagascar.

Nettoyage de donnees comme 0008 : il s'applique seul au prochain
deploiement (`manage.py migrate` tourne dans le Dockerfile de l'API).
"""
from django.db import migrations

from core.ua import est_automatisation


def _est_test(visite) -> bool:
    """True pour un passage qui n'est pas un visiteur reel."""
    ip = visite.ip or ""
    chemin = visite.path or ""

    if not ip or ip.startswith("172.18.") or ip.startswith("2001:db8:"):
        return True
    if est_automatisation(visite.user_agent or ""):
        return True
    if chemin.startswith("/test") or chemin.startswith("/verification"):
        return True
    if "nocache=" in chemin:
        return True
    return False


def purge(apps, schema_editor):
    """Supprime les visites de test, une fois pour toutes."""
    Visit = apps.get_model("core", "Visit")
    cibles = [
        visite.pk
        for visite in Visit.objects.all().only("pk", "ip", "path", "user_agent")
        if _est_test(visite)
    ]
    if cibles:
        Visit.objects.filter(pk__in=cibles).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0008_purge_visites_script"),
    ]

    operations = [
        # Reverse impossible : les lignes supprimees ne reviennent pas.
        migrations.RunPython(purge, migrations.RunPython.noop),
    ]
