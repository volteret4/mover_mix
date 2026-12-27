#!/usr/bin/env bash
#
# Script Name: slskd_buscar.sh
# Description: Lanza una búsqueda en slskd (Soulseek en pepecono) y abre la web en sus resultados.
# Author: volteret4
# Repository: https://github.com/volteret4/
# Notes:
#   Uso: slskd_buscar.sh "artista canción"
#   La API de slskd solo escucha en 127.0.0.1:5031 de pepecono: se llama por ssh.
#   La web va por SWAG (tinyauth): https://slskd.pollete.duckdns.org
#   Quita la puntuación: en Soulseek "-palabra" excluye resultados.
#   Dependencies: - ssh pepecono      - python3      - notify-send      - _comun.sh (abrir_url)
#

SLSKD_HOST="${SLSKD_HOST:-pepecono}"
SLSKD_WEB="${SLSKD_WEB:-https://slskd.pollete.duckdns.org}"

source "$(dirname "$(readlink -f "$0")")/_comun.sh"

termino="$(echo "$*" | tr '\n' ' ' | sed 's/[][(){}"'"'"'.,:;!?&/_+*-]/ /g; s/  */ /g; s/^ //; s/ $//')"
if [[ -z "$termino" ]]; then
    notify-send -u critical "Soulseek" "No hay nada que buscar"
    exit 1
fi

id="$(cat /proc/sys/kernel/random/uuid)"
json="$(python3 -c 'import json, sys; print(json.dumps({"id": sys.argv[1], "searchText": sys.argv[2]}))' "$id" "$termino")"

respuesta="$(echo "$json" | ssh -o ConnectTimeout=5 -o BatchMode=yes "$SLSKD_HOST" \
    'curl -s -m 10 -w "\n%{http_code}" -H "Content-Type: application/json" --data-binary @- http://127.0.0.1:5031/api/v0/searches' 2>&1)"
codigo="$(tail -n 1 <<< "$respuesta")"

if [[ "$codigo" != 2* ]]; then
    notify-send -u critical "Soulseek: no se pudo buscar" "${termino}\n$(head -c 300 <<< "$respuesta")"
    exit 1
fi

notify-send "Soulseek" "Buscando: ${termino}"
abrir_url "${SLSKD_WEB}/searches/${id}"
