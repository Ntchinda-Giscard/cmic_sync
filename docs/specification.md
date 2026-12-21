> Conversion Markdown de `Specification_fonctionnelle_Intergiciel_Penalites_X3.docx` (Waza Solutions, 30/11/2026).
> Les identifiants EF-xx / RG-xx / Hx sont cités dans le code.

SPÉCIFICATION FONCTIONNELLE · SAGE X3

# Intergiciel de pénalités d’enlèvement

Préparé par Waza Solutions · 30 novembre 2026

## 1. Objet et contexte

Le client dispose d’un outil interne qui planifie les enlèvements des clients et applique des pénalités lorsque les marchandises ne sont pas retirées à temps. Cet outil fonctionne sur MySQL. Les pénalités démarrent à partir d’une date donnée et augmentent jusqu’à un seuil maximum.

L’objectif de cet intergiciel est de relier cet outil à Sage X3 afin que les livraisons soient bloquées dans X3 tant qu’une pénalité d’enlèvement est due, puis libérées dès qu’elle est payée. Cela réduit le surstockage, libère les espaces de stockage et de production, et donne au client la maîtrise des productions clients conservées sur site.

## 2. Périmètre

Un service en arrière-plan qui lit les données d’enlèvement et de pénalités dans la base MySQL de l’outil de planification.

Le blocage et le déblocage dans Sage X3 des commandes (clients divers) ou des clients (clients avec compte).

La détection des numéros de commande qui ne correspondent à aucune commande X3, avec alertes par email.

Une interface de configuration et de suivi, incluant les paramètres SMTP.

La journalisation de toutes les actions.

## 3. Acteurs

| Acteur | Rôle |
|---|---|
| Utilisateur magasin / logistique | Enregistre les enlèvements et les pénalités dans l’outil de planification |
| Administrateur | Configure et surveille l’intergiciel |
| Personnes désignées | Reçoivent par email les logs d’anomalies envoyés par l’intergiciel |

## 4. Vue d’ensemble de la solution

L’intergiciel est installé comme un service sur un serveur qui accède à la fois à la base MySQL de l’outil de planification et à Sage X3.

À intervalle défini, il lit la base de l’outil de planification.

Pour chaque commande, il vérifie si un montant de pénalité existe. Si c’est le cas, il bloque dans X3 la commande (client divers) ou le client (client avec compte). Lorsque la pénalité est payée, il débloque.

Les numéros de commande introuvables dans X3 sont journalisés et envoyés par email aux personnes désignées.

Une interface permet à l’administrateur de configurer les connexions, la planification et l’email, et de consulter les logs.

Signification métier de la pénalité : le montant de pénalité affiché dans l’outil de planification est la somme que le client doit payer avant de retirer les marchandises qu’il a commandées.

## 5. Exigences fonctionnelles

### 5.1 Exécution du service

- **EF-01** L’intergiciel s’exécute comme un service automatique en arrière-plan, démarré avec le serveur, sans utilisateur connecté.
- **EF-02** Il exécute un cycle de traitement à intervalle configurable (par exemple toutes les 5 minutes).
- **EF-03** Si MySQL ou X3 est inaccessible, le cycle s’arrête, l’erreur est journalisée et le cycle suivant réessaie. Aucun état partiel n’est laissé.

### 5.2 Lecture de l’outil de planification

- **EF-04** L’intergiciel se connecte à la base MySQL de l’outil de planification avec un compte en lecture seule.
- **EF-05** Pour chaque commande, il lit au minimum : numéro de commande, client (client divers ou client avec compte), date d’enlèvement, montant de la pénalité, statut de la pénalité (due / payée) et date de paiement le cas échéant.

### 5.3 Blocage dans Sage X3

- **EF-06** Une pénalité due entraîne un blocage dans X3, de sorte que la livraison ne puisse pas se poursuivre.
- **EF-07** Client divers : la commande concernée est bloquée.
- **EF-08** Client avec compte : le blocage peut porter directement sur le client plutôt que sur la commande.
- **EF-09** Le blocage est idempotent : un élément déjà bloqué n’est pas rebloqué et ne génère pas de log en double.
- **EF-10** Chaque blocage enregistre le numéro de commande, le client, le montant de la pénalité, la date et l’heure, et le motif.

### 5.4 Déblocage

- **EF-11** Lorsque l’outil de planification indique que la pénalité est payée, l’intergiciel débloque la commande (client divers) ou le client (client avec compte) dans X3 au cycle suivant. Un client avec compte n’est débloqué que lorsqu’il n’a plus aucune pénalité due.
- **EF-12** Seuls les blocages posés par l’intergiciel sont levés. Les blocages posés par d’autres processus X3 (crédit, qualité, etc.) ne sont jamais touchés.
- **EF-13** L’administrateur peut aussi déclencher un déblocage manuel immédiat depuis l’interface, avec un motif obligatoire, qui est journalisé.

### 5.5 Détection des numéros de commande non concordants

Les numéros de commande sont saisis manuellement dans l’outil de planification : une faute de frappe ou une saisie volontairement erronée peut permettre à une commande d’échapper au blocage.

- **EF-14** Pour chaque numéro de commande lu, l’intergiciel vérifie qu’il existe dans X3.
- **EF-15** Les anomalies sont incluses dans un log envoyé par email aux personnes désignées (section 5.6).

### 5.6 Logs par email

- **EF-16** Les emails sont envoyés via le serveur SMTP de l’entreprise, configuré dans l’interface.
- **EF-17** La liste des personnes désignées (destinataires) est configurable et modifiable par l’administrateur.
- **EF-18** En cas d’échec d’envoi, l’intergiciel réessaie et journalise l’échec. Il n’arrête jamais le processus de blocage/déblocage.

## 6. Interface (configuration et suivi)

| Zone | Champs / fonctions |
|---|---|
| Base de l’outil de planification | Hôte, port, nom de la base, utilisateur, mot de passe, test de connexion |
| Connexion Sage X3 | Point d’accès, dossier, utilisateur, mot de passe, test de connexion |
| Traitement | Intervalle d’interrogation, déclencheur du blocage (toute pénalité / seuil maximum), démarrage/arrêt du service |
| SMTP | Serveur, port, sécurité (aucune/TLS/SSL), utilisateur, mot de passe, adresse expéditeur, email de test |
| Personnes désignées | Liste des adresses email destinataires des logs d’anomalies, fréquence d’envoi |
| Logs | Liste consultable des blocages, déblocages, anomalies et erreurs, avec filtres par date et numéro de commande, et export |
| Actions manuelles | Débloquer une commande ou un client avec un motif |

- **EF-19** L’accès à l’interface exige une authentification, réservée à l’administrateur.
- **EF-20** Les mots de passe et identifiants sont stockés chiffrés.

## 7. Règles de gestion

- **RG-01** L’outil de planification est la source de vérité pour les montants de pénalité et le statut de paiement. X3 s’aligne sur lui.
- **RG-02** Une commande ou un client n’est libéré dans X3 que lorsque la pénalité concernée est indiquée comme payée.
- **RG-03** Pour un client divers, on bloque la commande. Pour un client avec compte, on peut bloquer le client.
- **RG-04** Un numéro de commande introuvable dans X3 n’est jamais ignoré silencieusement. Il produit toujours une anomalie.
- **RG-05** Chaque blocage, déblocage, anomalie et email est journalisé et traçable.

## 8. Exigences non fonctionnelles

Fiabilité : reprise automatique après redémarrage ou coupure réseau.

Sécurité : accès en lecture seule à MySQL, compte X3 dédié avec droits minimaux, identifiants chiffrés.

Traçabilité : logs conservés pendant une durée configurable (par exemple 12 mois).

Performance : un cycle traite le volume quotidien de commandes bien en deçà de l’intervalle d’interrogation.

## 9. Hypothèses

- **H1** Le service s’exécute sur un serveur Windows ayant accès réseau à MySQL, X3 et au serveur SMTP.
- **H2** Le paiement de la pénalité est enregistré dans l’outil de planification, et l’intergiciel lit ce statut.
- **H3** Le client fournit un compte MySQL en lecture seule, un compte de service X3 et les informations SMTP.

## 10. Livrables et prochaines étapes

Service intergiciel et interface de configuration.

Guide d’installation et d’utilisation.

Plan de tests couvrant les scénarios de blocage, déblocage, non-concordance et email.

Prochaines étapes : le client valide ce document, puis l’implémentation est qualifiée et cadrée.
