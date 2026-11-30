#!/bin/sh
# Session container entrypoint.
# The broker copies the session bundle in as /agora-bundle.tar before starting
# the container. Unpack it (→ /workspace and /home/agent/.agora), give it to the
# unprivileged agent user, then run the ACP adapter as that user. stdout is
# the ACP connection, so nothing else may be printed there.
set -eu

# A workspace mounted from the host (AGORA_WORKSPACE_MOUNTED, its path) is
# left as it is; the agent runs as its owner, so files it writes there belong
# to that owner on the host too.
if [ -n "${AGORA_WORKSPACE_MOUNTED:-}" ]; then
    uid=$(stat -c %u "$AGORA_WORKSPACE_MOUNTED"); gid=$(stat -c %g "$AGORA_WORKSPACE_MOUNTED")
else
    uid=$(id -u agent); gid=$(id -g agent)
fi

if [ -f /agora-bundle.tar ]; then
    tar -xf /agora-bundle.tar -C / >&2
    rm -f /agora-bundle.tar
    if [ -n "${AGORA_WORKSPACE_MOUNTED:-}" ]; then
        chown -R "$uid:$gid" /home/agent
    else
        chown -R agent:agent /workspace /home/agent
    fi
fi

exec setpriv --reuid="$uid" --regid="$gid" --clear-groups env HOME=/home/agent USER=agent "$@"
