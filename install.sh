#!/bin/sh
# Install backupper on this machine: the program, the command and the systemd units of one side.
#
#   sudo ./install.sh active    on the server in use
#   sudo ./install.sh node      on the backup node
#
# Nothing is started. Running it again updates the program in place.
set -eu

role=${1:-}
case "$role" in
  active|node) ;;
  *) echo "usage: $0 active|node" >&2; exit 2 ;;
esac
[ "$(id -u)" = 0 ] || { echo "run this as root" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)

python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
  || { echo "backupper needs Python 3.11 or newer" >&2; exit 1; }
for tool in rsync ssh; do
  command -v "$tool" >/dev/null || { echo "$tool is not installed" >&2; exit 1; }
done
if [ "$role" = node ]; then
  for tool in rrsync restic; do
    command -v "$tool" >/dev/null || echo "note: $tool is not installed yet (the node needs it)"
  done
fi

lib=/usr/local/lib/backupper
rm -rf "$lib.new"
mkdir -p "$lib.new"
cp -R "$here/backupper" "$lib.new/"
find "$lib.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$lib.old"
[ -d "$lib" ] && mv "$lib" "$lib.old"
mv "$lib.new" "$lib"
rm -rf "$lib.old"

cat > /usr/local/bin/backupper <<'LAUNCHER'
#!/bin/sh
PYTHONPATH=/usr/local/lib/backupper exec python3 -m backupper "$@"
LAUNCHER
chmod 755 /usr/local/bin/backupper

mkdir -p /etc/backupper
if [ "$role" = active ]; then
  units="backupper.service backupper.timer"
  example=active.toml
else
  units="backupper-node.service backupper-node.timer"
  example=node.toml
fi
for unit in $units; do
  install -m 644 "$here/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
if [ ! -e "/etc/backupper/$example" ]; then
  install -m 640 "$here/examples/$example" "/etc/backupper/$example"
  echo "wrote /etc/backupper/$example: edit it before the first run"
fi

echo "backupper $(backupper --version) is installed ($role)."
echo "Next: see README.md, \"Setting it up\"."
