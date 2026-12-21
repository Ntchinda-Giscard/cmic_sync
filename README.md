# cmic-sync : intergiciel de pénalités d'enlèvement (Sage X3)

Service en arrière-plan qui lit l'outil de planification des enlèvements (base MySQL/MariaDB, en
lecture seule) et, tant qu'une pénalité d'enlèvement est due, bloque dans Sage X3 la commande (client
divers) ou le client (client avec compte), puis débloque une fois la pénalité payée. Il signale aussi
les numéros de commande introuvables dans X3.

Spécification fonctionnelle : [docs/specification.md](docs/specification.md).

## Développement

Prérequis : [uv](https://docs.astral.sh/uv/), Python 3.13 (installé par uv si besoin), et un fichier
`.env` contenant `DATABASE_URL` (PostgreSQL Neon ; voir `.env.example`).

```bash
uv sync
uv run cmic-sync migrate                                  # tables de l'intergiciel (schéma cmic_sync)
uv run cmic-sync dev-load-source projetyous.sql --reset   # copie de l'outil de planification (schéma projetyous)
uv run cmic-sync check                                    # teste base source, base applicative et X3
uv run cmic-sync once                                     # un cycle de traitement
uv run pytest
```

En développement, X3 est simulé (`X3_BACKEND=fake` : une commande « existe » si son numéro a le format
`METAL|PFMET` + `AAMM` + `BC` + 5 chiffres) et le mode simulation est actif (`SYNC_DRY_RUN=true`).

## Commandes

| Commande | Rôle |
|---|---|
| `cmic-sync check` | Teste les connexions (base source, base applicative, X3) |
| `cmic-sync migrate` | Applique les migrations de la base applicative |
| `cmic-sync once` | Exécute un seul cycle |
| `cmic-sync run [--migrate]` | Lance le service : un cycle toutes les `SYNC_INTERVAL_SECONDS` |
| `cmic-sync dev-load-source DUMP [--reset]` | [dev] Charge un dump MySQL dans PostgreSQL |

## Bases de données

| Base | Dev | Production |
|---|---|---|
| Outil de planification (source, lecture seule) | Neon, schéma `projetyous` | MariaDB/MySQL du client, compte en lecture seule |
| Intergiciel (blocages, anomalies, journal) | Neon, schéma `cmic_sync` | MySQL/MariaDB, base `cmic_sync` |

Le code est identique pour PostgreSQL et MySQL : seules les URL changent (`SOURCE_DATABASE_URL`,
`APP_DATABASE_URL`).

## Docker

```bash
docker compose up --build                  # MariaDB 10.4 (dump chargé) + service, X3 simulé
docker compose run --rm cmic-sync check
```

L'image lance `cmic-sync run --migrate`. En production, renseigner au minimum `SOURCE_DATABASE_URL`,
`APP_DATABASE_URL`, `X3_BACKEND=soap`, `X3_URL`, `X3_POOL_ALIAS`, `X3_USER`, `X3_PASSWORD`,
`X3_BLOCK_PUBLICATION`, puis `SYNC_DRY_RUN=false` une fois la recette faite. Si la base de l'outil de
planification tourne sur l'hôte Windows (XAMPP), elle est joignable depuis le conteneur via
`host.docker.internal`.

## Points à valider avec le client

1. **Données de pénalité** : la table `livraison` ne contient ni montant de pénalité, ni statut
   dû/payé, ni date de paiement, ni type de client (EF-05). Sans ces données, l'intergiciel ne fait
   que détecter les numéros de commande inconnus d'X3. Il faut obtenir la règle de calcul (cf.
   `config_systeme.taux_penalite`) ou des colonnes supplémentaires dans l'outil de planification.
2. **Mécanisme de blocage X3** : proposer un sous-programme X3 publié en web service, idempotent, qui
   pose un indicateur propre à l'intergiciel (pour ne jamais toucher aux blocages crédit/qualité,
   EF-12). Contrat proposé : `build_block_input` dans `src/cmic_sync/x3/gateway.py`.
3. **Paramètres X3** : version (V12+ ou V6), pool, publications `SOH` / `BPC`, champ et valeurs
   identifiant un client divers, libellé du message « fiche inexistante ».
4. **Reste à construire** : interface d'administration, envoi des emails SMTP, chiffrement des
   identifiants, rétention des logs.
