# Fonctions

[Retour au README](../../README.fr.md)

## Analyse

- Trouve les sujets (cadres), identifie l'espèce, et la compare aux observations faites autour du lieu.
- Les vidéos sont analysées sur l'image clé choisie par Immich.
- Valide seul quand la confiance est haute, l'espèce observée à proximité et aucun autre candidat crédible. Jamais dans un
  groupe où le modèle se trompe souvent (araignées et poissons au départ, puis selon tes relectures).
- Ignore les animaux domestiques par défaut (chiens, chats, chevaux, bovins, poules).
- Peut être mise en pause à tout moment, ce qui libère le processeur et la mémoire.

## Relecture

- Visionneuse plein écran au clavier, avec annulation (`U`) pendant toute la session, zoom, et cadres à tracer soi-même.
- Pour chaque candidat : sa répartition sur une mini-carte, s'il vit dans la région, et pourquoi il n'a pas été validé seul.
- **Comparer avec des photos** : ton sujet à côté de photos de référence d'iNaturalist. `1`-`5` candidat, `←` `→` photo,
  `⏎` choisir.
- **Actions en masse** sur une sélection, un mois ou tout un filtre : valider, rejeter, donner une espèce ou un lieu, remettre
  à relire, réanalyser, supprimer, exporter en CSV.
- **Lieu posé à la main** pour les photos sans GPS. Les candidats sont reclassés aussitôt. Une vraie position GPS n'est
  jamais remplacée.
- **Rafales** : les photos d'un même appareil à moins de 2 min et 1 km sont empilées. Une espèce proposée sur au moins 4
  d'entre elles corrige une proposition isolée, si elle y était déjà un candidat crédible. La visionneuse le dit.

## Ta collection

- **Une page par espèce** : tes photos, noms, classification, carte de répartition avec tes observations, article Wikipédia ou
  Wikispecies. Et une page pour chaque genre, famille, ordre, classe…
- **En un coup d'œil** : saison dans la région, fréquence à proximité, indigène ou introduite, quelques chiffres, un
  enregistrement.
- **Grille ou arbre** de tes espèces, avec filtres par groupe et par statut de la liste rouge de l'UICN.
- **Statistiques** : courbe d'accumulation, saisons, carte, pays, liste rouge, matériel.
- **Recherche** par nom commun dans toutes les langues, nom scientifique ou synonyme.

<p><img src="../screenshots/fr/photos.jpg" width="49%" alt="Photos, filtrées par état et par groupe"> <img src="../screenshots/fr/stats.jpg" width="49%" alt="Statistiques"></p>

## Options

- **Sexe** et **stade de vie** des animaux (désactivés par défaut, **Paramètres > Analyse**). Un petit modèle par espèce est
  appris sur des photos annotées d'iNaturalist, et utilisé seulement s'il a raison au moins 90 % du temps sur des photos mises
  de côté. Rien n'est proposé quand la différence ne se voit pas. Tu peux toujours les régler à la main. Ils restent dans
  Taxonero.
- **Identifier** : dépose une image pour l'identifier sans l'enregistrer.
- **Page publique d'identification** (désactivée par défaut, **Paramètres > Général** ou `PUBLIC_IDENTIFY=true`) : `/identify`
  s'ouvre sans mot de passe. Elle ne montre rien d'autre de ta bibliothèque et ne garde aucune image. Limites : 25 Mo par
  image, 20 images par adresse toutes les 10 minutes, 3 à la fois. Elle utilise le GPU ou le processeur de ton serveur.
  Derrière un proxy, règle `FORWARDED_ALLOW_IPS`.

## Ce qui est écrit

Seulement pour les détections validées, et seulement avec `DRY_RUN=false` :

- dans Immich, des tags hiérarchiques (`Nature/Aves/Passeriformes/Paridae/Parus/Mésange charbonnière (Parus major)`) et un
  bloc dans la description, avec le nom et un lien Wikipédia ;
- sinon, un fichier XMP à côté de la photo ([détails](configuration.md#sources-de-photos)).

Les noms suivent la langue de l'interface, une langue fixe, ou restent scientifiques (**Paramètres > Général**).
