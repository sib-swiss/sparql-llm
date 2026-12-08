#!/bin/bash

# Script to help deploy the system on the server
# SSH connections:
# expasychat is connecting to the server with your user

# NOTE: sudo password is stored in macOS Keychain under service "expasychat-sudo".
# To store it: security add-generic-password -a "$USER" -s "expasychat-sudo" -w
# To update it: security add-generic-password -U -a "$USER" -s "expasychat-sudo" -w


# Alternatively, connect manually:
# ssh expasychat

## Check env variables
# sudo -u podman bash -c 'cd /var/containers/podman/sparql-llm ; vim .env'

# NOTE: if OOM error, check `dmesg` on server and search for `oom`
# sudo -u podman bash -c 'dmesg'
# sudo -u podman bash -c 'journalctl -k '

# Get sudo password from macOS Keychain, or prompt if not stored
_get_sudo_pass() {
    if command -v security &>/dev/null; then
        security find-generic-password -a "$USER" -s "expasychat-sudo" -w 2>/dev/null && return
    fi
    read -rs -p "sudo password for expasychat: " _PASS
    echo ""
    printf '%s' "$_PASS"
}

ssh_cmd() {
    local sudo_pass
    sudo_pass=$(_get_sudo_pass)
    ssh expasychat "echo '${sudo_pass}' | sudo -S -u podman bash -c 'export XDG_RUNTIME_DIR=/run/user/1001 ; cd /var/containers/podman/sparql-llm ; $1'"
}



if [ "$1" = "build" ]; then
    echo "📦️ Re-building"
    ssh_cmd "git pull ; podman-compose -f compose.prod.yml up --force-recreate --build -d"

elif [ "$1" = "clean" ]; then
    echo "🧹 Cleaning up the index"
    ssh_cmd "git pull ; podman-compose -f compose.prod.yml build ; podman-compose -f compose.prod.yml down ; rm -rf data/lancedb data/lancedb-* data/endpoints_metadata.json ; pkill -9 aardvark-dns 2>/dev/null || true ; rm -rf /run/user/1001/containers/networks/aardvark-dns ; podman-compose -f compose.prod.yml up --force-recreate -d"

elif [ "$1" = "logs" ]; then
    ssh_cmd "podman-compose -f compose.prod.yml logs api"

elif [ "$1" = "down" ]; then
    ssh_cmd "podman-compose -f compose.prod.yml down"

elif [ "$1" = "index" ]; then
    echo "🔎 Re-indexing endpoints, swapped in the running API when healthy"
    ssh_cmd "git pull ; podman-compose -f compose.prod.yml run --rm api index"

elif [ "$1" = "import-entities-index" ]; then
    echo "Import entities embeddings from adsicore which has GPU to generate them"
    scp -r adsicore:/mnt/scratch/sparql-llm/data/lancedb/entities.lance ./data/lancedb/entities.lance

elif [ "$1" = "ddl-logs" ]; then
    mkdir -p data/prod
    scp expasychat:/var/containers/podman/sparql-llm/data/logs/mcp_logs.jsonl ./data/prod/
    scp expasychat:/var/containers/podman/sparql-llm/data/logs/requests.jsonl ./data/prod/
    scp expasychat:/var/containers/podman/sparql-llm/data/logs/likes.jsonl ./data/prod/
    scp expasychat:/var/containers/podman/sparql-llm/data/logs/dislikes.jsonl ./data/prod/
    scp expasychat:/var/containers/podman/sparql-llm/data/logs/user_questions.log ./data/prod/

elif [ "$1" = "netclean" ]; then
    echo "🔧 Cleaning up Podman network state and redeploying"
    ssh_cmd "git pull ; podman-compose -f compose.prod.yml down ; pkill -9 aardvark-dns ; rm -rf /run/user/1001/containers/networks/aardvark-dns ; podman-compose -f compose.prod.yml up -d"

# else
#     echo "🚀 Deploying"
#     # Clean up network state before deploying to avoid DNS issues
#     ssh_cmd "git pull ; podman-compose -f compose.prod.yml down ; pkill -9 aardvark-dns 2>/dev/null || true ; rm -rf /run/user/1001/containers/networks/aardvark-dns ; podman-compose -f compose.prod.yml up --force-recreate -d"
fi

# See service that starts the podman-compose:
# systemctl --user cat podman-compose@sparql-llm.service
