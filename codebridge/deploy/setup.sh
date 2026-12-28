#!/usr/bin/env bash
# Install or update CodeBridge on a Linux server (docs/deploy.md).
#   ./setup.sh codebridge.example.com     first time, with your domain
#   ./setup.sh 203.0.113.7                first time, without a domain: uses 203-0-113-7.sslip.io
#   ./setup.sh                            later: rebuild and restart with the settings in .env
set -euo pipefail
cd "$(dirname "$0")"

die() { echo "setup: $*" >&2; exit 1; }
command -v docker >/dev/null || die "Docker is not installed. See https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is missing"
docker info >/dev/null 2>&1 || die "cannot talk to Docker. Run this as root, or as a user in the docker group"
major=$(docker version --format '{{.Server.Version}}' | cut -d. -f1)
[ "$major" -ge 28 ] || die "Docker 28 or newer is needed for the sandbox networks (this is $major)"

if [ ! -f .env ]; then
    [ $# -eq 1 ] || die "give your domain or the server's public IP address"
    domain=$1
    if [[ $domain =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then domain="${domain//./-}.sslip.io"; fi
    [[ $domain =~ ^[A-Za-z0-9.-]+$ ]] || die "not a domain name: $domain"
    (umask 077 && : > .env)                              # only you can read the settings
    sed -e "s|^CODEBRIDGE_DOMAIN=.*|CODEBRIDGE_DOMAIN=$domain|" \
        -e "s|^CODEBRIDGE_SIGNUP_CODE=.*|CODEBRIDGE_SIGNUP_CODE=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')|" \
        -e "s|^DOCKER_GID=.*|DOCKER_GID=$(stat -c %g /var/run/docker.sock)|" env.example >> .env
    echo "Settings written to $(pwd)/.env"
fi
value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }

data=$(value CODEBRIDGE_DATA)
[[ $data = /* ]] || die "CODEBRIDGE_DATA in .env must be a full path"
as_root() { if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi; }
as_root install -d -m 700 -o 10001 -g 10001 "$data"      # only the app's own user can read users' code

models=$(value CODEBRIDGE_MODELS); models=${models:-../models}
mkdir -p "$models"
chmod -R a+rX "$models" Caddyfile maven-mirror.conf      # the containers read these as another user
[ -f "$models/codebridge-codet5p-220m/config.json" ] ||
    echo "Note: no trained model in $models, so migrations use the rules only (docs/deploy.md, step 4)."

build() { docker compose --profile sandbox build; }
build || { echo "The build stopped, maybe on a download. Trying once more."; sleep 10; build; }
docker compose up -d --remove-orphans
echo
echo "Running at https://$(value CODEBRIDGE_DOMAIN)   (the certificate can take a minute)"
echo "Sign-up code for your users: $(value CODEBRIDGE_SIGNUP_CODE)"
