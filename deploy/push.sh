#!/usr/bin/env bash
# Отправить код на сервер: только сохранённое в git, поэтому секреты и черновики не уедут.
#   deploy/push.sh <ssh-алиас> [папка на сервере]
set -euo pipefail
host=${1:?ssh-алиас}; dir=${2:-bluewhite}
cd "$(dirname "$0")/.."
[[ $dir =~ ^[A-Za-z0-9_-]+$ ]] || { echo "Папка: одно имя без слешей" >&2; exit 1; }
[ -f deploy/local/stand.conf ] || { echo "Нет deploy/local/stand.conf" >&2; exit 1; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || echo "Внимание: есть несохранённые изменения, на сервер они не попадут" >&2
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
git archive HEAD | tar -x -C "$tmp"
cp deploy/local/stand.conf "$tmp/stand.conf"
git rev-parse --short HEAD > "$tmp/VERSION"
rsync -rlptz --delete --exclude=/.env -e "ssh -o IdentitiesOnly=yes" "$tmp/" "$host:$dir/"
echo "На сервере: $(cat "$tmp/VERSION")"
