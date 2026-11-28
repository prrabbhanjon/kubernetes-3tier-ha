# Kubernetes High Availability Infrastructure | Podman + kind

A production-style learning lab using kind, Podman, three control-plane nodes and three workers. This repository covers the infrastructure foundation, CoreDNS HA, etcd backup and controlled node-failure exercises. The PostgreSQL/FastAPI/NGINX three-tier application is a future phase; the included NGINX deployment is a smoke-test workload only.

## 1. Architecture and environment

**Evidence note:** Terminal screenshot-style images in this guide are reconstructed from supplied command outputs, with selected columns and lines for readability. They are not original screen captures. No unobserved backup or failover result is depicted.

```mermaid
graph TD
  Runtime[Podman environment] --> LB[Envoy API LB :6445]
  LB --> CP1[Control plane 1 / etcd / CoreDNS]
  LB --> CP2[Control plane 2 / etcd / CoreDNS]
  LB --> CP3[Control plane 3 / etcd / CoreDNS]
  CP1 --- CP2
  CP2 --- CP3
  CP3 --- CP1
  DNS[kube-dns ClusterIP] --> CP1
  DNS --> CP2
  DNS --> CP3
  W1[Worker 1 / zone-a] --> DNS
  W2[Worker 2 / zone-b] --> DNS
  W3[Worker 3 / zone-c] --> DNS
```

Observed environment (November 2026): ARM64, Podman client 5.8.3/server 5.8.11, kind v0.33.0, Kubernetes v1.37.0, containerd 2.3.4, libkrun VM, 10 vCPUs, 14.9 GiB RAM, 93 GiB disk, rootful Podman, cgroup v2/systemd, crun. Default kindnet CNI and local-path storage. The observed API load balancer was Envoy v1.36.2, not HAProxy. Versions may differ on another installation; the configuration uses the installed kind release's default node image.

All six nodes run inside one VM. Zones are simulated labels, not independent failure domains. The shared runtime, single Envoy container and local storage are single points of failure. This is not a production deployment or a physical HA design.

## 2. Install and verify prerequisites

Install Podman Desktop using its official installer (https://podman-desktop.io/). Install kind, kubectl and jq using the appropriate package manager or official binaries, then verify:

```bash
podman version
kind version
kubectl version --client
podman machine list
```

Open Podman Desktop and initialize a machine if none exists. For an existing stopped machine, configure resources (this interrupts existing containers; save any work first):

```bash
podman machine stop
podman machine set --cpus 10 --memory 15258 --rootful=true
podman machine start
podman machine list
podman system connection list
podman info --format json | jq '.host | {cgroupVersion,cgroupManager,ociRuntime,security}'
podman machine ssh 'free -h; nproc; df -h /'
```

If no machine exists, initialize one instead with `podman machine init --cpus 10 --memory 15258 --disk-size 93 --rootful`, then start it. Use the default rootful connection (check `podman system connection list`). The observed VM provider was libkrun; no provider switch was required. Reserve sufficient resources for the host environment. Do not delete an existing machine just to resize it.

![Runtime verification](docs/screenshots/01-runtime.png)

## 3. Set up the project

Place this repository in `~/kubernetes-3tier-ha` (or use your own path), then:

```bash
cd ~/kubernetes-3tier-ha
export KIND_EXPERIMENTAL_PROVIDER=podman
kind get clusters
podman ps -a
kubectl config get-contexts
```

Delete old clusters only if they are disposable. In the original lab, `kind` and `kind-cluster` were removed before creation:

```bash
# Optional and destructive; only for unwanted clusters:
kind delete cluster --name kind
kind delete cluster --name kind-cluster
```

Do not remove unrelated containers or use a global Podman prune.

## 4. Deploy the six-node HA cluster

Review `infrastructure/kind-ha.yaml`. It defines three control planes, three workers, zone labels and a loopback-only API port. Do not set `node-role.kubernetes.io/worker` in the kind startup labels.

```bash
kind create cluster --name three-tier-ha \
  --config infrastructure/kind-ha.yaml --retain --wait 10m
kubectl config use-context kind-three-tier-ha
kubectl wait --for=condition=Ready nodes --all --timeout=300s
kubectl get nodes -o wide
kubectl get pods -A -o wide
podman ps
```

Apply worker role labels via the administrative Kubernetes API **after** registration:

```bash
for NODE in three-tier-ha-worker three-tier-ha-worker2 three-tier-ha-worker3; do
  kubectl label node "$NODE" node-role.kubernetes.io/worker= --overwrite
done
kubectl get nodes -L topology.kubernetes.io/zone
```

Expected: all six nodes Ready; three workers in zone-a/b/c, three etcd pods, three API servers, three schedulers and three controller managers. The original node IPs were 10.89.0.21/.19/.18 (control planes) and .22/.20/.17 (workers); rediscover addresses on rebuild.

![Six Ready nodes](docs/screenshots/02-nodes.png)

## 5. Configure CoreDNS HA

Initially both CoreDNS replicas ran on the first control plane. The target is exactly one on each control-plane node, leaving workers for applications.

```bash
kubectl get nodes -l node-role.kubernetes.io/control-plane
kubectl describe node three-tier-ha-control-plane | grep Taints
kubectl -n kube-system get deployment coredns -o json | jq '.spec.template.spec.tolerations'
kubectl -n kube-system patch deployment coredns --type=merge --patch-file infrastructure/coredns-patch.yaml
kubectl -n kube-system rollout status deployment/coredns --timeout=180s
kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
kubectl apply -f infrastructure/coredns-pdb.yaml
kubectl -n kube-system get pdb coredns-pdb
```

The merge patch preserves the existing kubeadm CoreDNS tolerations, including the control-plane NoSchedule toleration. If absent in another distribution, add the appropriate toleration before expecting the rollout to succeed. `nodeSelector` restricts placement, required anti-affinity prevents co-location, and rolling update maxSurge=0/maxUnavailable=1 allows updates with exactly three eligible nodes. The PDB permits one voluntary disruption when all three replicas are healthy; it cannot prevent involuntary failures or guarantee availability during a Deployment rollout.

Observed final CoreDNS pod IPs: 10.244.0.5, 10.244.1.2, 10.244.2.3, one per control plane. Temporary scheduling/readiness warnings during the rollout cleared as all pods reached 1/1 Running with zero restarts. With a control plane offline, the third replica cannot schedule elsewhere under the strict placement rules.

![CoreDNS and PDB](docs/screenshots/03-coredns.png)

## 6. Validate DNS end to end

```bash
kubectl -n kube-system get svc kube-dns
kubectl -n kube-system get endpointslice -l kubernetes.io/service-name=kube-dns -o wide
kubectl create namespace ha-test --dry-run=client -o yaml | kubectl apply -f -
kubectl -n ha-test run dns-client --image=docker.io/library/busybox:1.36 --restart=Never --command -- sleep 86400
kubectl -n ha-test wait --for=condition=Ready pod/dns-client --timeout=120s
kubectl -n ha-test exec dns-client -- cat /etc/resolv.conf
kubectl -n ha-test exec dns-client -- nslookup kubernetes.default.svc.cluster.local
kubectl -n ha-test exec dns-client -- nslookup google.com
```

If `dns-client` already exists, reuse it or delete and recreate it if expired. Test each live CoreDNS backend using discovered IPs:

```bash
for IP in $(kubectl -n kube-system get pods -l k8s-app=kube-dns -o jsonpath='{.items[*].status.podIP}'); do
  kubectl -n ha-test exec dns-client -- nslookup kubernetes.default.svc.cluster.local "$IP"
done
```

Observed results: DNS Service 10.96.0.10, Kubernetes Service 10.96.0.1, internal/external DNS successful, all three direct backend lookups successful. External DNS answers depend on upstream connectivity.

![DNS validation](docs/screenshots/04-dns.png)

## 7. Verify etcd and Kubernetes leader election

```bash
chmod +x scripts/*.sh
./scripts/etcd.sh member list -w table
./scripts/etcd.sh endpoint status --cluster -w table
./scripts/etcd.sh endpoint health --cluster
kubectl -n kube-system get leases
kubectl -n kube-system get lease kube-scheduler -o jsonpath='{.spec.holderIdentity}{"\n"}'
kubectl -n kube-system get lease kube-controller-manager -o jsonpath='{.spec.holderIdentity}{"\n"}'
```

All three members were healthy in the original lab, with individual proposal health-check times of 4.37, 4.86 and 6.30 ms. Both scheduler and controller-manager leaders initially ran on control-plane1. The etcd leader is independent; identify it from IS LEADER in endpoint status. A three-voter etcd cluster requires two healthy voting members for quorum.

![etcd health](docs/screenshots/05-etcd.png)

![Leader identities](docs/screenshots/06-leaders.png)

## 8. Back up etcd before failure testing

```bash
./scripts/backup-etcd.sh
ls -lh backups/
```

The script saves a snapshot using a single local endpoint, inspects it with etcdutl, copies it out of the node to the local backup directory, restricts permissions, and creates a SHA-256 checksum. It removes the temporary snapshot from the node after copying. Snapshot inspection/checksum are not a restore test. etcd contains cluster objects and Secrets, not application PV contents. Keep backups private and outside Git. A full disaster-recovery exercise requires a separate restore runbook and compatible etcd versions/certificates.

## 9. Control-plane failure exercise

Only proceed when all six nodes are Ready, all three etcd members are healthy and the snapshot is copied out. Stop only one control plane at a time. Open multiple terminals, each using the correct context and project directory.

Terminal A (fresh API requests through Envoy):

```bash
while true; do
  date '+%H:%M:%S'
  if kubectl --context kind-three-tier-ha get --raw='/readyz' --request-timeout=5s >/dev/null 2>&1; then echo 'API OK'; else echo 'API FAILED'; fi
  sleep 2
done
```

Terminal B (DNS queries from worker pod):

```bash
kubectl -n ha-test exec dns-client -- sh -c 'while true; do date; if nslookup kubernetes.default.svc.cluster.local >/dev/null 2>&1; then echo DNS_OK; else echo DNS_FAILED; fi; sleep 2; done'
```

An interrupted kubectl exec stream does not itself establish DNS failure; reconnect and retest.

Terminal C (failure injection):

```bash
podman stop three-tier-ha-control-plane
kubectl get nodes --request-timeout=15s
ETCD_NODE=three-tier-ha-control-plane2 ./scripts/etcd.sh endpoint status --cluster -w table
ETCD_NODE=three-tier-ha-control-plane2 ./scripts/etcd.sh endpoint health
kubectl -n kube-system get lease kube-scheduler kube-controller-manager
kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
```

Cluster-wide status may return an error for the stopped member. Check the surviving third member independently:

```bash
ETCD_NODE=three-tier-ha-control-plane3 ./scripts/etcd.sh endpoint health
```

Prove new API writes and scheduling, not just reads:

```bash
kubectl -n ha-test create configmap failover-test --from-literal=status=success --dry-run=client -o yaml | kubectl apply -f -
kubectl -n ha-test get configmap failover-test
kubectl apply -f applications/ha-test.yaml
kubectl -n ha-test rollout status deployment/nginx --timeout=180s
kubectl -n ha-test get pods -o wide
kubectl -n ha-test exec dns-client -- wget -qO- http://nginx.ha-test.svc.cluster.local
```

If NGINX was deployed previously, scale it to four replicas during failure to force a fresh scheduling event. Expected: two etcd members maintain quorum, scheduler/controller manager elect surviving leaders if their previous leader stopped, and new resources can be created. Brief API/DNS failures may occur during convergence. Record actual outcomes instead of assuming zero downtime.

Recover immediately if unexpected persistent errors occur:

```bash
podman start three-tier-ha-control-plane
kubectl wait --for=condition=Ready node/three-tier-ha-control-plane --timeout=300s
./scripts/etcd.sh endpoint health --cluster
./scripts/etcd.sh endpoint status --cluster -w table
kubectl -n kube-system rollout status deployment/coredns --timeout=300s
kubectl get nodes
kubectl -n kube-system get leases
kubectl -n ha-test scale deployment nginx --replicas=3
```

Confirm all three etcd members and DNS replicas recover before additional failure tests. Leaders need not return to their original node.

## 10. Worker failure exercise (optional next validation)

Run only after full control-plane recovery. Ensure NGINX has ready replicas on multiple workers. Create a separate test client on worker3 so the client survives worker1 shutdown:

```bash
kubectl -n ha-test run worker-ha-client --image=docker.io/library/busybox:1.36 --restart=Never --overrides='{"spec":{"nodeSelector":{"kubernetes.io/hostname":"three-tier-ha-worker3"}}}' --command -- sleep 86400
kubectl -n ha-test wait --for=condition=Ready pod/worker-ha-client --timeout=120s
```

In one terminal:

```bash
kubectl -n ha-test exec worker-ha-client -- sh -c 'while true; do date; if wget -T 3 -qO /dev/null http://nginx.ha-test.svc.cluster.local; then echo HTTP_OK; else echo HTTP_FAILED; fi; sleep 2; done'
```

In another terminal:

```bash
podman stop three-tier-ha-worker
kubectl get nodes -w
# Ctrl-C to stop watch, then:
kubectl -n ha-test get pods -o wide -w
# Ctrl-C to stop watch, then recover:
podman start three-tier-ha-worker
kubectl wait --for=condition=Ready node/three-tier-ha-worker --timeout=300s
kubectl -n ha-test rollout status deployment/nginx --timeout=300s
```

Default node-unreachable eviction commonly takes several minutes. Endpoint convergence may cause transient failures. A PDB only limits voluntary evictions. Soft topology spread allows replacements on surviving workers; it does not enforce exactly one per worker. Restore the node if the exercise fails. Delete the temporary namespace only when finished (`kubectl delete namespace ha-test`), which deletes its test workloads.

## 11. Troubleshooting / incident RCA

Observed incident: all three worker kubelets were restarting; kubeadm timed out at localhost:10248/healthz. Control planes, bootstrap API requests and containerd worked. The root cause was an invalid reserved startup label `node-role.kubernetes.io/worker` passed in kubelet `--node-labels` via the original kind YAML. It was **not** necessary to reinstall Podman, downgrade Kubernetes, disable SELinux, resize again or switch VM providers.

Diagnostic commands (use --retain during creation to preserve failed nodes):

```bash
podman ps -a
podman exec three-tier-ha-worker2 systemctl status kubelet --no-pager -l
podman exec three-tier-ha-worker2 journalctl -u kubelet -n 100 --no-pager
podman exec three-tier-ha-worker2 journalctl -u containerd -n 50 --no-pager
podman stats --no-stream
kind export logs --name three-tier-ha ./troubleshooting
```

Actual error: `failed to validate kubelet flags: unknown 'kubernetes.io' or 'k8s.io' labels specified with --node-labels: [node-role.kubernetes.io/worker]`.

Correction: remove the worker-role label from the startup YAML; keep allowed topology labels; recreate the disposable failed cluster and label workers through kubectl after registration. The corrected deployment produced six Ready nodes. Do not recreate a functioning cluster merely to reproduce the incident.

![Kubelet root cause](docs/screenshots/07-rca.png)

## 12. Save to GitHub

Create an empty GitHub repository named `kubernetes-3tier-ha` (private if desired). Do not initialize it with another README if pushing a fresh local repository. From your project directory:

```bash
git init -b main
git status --short
git add README.md .gitignore infrastructure/ scripts/ applications/ docs/
git diff --cached --stat
git diff --cached --name-only
git commit -m "Build six-node Kubernetes HA lab with Podman"
git remote add origin https://github.com/YOUR_USERNAME/kubernetes-3tier-ha.git
git push -u origin main
```

Replace YOUR_USERNAME with your GitHub account. Authenticate using your configured Git credential helper or GitHub CLI. If the directory already has a repository or origin, inspect `git status` and `git remote -v` before adding or changing anything. Review the staged files carefully; never commit etcd snapshots, kubeconfigs, tokens, private keys or raw sensitive logs. `.gitignore` does not untrack files already committed.

## 13. Results and future phases

Confirmed from lab output: six Ready nodes, CoreDNS one per control plane, PDB minAvailable=2, three DNS endpoints, successful internal/external and individual DNS lookups, three healthy etcd members, scheduler/controller-manager leader identities. The user reported the subsequent procedure worked, but detailed snapshot/failover outputs were not supplied; record measured results locally. The packaged scripts and smoke-test manifest are consolidated versions of the commands, not independently executed against the running environment.

Next: worker failover measurements, verify CNI NetworkPolicy support, CloudNativePG database replication, FastAPI backend, NGINX frontend, ingress/load balancing, TLS, GitOps, metrics/logging and application backup/restore. Default local-path storage does not provide cross-node data replication. Do not assume NetworkPolicy enforcement without testing the installed CNI.

## 14. Next implementation phase (planned, not yet verified)

The three-tier application will use CloudNativePG PostgreSQL (three instances), Python FastAPI and NGINX. Before installation, verify all nodes and storage, inspect the available Helm chart versions and confirm Kubernetes compatibility.

```bash
kubectl get nodes
kubectl get storageclass
helm version
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm search repo cnpg/cloudnative-pg --versions
```

Database operator installation, replication, application deployment and application failover are not claimed as completed.
