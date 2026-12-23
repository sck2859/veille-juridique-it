# veille-juridique-it
veille juridique automatisée spécialisée en droit du numérique, droit de l'IP, propriété intellectuelle et cybersécurité. Propulsion : Python+ Flux RSS+ IA (Gemini). Ce tableau de bord centralise et résume quotidiennement les actualités de la CNIL, ANSSI, INPI.


## Modifier le site à la main

| Pour changer… | Fichier |
| --- | --- |
| les couleurs, les tailles, les espacements | `style.css` |
| les textes et la structure de la page | `modele.html` |
| la présentation d'une fiche | `modele-fiche.html` |
| les onglets et les sources | `ONGLETS` et `CATEGORIES` dans `script.py` |
| le comportement de la recherche et des filtres | `recherche.js` |

Ne pas modifier `index.html` : il est recréé à chaque mise à jour. Après un changement dans un modèle ou dans `script.py` sur `main`, GitHub le recrée tout seul. Pour le recréer sur son ordinateur : `python script.py --page`.
