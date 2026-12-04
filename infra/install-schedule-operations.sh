#!/bin/bash
# Install only from an independently checked operator bundle, never from CI.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 1 ]]
user=schedule-ops
home=/var/lib/schedule-ops
command=/usr/local/libexec/schedule-operations
here=$(dirname -- "$(realpath -- "$0")")
read -r type key label extra < "$1"
[[ "$type" == ssh-ed25519 && "$key" =~ ^[A-Za-z0-9+/]{68}$ && "$label" == schedule-operations && -z "$extra" ]]
if ! getent passwd "$user" >/dev/null; then
    useradd --system --user-group --home-dir "$home" --shell /bin/sh --no-create-home "$user"
fi
IFS=: read -r name _ uid gid _ actual_home shell < <(getent passwd "$user")
[[ "$name" == "$user" && "$uid" =~ ^[0-9]+$ && "$uid" != 0 && "$actual_home" == "$home" && "$shell" == /bin/sh ]]
[[ $(id -G "$user") == "$gid" && ! -L "$home" && ! -L "$home/.ssh" && ! -L "$command" ]]
install -d -o root -g root -m 0755 "$home" "$home/.ssh" /usr/local/libexec
install -o root -g root -m 0755 "$here/schedule-operations.py" "$command"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
printf 'restrict,command="%s" %s %s %s\n' "$command" "$type" "$key" "$label" > "$stage/authorized_keys"
cat > "$stage/sudoers" <<EOF
$user ALL=(root) NOPASSWD: $command status, $command reprocess, $command restart-drive, $command deploy-queued
EOF
visudo -cf "$stage/sudoers" >/dev/null
install -o root -g root -m 0440 "$stage/sudoers" /etc/sudoers.d/schedule-operations
runuser -u "$user" -- env SSH_ORIGINAL_COMMAND=status "$command" >/dev/null
if runuser -u "$user" -- sudo -n -- /bin/sh -c true >/dev/null 2>&1; then
    echo 'Refused SSH provisioning: the account is permitted broader sudo.' >&2
    exit 1
fi
install -o root -g root -m 0644 "$stage/authorized_keys" "$home/.ssh/authorized_keys"
echo 'Permanent restricted Schedule operations account installed.'
