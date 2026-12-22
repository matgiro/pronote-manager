#!/bin/sh
# Démarré en root : donne le dossier /data à l'utilisateur de l'appli (Docker le crée en root
# s'il n'existait pas sur le NAS), puis lance l'appli sans les droits root.
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p /data
  find /data ! -user pronote -exec chown pronote:pronote {} + 2>/dev/null || true
  exec setpriv --reuid=pronote --regid=pronote --init-groups "$@"
fi
exec "$@"
