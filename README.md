# cmic-sync : intergiciel de pénalités d'enlèvement (Sage X3)

Service qui lit l'outil de planification des enlèvements (une autre application, base MySQL/MariaDB
`projetyous`, en lecture seule) et, tant qu'une pénalité d'enlèvement est due, bloque dans Sage X3 la
commande (client divers) ou le client (client avec compte), puis débloque une fois la pénalité payée.
Il signale aussi par email les numéros de commande introuvables dans X3. Une interface web
d'administration permet de tout régler et de suivre l'activité.

Spécification fonctionnelle : [docs/specification.md](docs/specification.md).

## Architecture

| Base | Rôle | Développement | Production |
|---|---|---|---|
| Outil de planification (`projetyous`) | Autre application, **lue seulement** | Copie PostgreSQL Neon (`DATABASE_URL`, schéma `projetyous`) | MySQL/MariaDB du client, compte en lecture seule |
| Intergiciel | Blocages posés, anomalies, journal, paramètres, administrateurs | Fichier SQLite `data/cmic_sync.db` | Fichier SQLite `/data/cmic_sync.db` (volume Docker) |

L'intergiciel crée et met à jour sa base SQLite lui-même au démarrage ; il ne migre et n'écrit jamais
dans la base de l'outil de planification.

## Règle de blocage

Une commande de la table `livraison` est bloquée dans X3 quand la date du jour dépasse `date_d` de plus
de 15 jours (à partir du 16e jour). Le délai se règle dans Paramètres › Traitement.

- Les livraisons au statut « Livré » sont ignorées (liste modifiable).
- Une date absente ou aberrante (année 0001, 0026...) ne bloque rien ; leur nombre figure dans le
  résumé du cycle.
- Un numéro de commande présent sur plusieurs lignes est bloqué dès qu'une ligne est en retard.
- Le blocage appelle le web service X3 `AOWSIMPORT` avec le modèle `ZYSOH` et la ligne
  `E;<n° commande>;;MANUEL;2;<HH:MM>;ADMIN`. Une commande refusée par X3 est journalisée et réessayée ;
  les autres sont traitées normalement.
- Par défaut, l'existence du numéro n'est pas vérifiée avant l'appel : X3 refuse les numéros inconnus
  (visible dans le Journal). Pour vérifier tous les numéros et recevoir les rapports d'anomalies
  (EF-14), publier l'objet commande dans X3 et renseigner `X3_ORDER_PUBLICATION`.
- **Déblocage manuel** : le bouton « Débloquer » (page Blocages) envoie la même ligne avec `1` au lieu de
  `2`. Si la commande est toujours en retard, elle est rebloquée à la fin de la dérogation choisie.
- **Déblocage automatique** : une commande bloquée par l'intergiciel est débloquée au cycle suivant quand
  toutes ses lignes sont au statut « Livré ». Un simple changement de date ne la débloque pas.

## Interface d'administration

`cmic-sync serve` lance l'interface (http://127.0.0.1:8080 par défaut) et le traitement dans le même
processus.

- **Tableau de bord** : état du traitement, dernier cycle, blocages et anomalies en cours, points
  d'attention ; démarrer / arrêter le traitement, exécuter un cycle immédiatement.
- **Paramètres** : base de l'outil de planification, Sage X3, traitement (intervalle, simulation,
  déclencheur, cible du blocage, durée de conservation du journal), serveur SMTP, personnes désignées.
  Chaque connexion a un bouton de test (connexion à la base, appel X3, email de test). Les mots de
  passe sont chiffrés en base avec `SECRET_KEY` (EF-20).
- **Blocages** : blocages actifs et levés ; déblocage manuel avec motif obligatoire et dérogation
  (pas de reblocage automatique pendant 24 h à 30 jours), journalisé avec le nom de l'administrateur.
- **Anomalies** : numéros de commande inconnus d'X3, avec date de signalement par email.
- **Journal** : ce qui a été lancé et ce qui a été fait dans X3.
  - une ligne par cycle (lancement automatique ou manuel, chiffres, durée) et par démarrage / arrêt
    du traitement ;
  - « Blocage commande », « Blocage client », « Déblocage commande », « Déblocage client », avec le
    web service X3 appelé (ou « simulé » : non appelé en mode simulation) ;
  - « Échec web service X3 » quand X3 refuse ou ne répond pas ;
  - filtres (dates, type ou regroupement « commandes » / « clients », niveau, texte) et export CSV
    (Excel, séparateur `;`).

Rapport d'anomalies par email (EF-15 à EF-18) : envoyé aux personnes désignées à chaque cycle, au plus
une fois par heure ou une fois par jour ; chaque anomalie n'est signalée qu'une fois ; un échec d'envoi
est réessayé, journalisé et n'arrête pas le traitement.

## Développement

Prérequis : [uv](https://docs.astral.sh/uv/), Python 3.13 (installé par uv si besoin), et un fichier
`.env` contenant `DATABASE_URL` (copie Neon de l'outil de planification) et `SECRET_KEY` (voir
`.env.example`).

```bash
uv sync
uv run cmic-sync gen-secret                               # valeur pour SECRET_KEY dans .env
uv run cmic-sync dev-load-source projetyous.sql --reset   # copie de l'outil de planification sur Neon
uv run cmic-sync create-admin admin                       # premier administrateur (mot de passe demandé)
uv run cmic-sync serve                                    # interface + traitement : http://127.0.0.1:8080
uv run pytest
```

En développement, X3 est simulé (`X3_BACKEND=fake` : une commande « existe » si son numéro a le format
`METAL|PFMET` + `AAMM` + `BC` + 5 chiffres) et le mode simulation est actif (`SYNC_DRY_RUN=true`) ;
les deux se changent dans l'interface.

## Commandes

| Commande | Rôle |
|---|---|
| `cmic-sync serve [--host H] [--port P] [--no-worker]` | Interface d'administration + traitement |
| `cmic-sync run` | Traitement seul, sans interface |
| `cmic-sync once` | Exécute un seul cycle |
| `cmic-sync check` | Teste base de l'intergiciel, base source et X3 |
| `cmic-sync create-admin NOM [--password-stdin]` | Crée un administrateur ou change son mot de passe |
| `cmic-sync gen-secret` | Génère une valeur pour `SECRET_KEY` |
| `cmic-sync migrate` | Crée ou met à jour la base SQLite (fait aussi au démarrage) |
| `cmic-sync dev-load-source DUMP [--reset]` | [dev] Charge un dump MySQL dans PostgreSQL |

## Docker

```bash
SECRET_KEY=$(uv run cmic-sync gen-secret) docker compose up --build   # MariaDB 10.4 (dump) + intergiciel
docker compose exec cmic-sync cmic-sync create-admin admin
```

L'image lance `cmic-sync serve` sur le port 8080 ; la base SQLite est dans le volume `/data` (à
sauvegarder, avec `SECRET_KEY`). En production, renseigner au minimum `SECRET_KEY` et monter `/data` ;
le reste (connexion MySQL de l'outil de planification, X3, SMTP, destinataires, passage en mode réel)
se règle dans l'interface. Si la base de l'outil de planification tourne sur l'hôte Windows (XAMPP),
elle est joignable depuis le conteneur via `host.docker.internal`. Derrière HTTPS, mettre
`SESSION_COOKIE_SECURE=true`.

## Points à valider avec le client

1. **Pénalité payée** : le paiement devrait aussi débloquer une commande (EF-11), mais la table
   `livraison` ne contient ni montant de pénalité, ni statut dû/payé, ni date de paiement (EF-05).
2. **Blocage d'un client** (facultatif, désactivé par défaut) : demanderait un sous-programme X3 dédié,
   contrat proposé dans `build_block_input` (`src/cmic_sync/x3/gateway.py`).
3. **Paramètres X3** : version (V12+ ou V6), pool, publications `SOH` / `BPC`, champ et valeurs
   identifiant un client divers, libellé du message « fiche inexistante ».
