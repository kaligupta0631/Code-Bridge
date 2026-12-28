#!/usr/bin/env bash
# Checks a running installation (docs/deploy.md): sign-in, limits, isolation, a full migration, a killed worker and
# a restart. Takes 3 to 15 minutes. Uses two test accounts and deletes them at the end; other users' data is not
# touched, but the service is restarted twice. Run it as root or as a user in the docker group.
set -euo pipefail
cd "$(dirname "$0")"

value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }
domain=$(value CODEBRIDGE_DOMAIN)
tmp=$(mktemp -d)
curl_() { curl -sS --max-time 20 --resolve "$domain:443:127.0.0.1" --resolve "$domain:80:127.0.0.1" ${insecure:-} "$@"; }
if [ "$domain" = localhost ]; then insecure=-k; fi      # a test on one machine: Caddy signs the certificate itself
site=https://$domain
codespaces=$(value COMPOSE_FILE | grep -c codespaces || true)
if [ "$codespaces" = 1 ]; then site=http://localhost:8080; fi       # how GitHub's port forwarding calls it
status() { curl_ -o /dev/null -w '%{http_code}' "$@" || true; }
failed=0       # a failed check does not stop the others, so one run shows every problem
want() { if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1: expected $3, got $2"; failed=1; fi; }
inside() { local service=$1; shift; docker compose exec -T -e CODEBRIDGE_TASK=smoke "$service" python - "$@" < smoke_inside.py; }
healthy() {
    for _ in $(seq 1 90); do
        if [ "$(status "$site/healthz")" = 200 ] \
           && docker compose exec -T worker python -m codebridge.server.worker --health 2>/dev/null; then return; fi
        sleep 2
    done
    echo "FAIL  the service does not answer"; exit 1
}
socket() {      # status of a websocket request; 101 means it was accepted
    status --http1.1 --max-time 4 -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
        -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "$@" "$site/_stcore/stream" 2>/dev/null
}
page_token() {  # what our page sends with the websocket; it reads it from a cookie
    curl_ -o /dev/null -b "$1" -c "$1" "$site/_stcore/health"
    awk '$6 == "_streamlit_xsrf" {print $7}' "$1"
}
suffix=$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')
A=smoke-a-$suffix; B=smoke-b-$suffix
finish() {
    code=$?
    [ $code != 0 ] || code=$failed
    if [ $code != 0 ]; then
        echo "-- jobs"
        docker compose exec -T worker sh -c 'cd "$CODEBRIDGE_DATA/logs" && tail -n 45 $(ls -t | head -2)' || true
        echo "-- services"
        docker compose logs --tail 60 web worker maven-mirror caddy || true
    fi
    for u in "$A" "$B"; do
        echo "$u" | docker compose exec -T worker python -m codebridge.server.admin delete "$u" >/dev/null 2>&1 || true
    done
    rm -rf "$tmp"
    if [ $code = 0 ]; then echo "All checks passed."; else echo "Something failed: see the FAIL lines."; fi
    exit $code
}
trap finish EXIT

echo "== from outside"
healthy
[ "$codespaces" = 1 ] || want "http goes to https" "$(status "http://$domain/")" 308
want "the app asks for sign-in" "$(status "$site/")" 303
want "files need a session" "$(status "$site/media/x")" 401
want "uploads need a session" "$(status -X PUT --data x "$site/_stcore/upload_file/a/b")" 401
want "the websocket needs a session" "$(socket)" 403
published=$(docker ps --filter label=com.docker.compose.project=codebridge --format '{{.Label "com.docker.compose.service"}} {{.Ports}}' | grep -e '->' | cut -d' ' -f1 | sort -u)
want "only caddy has open ports" "$published" caddy
for u in "$A" "$B"; do
    password=$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')
    want "wrong sign-up code is refused" "$(status --data-urlencode "name=$u" --data-urlencode "password=$password" -d code=wrong "$site/signup")" 400
    want "sign-up" "$(status -c "$tmp/$u" --data-urlencode "name=$u" --data-urlencode "password=$password" \
        --data-urlencode "code=$(value CODEBRIDGE_SIGNUP_CODE)" "$site/signup")" 303
done
want "signed in" "$(status -b "$tmp/$A" "$site/")" 200
ours="Sec-WebSocket-Protocol: streamlit, $(page_token "$tmp/$A")"
theirs="Sec-WebSocket-Protocol: streamlit, $(page_token "$tmp/$B")"
want "the browser can talk to the backend" "$(socket -b "$tmp/$A" -H "Origin: $site" -H "$ours")" 101
want "other sites cannot use the session" "$(socket -b "$tmp/$A" -H 'Origin: https://evil.example' -H "$ours")" 403
want "nor when the address is hidden" "$(socket -b "$tmp/$A" -H "Origin: $site" -H "$theirs")" 403
want "a sign-in form on another site is refused" "$(status -H 'Sec-Fetch-Site: same-site' -d name=x -d password=x "$site/login")" 403

echo "== inside"
inside web web || failed=1
inside worker worker || failed=1
inside worker attack || failed=1

echo "== a migration, with the worker killed in the middle"
if inside web start "$A"; then
    sleep 25
    docker compose kill -s KILL worker >/dev/null 2>&1
    docker compose up -d >/dev/null 2>&1
    healthy
    inside web finish "$A" || failed=1
else failed=1; fi
inside web empty "$B" || failed=1

echo "== restart and backup"
docker compose down >/dev/null 2>&1
docker compose up -d >/dev/null 2>&1
healthy
want "still signed in after a restart" "$(status -b "$tmp/$A" "$site/")" 200
want "the job is still there" "$(docker compose exec -T worker python -m codebridge.server.admin users | grep -c "^$A .* 1 job")" 1
as_root() { if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi; }
archive=$(as_root ./backup.sh "$tmp/backup")
want "the backup has the accounts" "$(as_root tar -tzf "$archive" | grep -c '^./server.sqlite$')" 1
as_root rm -rf "$tmp/backup"
