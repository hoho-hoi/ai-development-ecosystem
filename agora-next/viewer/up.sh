#!/bin/bash
# The viewer for agora wrappers (http://127.0.0.1:3011), beside the current one (3010).
# up.sh VIEWER_YAML (see viewer.example.yaml). GITHUB_KEYS: the folder where the module github puts its
# keys' files (its AGORA_GITHUB_TOKEN_DIR), for viewer.yaml's `github`. ORIGINS: other URLs it is opened at,
# separated by ; (e.g. through tailscale serve).
# Its source: ~/src/agora-webui-next (branch agora-next of the Open WebUI fork). Image:
#   docker build -f Dockerfile.agora -t agora-webui:next ~/src/agora-webui-next
set -e
D="$(cd "$(dirname "$0")" && pwd)"
CONFIG="$(realpath "${1:?up.sh VIEWER_YAML}")"
docker rm -f agora-webui-next >/dev/null 2>&1 || true
docker run -d --name agora-webui-next --network host --restart unless-stopped \
  -e HOST=127.0.0.1 -e PORT=3011 \
  -e WEBUI_AUTH=False -e WEBUI_NAME="agora next" \
  -e ENABLE_OLLAMA_API=False -e ENABLE_OPENAI_API=False \
  -e ENABLE_TITLE_GENERATION=False -e ENABLE_TAGS_GENERATION=False \
  -e ENABLE_FOLLOW_UP_GENERATION=False -e ENABLE_AUTOCOMPLETE_GENERATION=False \
  -e OFFLINE_MODE=True -e ENABLE_VERSION_UPDATE_CHECK=False \
  -e DEFAULT_LOCALE=ja-JP \
  -e CORS_ALLOW_ORIGIN="http://127.0.0.1:3011;http://localhost:3011${ORIGINS:+;$ORIGINS}" \
  ${MACHINE_CONNECTIONS:+-e MACHINE_CONNECTIONS} \
  ${GITHUB_KEYS:+-v "$GITHUB_KEYS:$GITHUB_KEYS:ro"} \
  -v /etc/localtime:/etc/localtime:ro \
  -v agora-webui-next:/app/backend/data \
  -v "$CONFIG:/run/agora/viewer.yaml:ro" \
  "${IMAGE:-agora-webui:next}" >/dev/null
for i in $(seq 1 60); do
  if curl -s -m 2 http://127.0.0.1:3011/health | grep -q true; then
    python3 "$D/install.py" http://127.0.0.1:3011 ~/src/agora-webui-next/backend/open_webui/agora/pipe.py "$D/agora_no_improve.py"
    echo READY; exit 0
  fi
  sleep 2
done
echo NOT_READY; docker logs --tail 30 agora-webui-next; exit 1
