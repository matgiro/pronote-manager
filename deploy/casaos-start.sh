#!/bin/sh
# Démarrage de Pronote dans CasaOS (appelé par deploy/docker-compose.casaos.yml).
# $1 = "True" quand un nouveau pronote-manager.zip vient d'être décompressé.
set -e
R=/pm

if [ ! -f "$R/config.yaml" ]; then
  cp "$R/app/config.example.yaml" "$R/config.yaml"
  echo "config.yaml créé dans /DATA/AppData/pronote-manager : remplis les adresses Pronote puis redémarre l'appli"
fi

if [ "$1" = "True" ] || [ ! -x "$R/venv/bin/uvicorn" ]; then
  echo "Installation des bibliothèques Python (une à deux minutes)"
  python -m venv "$R/venv"
  "$R/venv/bin/pip" install --no-cache-dir -q --disable-pip-version-check -r "$R/app/requirements.txt"
  touch "$R/app/.installe"
fi

# Node.js et Claude Code (pour les résumés) s'installent en arrière-plan : la première fois,
# ça peut prendre 5 à 10 minutes, mais l'appli est utilisable tout de suite.
install_claude() {
  if ! command -v node >/dev/null 2>&1; then
    echo "Installation de Node.js en arrière-plan (5 à 10 min la première fois)"
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends nodejs npm ca-certificates >/dev/null 2>&1
  fi
  if [ ! -x "$R/npm/bin/claude" ]; then
    echo "Installation de Claude Code en arrière-plan"
    npm install -g --silent --prefix "$R/npm" @anthropic-ai/claude-code
  fi
  echo "Claude Code prêt : colle ton jeton dans http://<IP-du-CasaOS>:8085/settings puis Tester"
}
if ! command -v node >/dev/null 2>&1 || [ ! -x "$R/npm/bin/claude" ]; then
  install_claude &
fi

mkdir -p "$R/data/claude-home"
echo "Démarrage de Pronote : http://<IP-du-CasaOS>:8085"
cd "$R/app"
exec "$R/venv/bin/uvicorn" app.main:app_factory --factory --host 0.0.0.0 --port 8000
