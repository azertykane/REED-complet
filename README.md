# REED-complet

Application Flask de gestion des demandes de logement et de bourse du REED. Elle permet aux étudiants de déposer leurs dossiers, aux administrateurs de les traiter et d’exporter les résultats.

## Fonctionnalités

- Demandes de logement et de bourse avec dépôt de pièces jointes.
- Choix « nouveau bachelier » et niveau d’étude (L1 à L3, M1 et M2) pour le logement.
- Tableau de bord administrateur : suivi, validation, refus et suppression des demandes.
- Export des listes et des admis en PDF.
- Emails de confirmation via SendGrid.
- Base PostgreSQL Supabase et stockage privé des documents dans le bucket `Reed-Doc`.

## Prérequis

- Python 3.11 ou version plus récente.
- Un projet Supabase avec PostgreSQL et le bucket privé `Reed-Doc`.
- Un compte SendGrid, si les emails sont activés.

## Installation locale

```bash
git clone <url-du-depot>
cd REED-complet
python -m venv .venv
```

Sous Windows :

```powershell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Renseignez ensuite les valeurs de `.env` avec vos propres secrets. Ne versionnez jamais ce fichier.

## Variables d’environnement

| Variable | Description |
| --- | --- |
| `SECRET_KEY` | Clé longue et aléatoire pour les sessions Flask. |
| `DATABASE_URL` | URL PostgreSQL du pooler Supabase. |
| `SUPABASE_URL` | URL du projet Supabase. |
| `SUPABASE_SERVICE_ROLE_KEY` | Clé serveur Supabase, à ne jamais exposer dans le navigateur. |
| `SUPABASE_STORAGE_BUCKET` | Nom du bucket, `Reed-Doc`. |
| `SENDGRID_API_KEY` | Clé API SendGrid. |
| `MAIL_DEFAULT_SENDER` | Adresse d’expédition autorisée dans SendGrid. |
| `ADMIN_USERNAME` | Identifiant administrateur. |
| `ADMIN_PASSWORD` | Mot de passe administrateur fort. |

Un exemple sans secret est disponible dans [.env.example](.env.example).

## Lancer l’application

```bash
flask --app app run --debug
```

Puis ouvrez `http://127.0.0.1:5000`.

## Test local avec Docker

Docker Desktop doit être démarré. Créez le fichier local de variables, puis lancez l’application :

```powershell
Copy-Item .env.docker.example .env.docker
docker compose up --build
```

Ouvrez ensuite `http://localhost:5000`. Cette configuration utilise SQLite et des volumes Docker persistants ; elle ne contacte ni Supabase ni SendGrid. Pour arrêter l’environnement :

Le fichier `requirements.docker.txt` limite volontairement les dépendances au strict nécessaire pour ce test local. Les dépendances Supabase et Google restent dans `requirements.txt` pour la production.

```powershell
docker compose down
```

Pour supprimer également la base et les uploads de test :

```powershell
docker compose down -v
```

## Supabase

Au démarrage, l’application crée les tables nécessaires si elles n’existent pas. Le projet Supabase `REED-complet` utilise :

- Les tables `student_request` et `application_status` avec RLS activée.
- Le bucket `Reed-Doc`, privé, limité à 50 Mo.
- Les formats PDF, Word, JPEG, PNG, MP4, MOV et WebM.

Les documents sont enregistrés dans Supabase Storage. Ils ne sont accessibles aux administrateurs qu’au moyen d’URL signées temporaires.

## Déploiement Render

Le fichier [render.yaml](render.yaml) contient la configuration de service. Ajoutez les variables marquées comme privées dans les paramètres Render ; ne les placez pas dans le dépôt Git.

## Sécurité et données personnelles

- Les fichiers `.env`, jetons OAuth, clés privées, bases SQLite, uploads et données d’admis sont ignorés par Git.
- Le fichier d’admis local `static/data/admis.json` contient des données personnelles et ne doit pas être versionné.
- Ne partagez jamais `SUPABASE_SERVICE_ROLE_KEY`, `DATABASE_URL`, `SENDGRID_API_KEY` ou les mots de passe administrateur.

### Mesures OWASP appliquées

- Protection CSRF sur les formulaires et requêtes d’administration.
- Sessions `HttpOnly`, `Secure` en production, `SameSite=Strict` et expiration courte.
- Limitation des tentatives de connexion administrateur et comparaison à temps constant des identifiants.
- En-têtes HTTP de sécurité : CSP, HSTS en HTTPS, anti-clicjacking, `nosniff` et politique de permissions restrictive.
- Validation de l’extension et de la signature des fichiers avant leur envoi dans le bucket privé.
- Contrôle systématique de la session administrateur avant l’accès aux dossiers, exports et actions d’administration.
- RLS active sur les tables Supabase et documents délivrés avec des URL signées temporaires.

## Structure utile

```text
app.py              Routes Flask et logique métier
database.py         Modèles SQLAlchemy
templates/          Pages HTML
static/             Styles, médias publics et fichiers locaux
render.yaml         Déploiement Render
.env.example        Modèle des variables d’environnement
```
