# 🏢 L-MARCHANDE ENTERPRISE
### Plateforme d'Engagement & Monétisation Réseaux Sociaux (Architecture Sécurisée)

L-MARCHANDE est une plateforme autonome de micro-tâches et d'engagement social construite avec **FastAPI**, **SQLite WAL** et un frontend natif haute performance sans dépendances CDN bloquantes.

---

## ⚡ Fonctionnalités & Sécurité

### 1. 🌐 Frontend & Expérience Utilisateur
- **Interface Sombre & Vert Clair** : CSS et JavaScript locaux sans dépendance CDN externe, thème sombre avec accents vert clair (`#22c55e` / `#4ade80`).
- **Missions Réseaux Sociaux** : Filtres par réseau (Instagram, Telegram, YouTube, TikTok, Twitter/X, Surf Web, etc.), réservation temporisée (25 minutes) et reprise encadrée après abandon/rejet.
- **Soumission & Revue des Tâches** : Les soumissions (`/api-check`, `/submit-proof`) passent au statut `submitted` et sont validées par l'administrateur ou l'annonceur propriétaire avant tout versement.
- **Espace Annonceur** : Création et annulation de campagnes **100% atomiques** (`BEGIN IMMEDIATE`) avec marge plateforme (40%), validation anti-SSRF/XSS des URLs et remboursement du budget non consommé lors de l'annulation.
- **Panneau d'Administration (`/admin`)** : Supervision globale, validation des tâches soumises, approbation des dépôts/retraits, gestion des utilisateurs (Bannir/Réactiver avec révocation immédiate des sessions) et journal d'audit.

### 2. 💳 Portefeuille, Dépôts & Retraits en Séquestre
- **Dépôts (`POST /api/wallet/deposit`)** : Crée une **intention de dépôt** (`status = 'pending'`) sans créditer le solde directement.
  - Confirmation automatique possible via **webhook signé HMAC-SHA256** (`POST /api/wallet/webhook/deposit`, clé `L_MARCHANDE_WEBHOOK_SECRET` distincte de la clé JWT, idempotence `event_id` + `payload_hash`, contrôle strict du montant et de la devise).
  - Confirmation manuelle par administrateur (`POST /api/admin/deposits/{tx_id}/approve`) avec référence externe vérifiable (`provider_ref`).
- **Retraits (`POST /api/wallet/withdraw`)** : Place les fonds en **séquestre (`hold_balance`)** avec statut `pending`.
  - Paiement ou rejet par administrateur (`/api/admin/withdrawals/{tx_id}/approve` avec `payout_reference` obligatoire, ou `/reject` avec remboursement atomique vers `balance`).

### 3. 🛡️ Sécurité Applicative & Base de Données
- **Mots de passe & JWT** : Hash PBKDF2-HMAC-SHA256 (100 000 itérations) et JWT HMAC-SHA256 avec révocation de session par `token_version` (déconnexion, changement de mot de passe, bannissement).
- **Secret de production obligatoire** : En mode production (`L_MARCHANDE_ENV=production`), `L_MARCHANDE_SECRET` (`>= 32` caractères aléatoires) doit être défini dans l'environnement (`.env`).
- **Protection CSRF & CORS** : Origines CORS restreintes (`L_MARCHANDE_CORS_ORIGINS`) et middleware CSRF vérifiant exactement schéma, hôte et port (`Origin`/`Referer`) sur toutes les requêtes mutantes authentifiées par cookie.
- **Contrôle d'accès serveur** : Vérification des rôles (`worker`, `advertiser`, `admin`) côté API et sur les routes HTML (`/admin`, routes applicatives), avec liste positive pour les fichiers statiques et blocage des traversées encodées.
- **Migrations SQLite versionnées** : Suivi via `schema_migrations`, contrainte `CHECK(role IN ('worker','advertiser','admin'))` et journalisation d'audit (`audit_logs`).

---

## 🚀 Démarrage Rapide (Local)

### Prérequis
- Python 3.10+
- Dépendances : `pip install -r backend/requirements.txt`

### Lancement :
```bash
python run_server.py
```
Le serveur démarre sur **`http://localhost:8000`** (documentation OpenAPI sur `http://localhost:8000/docs`).

---

## 🔑 Comptes de Démonstration Pré-configurés

| Rôle | Identifiant / Email | Mot de Passe | Solde Initial |
| :--- | :--- | :--- | :--- |
| **Administrateur** | `admin` (`admin@l-marchande.io`) | `AdminPass2026!` | $500.00 |
| **Travailleur (Worker)** | `top_worker` (`worker@l-marchande.io`) | `WorkerPass2026!` | $12.8450 |
| **Annonceur** | `lux_agency` (`agency@l-marchande.io`) | `AdvertPass2026!` | $250.00 |

---

## 🐳 Déploiement en Production (Docker)

1. Copiez `.env.example` vers `.env` et générez des secrets forts (au moins 32 caractères aléatoires) :
   ```bash
   cp .env.example .env
   python -c "import secrets; print('L_MARCHANDE_SECRET=' + secrets.token_hex(32))"
   python -c "import secrets; print('L_MARCHANDE_WEBHOOK_SECRET=' + secrets.token_hex(32))"
   ```
2. Définissez `L_MARCHANDE_ENV=production` et vos origines dans `L_MARCHANDE_CORS_ORIGINS`.
3. Démarrez le conteneur :
   ```bash
   docker-compose up -d --build
   ```

---
© 2026 **L-MARCHANDE** · Tous droits réservés.
