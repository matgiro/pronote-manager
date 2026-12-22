# Pronote manager

Tableau de bord Pronote pour suivre deux enfants (lycée et collège) depuis un
compte parent de l'ENT Auvergne-Rhône-Alpes, avec un résumé envoyé chaque soir
par notification (ntfy) et/ou par e-mail. Prévu pour tourner dans Docker sur
CasaOS.

Le tableau de bord affiche pour chaque enfant :
- les devoirs des 7 prochains jours (ceux déjà faits sont barrés) ;
- les notes des 14 derniers jours, avec la moyenne de la classe ;
- l'emploi du temps de la semaine, avec les cours annulés ou modifiés ;
- le nombre de messages non lus ;
- pour Lucas, les interros à venir, avec ses cours PDF résumés et des
  questions de révision préparées par Claude (voir plus bas).

Le résumé du soir porte sur le prochain jour de classe : horaires, cours
annulés, devoirs pas encore faits, nouvelles notes, et ce qu'il faut retenir
de la messagerie.

La page **Discussions** (`/discussions`) reprend la messagerie Pronote des 30
derniers jours de chaque enfant avec un résumé fait par Claude : en bref, ce
qu'il y a à faire (signer, payer, répondre…), les dates à noter, puis une ligne
par discussion. Chaque discussion peut aussi être résumée seule. Une petite
appli Android (dossier `android/`) affiche cette page, comme pour Rameur.

Les données viennent de [pronotepy](https://github.com/bain3/pronotepy), une
bibliothèque non officielle : un changement de Pronote ou de l'ENT peut casser
la connexion jusqu'à la mise à jour de la bibliothèque.

## Installation sur un NAS (Synology, QNAP) ou un mini PC

1. Crée un dossier `pronote-manager` et copie-y `docker-compose.yml` (le
   sous-dossier `data` est créé et ses droits réglés au démarrage).
2. Lance-le (Container Manager › Projet, Container Station, ou
   `docker compose up -d`). Au premier démarrage, l'appli crée elle-même
   `data/config.yaml` : aucun fichier de configuration à écrire.
3. Ouvre `http://<IP>:8085` › ⚙ Réglages : enfants et adresses Pronote,
   connexion par QR code, Claude.

## Installation facile avec CasaOS (recommandée, comme Rameur)

Aucune ligne de commande :

1. CasaOS → **Fichiers** → `DATA` → `AppData` → crée le dossier `pronote-manager`
   → dépose-y **pronote-manager.zip** (sans le décompresser) et **config.yaml**
   (rempli avec les adresses Pronote, voir ci-dessous).
2. CasaOS → **App Store** → **+** → **Installer une appli personnalisée** →
   **Importer** → colle le contenu de `deploy/docker-compose.casaos.yml`.
   Avant **Installer**, remplis `PRONOTE_USERNAME` et `PRONOTE_PASSWORD`
   (identifiants ENT parent) dans les variables d'environnement.
3. Le premier démarrage prend 2 à 4 minutes. Ensuite :
   `http://<IP-du-CasaOS>:8085/settings` → colle le jeton Claude → **Tester**.

**Mise à jour** : remplace `pronote-manager.zip` dans le même dossier et
redémarre l'appli dans CasaOS. Les données (`data/`) sont conservées.

L'installation manuelle ci-dessous (git + docker compose) reste possible.

## 1. Préparer la configuration

Il faut l'adresse de l'**espace parents Pronote** de chaque établissement :
connecte-toi à l'ENT, ouvre Pronote, puis copie l'adresse affichée jusqu'à
`parent.html` (par exemple `https://0380XXXX.index-education.net/pronote/parent.html`).

Sur le CasaOS, en SSH :

```bash
mkdir -p /DATA/AppData/pronote-manager/data
cd /DATA/AppData/pronote-manager
git clone https://github.com/matgiro/pronote-manager.git app
cp app/config.example.yaml config.yaml     # renseigner les 2 adresses Pronote et les prénoms
cp app/.env.example app/.env               # renseigner identifiant et mot de passe ENT
chmod 600 app/.env
sudo chown 1000 data
```

Les identifiants restent dans `.env`, qui n'est jamais versionné.

Si l'établissement active la double authentification Pronote (code PIN /
appareil de confiance), la connexion automatique peut être refusée : le
tableau de bord l'indiquera en rouge.

## 2. Lancer

```bash
cd /DATA/AppData/pronote-manager/app
docker compose up -d --build
```

Le tableau de bord est sur `http://<ip-du-casaos>:8085`. Le conteneur apparaît
dans CasaOS ; on peut aussi importer `docker-compose.yml` via
*App Store > Custom Install > Import*, une fois l'image publiée sur
`ghcr.io/matgiro/pronote-manager` par l'action GitHub du dépôt.

## 3. Résumé du soir

Dans `.env` :
- **ntfy** : `NTFY_URL=http://<ip>:<port>/<sujet>` (l'appli ntfy existe dans
  l'App Store CasaOS, et sur Android/iOS pour recevoir les notifications) ;
- **e-mail** : `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD` (pour Gmail, un mot de
  passe d'application), `MAIL_TO` (adresses séparées par des virgules).

L'heure se règle avec `summary_time` dans `config.yaml` (19:00 par défaut).
`/summary` montre l'aperçu du résumé, `POST /summary/send` l'envoie tout de
suite.

## 4. Résumé des discussions avec Claude (comme Rameur)

Les résumés passent par **Claude Code** (`claude -p`, installé dans l'image
Docker) avec ton abonnement Claude : rien n'est facturé à l'usage.

1. Sur ton PC, dans un terminal où Claude Code est installé :
   `claude setup-token` → connecte-toi → copie le jeton (`sk-ant-oat01-…`).
2. Ouvre `http://<ip-du-casaos>:8085/settings` → colle le jeton → **Enregistrer**
   → **Tester** : « Claude répond ✓ ». Le jeton est gardé sur le serveur
   (`data/settings.json`) et n'est jamais renvoyé au téléphone.

Après chaque mise à jour (toutes les 30 min), les discussions qui ont changé
sont résumées à nouveau ; sinon le résumé précédent est réutilisé, Claude n'est
pas rappelé. Le contenu des messages des 30 derniers jours est envoyé à Claude
au moment du résumé. Une clé API Anthropic (payante à l'usage) peut remplacer
le jeton dans les Réglages. `discussions_days` et `auto_summary` se règlent
dans `config.yaml`.

À vérifier au premier essai : l'appli lit les messages comme le fait
pronotepy ; si Pronote les marquait comme lus, les non-lus disparaîtraient de
ton espace Pronote.

## 5. Appli Android

Le dossier `android/` contient une appli « Pronote » qui affiche la page
Discussions du CasaOS (même principe que Rameur). Rien n'est stocké sur le
téléphone à part l'adresse du serveur.

1. À chaque modification de `android/`, l'action GitHub **APK Android** fabrique
   l'appli et la publie dans la release **apk** :
   `https://github.com/matgiro/pronote-manager/releases/download/apk/Pronote.apk`
   (dépôt privé : connecte-toi à GitHub dans le navigateur du téléphone).
2. Sur le téléphone : télécharge et ouvre `Pronote.apk`, autorise l'installation.
   Les mises à jour s'installent par-dessus (même signature, clé dans `android/keystore`).
3. Au premier lancement, saisis l'adresse du CasaOS (pré-remplie
   `http://192.168.1.27:8085`). Pour la changer : ⚙ Réglages → « Changer
   l'adresse du serveur ».

## 6. Préparer les interros (Lucas, au collège)

Activé par `revision: true` sur l'enfant dans `config.yaml`. À chaque
actualisation, l'application :

1. **repère les interros à venir** (21 jours) : cours marqués « devoir
   surveillé » dans l'emploi du temps, et travail à faire qui parle d'interro,
   de contrôle, de DS, d'évaluation, de QCM… Chaque nouvelle interro déclenche
   une notification, et le résumé du soir rappelle celles de la semaine ;
2. **récupère tous les PDF envoyés par les profs** depuis la rentrée : pièces
   jointes de tous les contenus du cahier de textes, du travail à faire et des
   devoirs, quel que soit le nom du fichier (« WS2 », « fiche.PDF »…), rangés
   par matière dans
   `/DATA/AppData/pronote-manager/data/courses/<enfant>/<matière>/` ;
3. **fait résumer chaque PDF par Claude** en fiche de révision (5 par passage
   au plus ; un PDF scanné est lu directement par Claude) ;
4. **prépare une interro blanche** 4 jours avant : points à revoir, questions
   de cours, QCM, exercices et corrigé, tirés des fiches de la matière, puis
   envoie une notification avec le lien.

Tout se consulte sur `/revision/<enfant>` (lien depuis le tableau de bord),
avec un bouton pour refaire les questions.

Claude passe par Claude Code et le jeton de l'abonnement, comme le résumé des
discussions : lancer `claude setup-token` sur un ordinateur où Claude Code est
installé, puis coller le jeton dans la page Réglages de l'appli ou dans
`CLAUDE_CODE_OAUTH_TOKEN` du fichier `.env`. Sans jeton, les interros et les PDF
sont quand même récupérés, sans résumé ni questions.

## 7. Vacances scolaires

Les vacances officielles des zones A, B et C sont intégrées jusqu'à l'été 2028
(`app/vacances.py`, à compléter quand le calendrier suivant sera publié). La zone
est trouvée d'après le numéro d'établissement de l'adresse Pronote ; elle se
force dans ⚙ Réglages › Vacances scolaires ou avec `zone:` dans `config.yaml`.

Pendant les vacances, l'application affiche tous les devoirs et l'emploi du temps
de la semaine de la rentrée, plus une révision à cocher par matière. Pour les
enfants dont les cases Cours / Fiches / S'entraîner sont cochées, elle y joint les
cours vus depuis la reprise précédente et prépare fiches et exercices, 2 matières
par mise à jour. Le résumé du soir suit la même logique.

## Pages utiles

| Adresse | Rôle |
| --- | --- |
| `/` | tableau de bord |
| `/discussions` | messagerie résumée par Claude |
| `/settings` | jeton Claude, modèle, test |
| `POST /refresh` | relancer la récupération |
| `/summary` | aperçu du résumé texte |
| `/api/data` | données brutes en JSON |
| `/revision/<enfant>` | interros, cours PDF résumés, interros blanches |

## Développement

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/pytest -q
```

Les tests utilisent un faux client Pronote et ne se connectent à rien.
