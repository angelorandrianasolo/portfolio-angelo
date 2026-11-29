# -*- coding: utf-8 -*-
"""Supprime les visites de script envoyees en production par erreur.

Des tests ont poste /api/visits/ avec l'agent « Python-urllib/3.14 » :
92 visites fictives gonflaient le compteur du tableau de bord et
s'affichaient en « Inconnu » faute d'appareil.

Ce n'est pas un changement de schema mais un nettoyage de donnees : il
est place ici pour s'appliquer seul au prochain deploiement
(`manage.py migrate` tourne dans le Dockerfile de l'API), sans
intervention manuelle. Depuis BOT_PATTERN, ces agents sont de plus
marques comme robots : la pollution ne revient pas.
"""
from django.db import migrations

from core.ua import est_script


def purge(apps, schema_editor):
    """Supprime les visites dont le user-agent vient d'un script."""
    Visit = apps.get_model("core", "Visit")
    cibles = [
        visite.pk
        for visite in Visit.objects.all().only("pk", "user_agent")
        if est_script(visite.user_agent or "")
    ]
    if cibles:
        Visit.objects.filter(pk__in=cibles).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0007_visit_identite"),
    ]

    operations = [
        # Reverse impossible : les lignes supprimees ne reviennent pas.
        migrations.RunPython(purge, migrations.RunPython.noop),
    ]
