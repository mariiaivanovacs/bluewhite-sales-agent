#!/usr/bin/env bash
# Открывает стенд по адресу за паролем: блок в Caddyfile. Запускает владелец сервера через sudo.
#   sudo deploy/site.sh <домен> <логин> [порт]
# Пароль вводится здесь и не виден, хранится только его хеш. Повторный запуск ничего не меняет.
set -euo pipefail
DOMAIN=${1:?домен}; LOGIN=${2:?логин}; PORT=${3:-8160}
CADDYFILE=${CADDYFILE:-/etc/caddy/Caddyfile}
[ "$(id -u)" -eq 0 ] || { echo "Запусти через sudo." >&2; exit 1; }
[[ $DOMAIN =~ ^[a-z0-9.-]+$ && $LOGIN =~ ^[a-z0-9_-]+$ && $PORT =~ ^[0-9]+$ ]] || { echo "Недопустимые символы" >&2; exit 1; }
if grep -qF "$DOMAIN {" "$CADDYFILE"; then echo "$DOMAIN уже есть, ничего не меняю."; exit 0; fi

read -r -s -p "Пароль стенда, от 14 символов: " first; echo
read -r -s -p "Ещё раз: " second; echo
[ "$first" = "$second" ] || { echo "Пароли не совпали, ничего не изменено." >&2; exit 1; }
[ "${#first}" -ge 14 ] || { echo "Слишком короткий, ничего не изменено." >&2; exit 1; }
hash=$(printf '%s\n%s\n' "$first" "$second" | caddy hash-password); unset first second
[[ $hash == \$2* || $hash == \$argon2* ]] || { echo "Хеш не получился, ничего не изменено." >&2; exit 1; }

backup="$CADDYFILE.bak-$DOMAIN"; cp -p "$CADDYFILE" "$backup"
restore() { cat "$backup" > "$CADDYFILE"; }
cat >> "$CADDYFILE" <<BLOCK

$DOMAIN {
    log
    header X-Robots-Tag "noindex, nofollow"
    basic_auth {
        $LOGIN $hash
    }
    redir / /demo
    reverse_proxy 127.0.0.1:$PORT {
        header_up -Authorization
    }
}
BLOCK
if ! caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1; then
  restore; echo "Caddy не принял изменение, старый файл вернул." >&2; exit 1
fi
if ! systemctl reload caddy; then
  restore; systemctl reload caddy || true
  echo "Caddy не перечитал файл, старый вернул." >&2; exit 1
fi
echo "Готово: https://$DOMAIN. Копия прежнего файла: $backup"
