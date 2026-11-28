#!/usr/bin/env bash
set -euo pipefail
NODE=${ETCD_NODE:-three-tier-ha-control-plane}
ENDPOINTS=${ETCD_ENDPOINTS:-https://127.0.0.1:2379}
kubectl --context kind-three-tier-ha -n kube-system exec "etcd-${NODE}" -- \
  etcdctl --endpoints="$ENDPOINTS" \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key "$@"
