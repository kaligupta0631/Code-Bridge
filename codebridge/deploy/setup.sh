#!/usr/bin/env bash
# Install or update CodeBridge on a Linux server (docs/deploy.md).
#   ./setup.sh codebridge.example.com     first time, with your domain
#   ./setup.sh 203.0.113.7                first time, without a domain: uses 203-0-113-7.sslip.io
#   ./setup.sh                            later: rebuild and restart with the settings in .env
#   ./setup.sh show                       print the address and the sign-up code
# In a GitHub Codespace it runs by itself at every start and needs no address (docs/codespaces.md).
set -euo pipefail
cd "$(dirname "$0")"

die() { echo "setup: $*" >&2; exit 1; }
value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }
set_value() { if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else echo "$1=$2" >> .env; fi; }
codespace() { [ "${CODESPACES:-}" = true ]; }
show() {
    echo
    echo "CodeBridge is at https://$(value CODEBRIDGE_DOMAIN)"
    echo "Sign-up code for your users: $(value CODEBRIDGE_SIGNUP_CODE)"
    if codespace; then
        echo "Only you can open it until you make it public: Ports tab, right-click port 8080, Port Visibility, Public."
        echo "GitHub makes it private again each time the codespace restarts."
    else echo "(the certificate can take a minute)"; fi
}
if [ "${1:-}" = show ]; then
    [ -f .env ] || die "not installed yet"
    show; exit
fi
exec 9< setup.sh
flock -n 9 || { echo "Another setup is running. Waiting for it."; flock 9; }

command -v docker >/dev/null || die "Docker is not installed. See https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is missing"
if codespace; then      # after a restart Docker starts late, and its start script may stop it and try again
    steady=0
    for _ in $(seq 90); do
        if docker info >/dev/null 2>&1; then steady=$((steady + 1)); else steady=0; fi
        [ $steady -lt 3 ] || break
        sleep 2
    done
fi
docker info >/dev/null 2>&1 || die "cannot talk to Docker. Run this as root, or as a user in the docker group"
major=$(docker version --format '{{.Server.Version}}' | cut -d. -f1)
[ "$major" -ge 28 ] || die "Docker 28 or newer is needed for the sandbox networks (this is $major)"

if [ ! -f .env ]; then
    if codespace && [ $# -eq 0 ]; then set -- "$CODESPACE_NAME-8080.$GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN"; fi
    [ $# -eq 1 ] || die "give your domain or the server's public IP address"
    domain=$1
    if [[ $domain =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then domain="${domain//./-}.sslip.io"; fi
    [[ $domain =~ ^[A-Za-z0-9.-]+$ ]] || die "not a domain name: $domain"
    (umask 077 && : > .env)                              # only you can read the settings
    sed -e "s|^CODEBRIDGE_DOMAIN=.*|CODEBRIDGE_DOMAIN=$domain|" \
        -e "s|^CODEBRIDGE_SIGNUP_CODE=.*|CODEBRIDGE_SIGNUP_CODE=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')|" \
        -e "s|^DOCKER_GID=.*|DOCKER_GID=$(stat -c %g /var/run/docker.sock)|" env.example >> .env
    if codespace; then
        set_value COMPOSE_FILE compose.yaml:compose.codespaces.yaml
        set_value CODEBRIDGE_DATA /workspaces/.codebridge     # GitHub keeps /workspaces, also after a rebuild
        # GitHub's port forwarding hides the visitors' addresses, so these limits count everyone together
        set_value CODEBRIDGE_SIGNUPS_PER_ADDRESS 100
        set_value CODEBRIDGE_FAILURES_PER_ADDRESS 300
    fi
    echo "Settings written to $(pwd)/.env"
fi

data=$(value CODEBRIDGE_DATA)
[[ $data = /* ]] || die "CODEBRIDGE_DATA in .env must be a full path"
as_root() { if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi; }
as_root install -d -m 700 -o 10001 -g 10001 "$data"      # only the app's own user can read users' code
if command -v setfacl >/dev/null; then as_root setfacl -b -k "$data"; fi      # and no inherited exceptions to that
# When a codespace restarts, GitHub gives every file under /workspaces to its own user: take the data back
if codespace; then as_root chown -R 10001:10001 "$data"; fi

models=$(value CODEBRIDGE_MODELS); models=${models:-../models}
mkdir -p "$models"
chmod -R a+rX "$models" Caddyfile maven-mirror.conf      # the containers read these as another user
with_model=1
if [ ! -f "$models/codebridge-codet5p-220m/config.json" ]; then
    echo "Note: no trained model in $models, so migrations use the rules only (docs/deploy.md, step 4)."
    with_model=0
fi
if codespace; then
    set_value WITH_MODEL $with_model                          # without the model, leave out 1 GB of libraries
    set_value DOCKER_GID "$(stat -c %g /var/run/docker.sock)" # can change when the codespace is rebuilt
fi

build() { docker compose --profile sandbox build; }
build || { echo "The build stopped, maybe on a download. Trying once more."; sleep 10; build; }
docker compose up -d --remove-orphans
show
