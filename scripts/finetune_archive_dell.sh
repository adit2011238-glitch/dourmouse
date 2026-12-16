#!/usr/bin/env bash
# Optional: archive fine-tuning datasets and adapters to the Dell, encrypted. The Dell only STORES the archive;
# training happens on the Mac. Nothing is sent unless the Dell answers over Tailscale.
#
#   scripts/finetune_archive_dell.sh [--dry-run] [DIR ...]
#
# Default DIRs: the Dourmouse finetune folder (masked traces, promoted.json). Datasets and adapters you built elsewhere
# can be passed as DIRs. The tar is encrypted with AES-256 (openssl, PBKDF2) using a key file that stays on this Mac:
# ~/.dourmouse_archive_key (created 0600 on first use, never printed). Lose the key and the archive cannot be opened.
set -euo pipefail

DELL_USER="${DELL_USER:-adit}"
DELL_HOST="${DELL_HOST:-dourmouse-linux}"
DELL_KEY="${DELL_KEY:-$HOME/.ssh/id_ed25519_dell}"
DELL_DIR="${DELL_DIR:-dourmouse-archive}"
KEY_FILE="${ARCHIVE_KEY_FILE:-$HOME/.dourmouse_archive_key}"
CFG="${DOURMOUSE_CONFIG_DIR:-$HOME/Library/Application Support/Dourmouse}"
SSH_OPTS=(-i "$DELL_KEY" -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=yes)

dry=0
if [[ "${1:-}" == "--dry-run" ]]; then dry=1; shift; fi
dirs=("$@")
[[ ${#dirs[@]} -eq 0 ]] && dirs=("$CFG/finetune")

for d in "${dirs[@]}"; do
  [[ -d "$d" ]] || { echo "not a folder: $d" >&2; exit 2; }
done

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
name="dourmouse-finetune-$stamp.tar.gz.enc"
echo "would archive: ${dirs[*]}"
echo "to: $DELL_USER@$DELL_HOST:~/$DELL_DIR/$name (encrypted with $KEY_FILE)"

if ! ssh "${SSH_OPTS[@]}" "$DELL_USER@$DELL_HOST" true 2>/dev/null; then
  echo "the Dell is not reachable over Tailscale ($DELL_HOST); nothing was sent. Try again when it is on." >&2
  exit 3
fi
[[ $dry -eq 1 ]] && { echo "dry run: the Dell is reachable; nothing was sent."; exit 0; }

if [[ ! -f "$KEY_FILE" ]]; then
  umask 077
  openssl rand -base64 48 > "$KEY_FILE"
  chmod 600 "$KEY_FILE"
  echo "created a new archive key at $KEY_FILE (keep a copy somewhere safe; it is not on the Dell)."
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
tar -czf - "${dirs[@]}" 2>/dev/null | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass "file:$KEY_FILE" -out "$tmp/$name"
sha="$(shasum -a 256 "$tmp/$name" | cut -d' ' -f1)"
ssh "${SSH_OPTS[@]}" "$DELL_USER@$DELL_HOST" "mkdir -p ~/$DELL_DIR && chmod 700 ~/$DELL_DIR"
scp -q -i "$DELL_KEY" -o BatchMode=yes "$tmp/$name" "$DELL_USER@$DELL_HOST:$DELL_DIR/$name"
remote="$(ssh "${SSH_OPTS[@]}" "$DELL_USER@$DELL_HOST" "sha256sum ~/$DELL_DIR/$name | cut -d' ' -f1")"
if [[ "$sha" != "$remote" ]]; then echo "checksum mismatch after copy; the archive on the Dell is not trusted." >&2; exit 4; fi
echo "archived $name ($sha) to the Dell."
echo "restore: scp it back, then: openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:$KEY_FILE -in $name | tar -xzf -"
