#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p backups
NODE=${ETCD_NODE:-three-tier-ha-control-plane}
BACKUP="etcd-snapshot-$(date +%Y%m%d-%H%M%S).db"
ETCD_NODE="$NODE" ETCD_ENDPOINTS=https://127.0.0.1:2379 ./scripts/etcd.sh snapshot save "/var/lib/etcd/$BACKUP"
kubectl --context kind-three-tier-ha -n kube-system exec "etcd-${NODE}" -- etcdutl snapshot status "/var/lib/etcd/$BACKUP" -w table
podman cp "$NODE:/var/lib/etcd/$BACKUP" "backups/$BACKUP"
chmod 600 "backups/$BACKUP"
shasum -a 256 "backups/$BACKUP" > "backups/$BACKUP.sha256"
shasum -a 256 -c "backups/$BACKUP.sha256"
# Remove only the temporary snapshot, never the live member database.
podman exec "$NODE" rm -f "/var/lib/etcd/$BACKUP"
ls -lh "backups/$BACKUP"
