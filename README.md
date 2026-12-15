# Pronote manager

Tableau de bord Pronote pour suivre deux enfants (lycée et collège) depuis un
compte parent de l'ENT Auvergne-Rhône-Alpes, avec un résumé envoyé chaque soir
par notification (ntfy) et/ou par e-mail. Prévu pour tourner dans Docker sur
CasaOS.

Le tableau de bord affiche pour chaque enfant :
- les devoirs des 7 prochains jours (ceux déjà faits sont barrés) ;
- les notes des 14 derniers jours, avec la moyenne de la classe ;
- l'emploi du temps de la semaine, avec les cours annulés ou modifiés ;
- le nombre de messages non lus.

Le résumé du soir porte sur le prochain jour de classe : horaires, cours
annulés, devoirs pas encore faits, nouvelles notes.

Les données viennent de [pronotepy](https://github.com/bain3/pronotepy), une
bibliothèque non officielle : un changement de Pronote ou de l'ENT peut casser
la connexion jusqu'à la mise à jour de la bibliothèque.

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

## Pages utiles

| Adresse | Rôle |
| --- | --- |
| `/` | tableau de bord |
| `POST /refresh` | relancer la récupération |
| `/summary` | aperçu du résumé texte |
| `/api/data` | données brutes en JSON |

## Développement

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/pytest -q
```

Les tests utilisent un faux client Pronote et ne se connectent à rien.
