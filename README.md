# Three-Tier High Availability Application on Kubernetes | Podman + kind

A production-style learning lab using kind, Podman, three control-plane nodes and three workers. This repository documents the infrastructure foundation, CoreDNS HA, etcd operations, CloudNativePG PostgreSQL replication, FastAPI REST backend, NGINX frontend and Traefik ingress. Internal end-to-end routing is verified; external browser access through HAProxy remains to be confirmed.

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

Observed environment (November 2026): Podman client 5.8.3/server 5.8.11, kind v0.33.0, Kubernetes v1.37.0, containerd 2.3.4, libkrun runtime, rootful Podman, cgroup v2/systemd, crun. Default kindnet CNI and local-path storage. The observed API load balancer was Envoy v1.36.2, not HAProxy. Versions may differ on another installation; the configuration uses the installed kind release's default node image.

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
podman machine set --rootful=true
podman machine start
podman machine list
podman system connection list
podman info --format json | jq '.host | {cgroupVersion,cgroupManager,ociRuntime,security}'
podman machine ssh 'free -h; nproc; df -h /'
```

If no machine exists, initialize one instead with `podman machine init --rootful`, then start it. Use the default rootful connection (check `podman system connection list`). The observed VM provider was libkrun; no provider switch was required. Reserve sufficient resources for the host environment. Do not delete an existing machine just to resize it.



## 3. Set up the project

From the project root:

```bash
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

## 12. Three-tier application architecture

```mermaid
flowchart TD
  B[Browser: orders.local:8888] -. External validation pending .-> H[HAProxy: 8888 to 8080]
  H --> N[Traefik NodePort: 30080]
  C[Internal DNS client] --> T[Traefik Service: 80]
  N --> T
  T --> I[Traefik replicas / Ingress: orders.local]
  I --> F[NGINX frontend Service: 80]
  F --> F1[NGINX replicas x3]
  F1 -->|/api/orders| A[FastAPI Service: 8000]
  A --> A1[FastAPI replicas x3]
  A1 --> D[orders-db-rw: 5432]
  D --> P[PostgreSQL primary]
  P -->|WAL streaming| S1[Standby 1]
  P -->|WAL streaming| S2[Standby 2]
```

Target worker placement: one instance of each application tier per worker, using required hostname anti-affinity. Traefik also targets one replica per worker. Strict anti-affinity prevents a third replica from scheduling on two surviving workers. Service routing and replication are not substitutes for independent physical failure domains.

## 13. Deploy CloudNativePG and PostgreSQL

```bash
kubectl config use-context kind-three-tier-ha
kubectl get nodes
kubectl get storageclass
helm version
helm repo add cnpg https://cloudnative-pg.github.io/charts
helm repo update
helm search repo cnpg/cloudnative-pg --versions
helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system \
  --create-namespace --version 0.29.2 --wait --timeout 5m
kubectl -n cnpg-system get pods -o wide
kubectl explain cluster.spec.postgresql.synchronous
kubectl create namespace orders-app --dry-run=client -o yaml | kubectl apply -f -
kubectl apply --dry-run=server -f applications/database/postgres-cluster.yaml
kubectl apply -f applications/database/postgres-cluster.yaml
kubectl -n orders-app wait --for=condition=Ready cluster/orders-db --timeout=600s
kubectl -n orders-app get cluster,pods,pvc,svc -o wide
```

The chart version above was the proposed installation pin; the deployed CNPG chart version was not captured. Confirm with `helm list -n cnpg-system`. Verify compatibility before reproducing the lab.

Database manifest design (`applications/database/postgres-cluster.yaml`):

```yaml
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
  name: orders-db
  namespace: orders-app
spec:
  instances: 3
  enableSuperuserAccess: false
  bootstrap:
    initdb:
      database: orders
      owner: orders_user
  storage:
    storageClass: standard
    size: 5Gi
  affinity:
    enablePodAntiAffinity: true
    podAntiAffinityType: required
    topologyKey: kubernetes.io/hostname
    nodeSelector:
      node-role.kubernetes.io/worker: ""
  resources:
    requests: {cpu: 250m, memory: 256Mi}
    limits: {cpu: "1", memory: 1Gi}
  postgresql:
    parameters:
      max_connections: "100"
      shared_buffers: "128MB"
      log_min_duration_statement: "1000"
    synchronous:
      method: any
      number: 1
      dataDurability: required
```

The intended configuration requires one synchronous standby acknowledgement; verify live settings rather than assuming the manifest matches the installed cluster. If both standbys fail, writes can block. Local-path PVCs are node-bound; PostgreSQL provides database-level replication, not shared storage HA.

| Service | Function |
|---|---|
| orders-db-rw | Current primary, read/write |
| orders-db-ro | Standbys, read-only |
| orders-db-r | Any available instance |

```bash
PRIMARY=$(kubectl -n orders-app get cluster orders-db -o jsonpath='{.status.currentPrimary}')
kubectl -n orders-app exec "$PRIMARY" -c postgres -- psql -U postgres -d postgres -c 'SELECT application_name,state,sync_state FROM pg_stat_replication;'
kubectl -n orders-app exec "$PRIMARY" -c postgres -- psql -U postgres -c 'SHOW synchronous_standby_names;'
```

### Schema and test data

```bash
kubectl -n orders-app exec -i "$PRIMARY" -c postgres -- psql -U postgres -d orders -v ON_ERROR_STOP=1 <<'SQL'
SET ROLE orders_user;
CREATE TABLE IF NOT EXISTS orders (
 id BIGSERIAL PRIMARY KEY,
 customer_name VARCHAR(100) NOT NULL,
 product_name VARCHAR(100) NOT NULL,
 quantity INTEGER NOT NULL CHECK (quantity > 0),
 price NUMERIC(10,2) NOT NULL CHECK (price >= 0),
 status VARCHAR(20) DEFAULT 'PENDING',
 created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);
SQL
```

Seed a fresh database once only; rerunning the original insert created duplicate sample rows in this lab. Existing records are intentionally preserved.

```sql
INSERT INTO orders (customer_name,product_name,quantity,price) VALUES
('Customer A','Kubernetes Training',1,4999),
('Customer B','Cloud Infrastructure',2,2999),
('Customer C','Python Course',1,1999);
```

```bash
for POD in orders-db-1 orders-db-2 orders-db-3; do
  echo "=== $POD ==="
  kubectl -n orders-app exec "$POD" -c postgres -- psql -U postgres -d orders -c 'SELECT pg_is_in_recovery(), COUNT(*) FROM orders;'
done
```

**Observed:** orders-db-2 primary (false), orders-db-1 and orders-db-3 standbys (true), seven rows on each. A previous failover test record (ID 34) was present. This confirms matching row counts at observation time; exact failover RTO, RPO and synchronous state were not captured. The sequence gap is consistent with sequence caching/WAL behavior but does not independently prove failover.

![Database replication](docs/screenshots/08-postgres.png)

## 14. FastAPI backend

Files: `applications/backend/{main.py,requirements.txt,Containerfile,deployment.yaml,service.yaml,pdb.yaml}`. The existing repository contains these files; this guide does not overwrite them.

The backend uses parameterized psycopg SQL, Pydantic validation, separate liveness and readiness endpoints, a non-root container user and database credentials injected from Secret `orders-db-app` (username/password keys). DB_HOST=orders-db-rw, DB_PORT=5432, DB_NAME=orders. The initial design opens a database connection per request, without pooling or application authentication.

| Method | Path | Purpose |
|---|---|---|
| GET | / | Pod hostname and application information |
| GET | /healthz | Process liveness |
| GET | /readyz | Database query readiness |
| GET | /api/orders | List orders |
| GET | /api/orders/{id} | Retrieve order |
| POST | /api/orders | Create order |
| PATCH | /api/orders/{id} | Update status |
| DELETE | /api/orders/{id} | Delete order |
| GET | /docs | OpenAPI UI |

Baseline dependencies: fastapi 0.115.12, uvicorn 0.34.2, psycopg[binary] 3.2.9. These are historical pins, not current security recommendations. Containerfile uses python:3.12-slim and UID/GID 10001. Deployment targets three worker replicas, rolling update maxSurge=0/maxUnavailable=1, PDB minAvailable=2, CPU requests 100m and memory 128Mi per pod. Service is ClusterIP port 8000. Image is `localhost/orders-backend:1.0.0` with imagePullPolicy Never for the preloaded lab image.

```bash
cd applications/backend
podman build -t localhost/orders-backend:1.0.0 -f Containerfile .
```

### Incident: container build filesystem access failure

Observed error: `faccessat <project>/applications/backend: connection refused`. All six Kubernetes nodes and three database pods remained healthy. Native files were readable on the host but the same directory was inaccessible inside the container runtime VM. Underlying shared filesystem failure mechanism was not established. No cluster recreation or restart was needed for the proposed workaround.

```bash
podman machine ssh "ls -ld '$PWD'"
podman machine ssh 'mkdir -p ~/orders-backend-build'
tar -czf - Containerfile main.py requirements.txt | podman machine ssh 'tar -xzf - -C ~/orders-backend-build'
podman machine ssh 'cd ~/orders-backend-build && sudo podman build -t localhost/orders-backend:1.0.0 -f Containerfile .'
podman machine ssh 'sudo podman save --format docker-archive -o /var/tmp/orders-backend-1.0.0.tar localhost/orders-backend:1.0.0'
podman machine ssh 'for NODE in three-tier-ha-worker three-tier-ha-worker2 three-tier-ha-worker3; do
  sudo podman exec -i "$NODE" ctr --namespace k8s.io images import - < /var/tmp/orders-backend-1.0.0.tar || exit 1
done'
for NODE in three-tier-ha-worker three-tier-ha-worker2 three-tier-ha-worker3; do
  podman exec "$NODE" crictl images | grep orders-backend
done
kubectl -n orders-app get secret orders-db-app
kubectl apply --dry-run=server -f deployment.yaml -f service.yaml -f pdb.yaml
kubectl apply -f deployment.yaml -f service.yaml -f pdb.yaml
kubectl -n orders-app rollout status deployment/orders-backend --timeout=300s
kubectl -n orders-app get pods -o wide
```

Alternative for a healthy shared filesystem: `podman save --format docker-archive -o /tmp/orders-backend.tar localhost/orders-backend:1.0.0`, then `kind load image-archive /tmp/orders-backend.tar --name three-tier-ha` with `KIND_EXPERIMENTAL_PROVIDER=podman`.

### API validation (initial temporary port-forward)

```bash
kubectl -n orders-app port-forward svc/orders-backend 8000:8000
# In a separate terminal:
curl -fsS http://localhost:8000/healthz
curl -fsS http://localhost:8000/readyz
curl -fsS http://localhost:8000/api/orders | jq
```

Observed: healthy, ready, seven database records. This confirms backend connectivity; exact image build and import logs were not supplied. Three backend replicas are the desired state; verify `kubectl -n orders-app get deployment orders-backend` and EndpointSlices for live counts.

![Backend API](docs/screenshots/09-backend.png)

## 15. NGINX frontend and Kustomize

Files in `applications/frontend/`: index.html, nginx.conf, deployment.yaml, service.yaml, pdb.yaml, kustomization.yaml. The browser uses same-origin `/api/orders` calls. NGINX proxies `/api/` to `http://orders-backend.orders-app.svc.cluster.local:8000` without stripping the prefix. The frontend supports listing, creating, updating and deleting orders. No external JavaScript dependencies are required.

Kustomize generates hashed ConfigMaps from HTML and NGINX configuration; they are mounted read-only. The deployment uses `nginxinc/nginx-unprivileged:stable-alpine`, port 8080, three replicas, required hostname anti-affinity and a PDB of two. Service maps port 80 to the named HTTP container port. Pin the image by tested version/digest before production use.

```bash
# From repository root
kubectl kustomize applications/frontend
kubectl apply -k applications/frontend --dry-run=server
kubectl apply -k applications/frontend
kubectl -n orders-app rollout status deployment/orders-frontend --timeout=300s
kubectl -n orders-app get pods,svc,pdb -o wide
```

Observed: `deployment "orders-frontend" successfully rolled out`. Initial local port 8080 was occupied; using 8081 avoided the conflict. To test temporarily:

```bash
kubectl -n orders-app port-forward svc/orders-frontend 8081:80
# Browser: http://localhost:8081
# In another terminal:
curl -fsS http://localhost:8081/api/orders | jq
```

Port-forward selects a pod and is not a permanent ingress solution or a valid service load-balancing test. The latest API output contains updated order statuses (three completed, two cancelled, one pending and one processing). The output confirms status changes in the database, not the specific client that made those changes.

## 16. Traefik ingress controller (Helm)

```bash
mkdir -p infrastructure/ingress
helm repo add traefik https://traefik.github.io/charts
helm repo update
helm search repo traefik/traefik --versions | head -10
helm show values traefik/traefik --version 43.0.0 > /tmp/traefik-default-values.yaml
```

### Incident: chart schema mismatch

Chart 43.0.0 rejected top-level `logs` and `service.type`. The corrected structure uses `service.spec.type`, `log` and `accessLog`. Installation succeeded with Traefik v3.8.0 after correction. Pin the chart and render before installation.

Reference `infrastructure/ingress/traefik-values.yaml`:

```yaml
deployment:
  enabled: true
  kind: Deployment
  replicas: 3
ingressClass:
  enabled: true
  isDefaultClass: false
  name: traefik
providers:
  kubernetesIngress:
    enabled: true
    ingressClass: traefik
  kubernetesCRD:
    enabled: true
service:
  enabled: true
  spec:
    type: NodePort
    externalTrafficPolicy: Cluster
ports:
  web:
    port: 8000
    exposedPort: 80
    nodePort: 30080
    expose: {default: true}
  websecure:
    port: 8443
    exposedPort: 443
    nodePort: 30443
    expose: {default: true}
nodeSelector:
  node-role.kubernetes.io/worker: ""
affinity:
  podAntiAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      - labelSelector:
          matchLabels:
            app.kubernetes.io/name: traefik
        topologyKey: kubernetes.io/hostname
updateStrategy:
  type: RollingUpdate
  rollingUpdate: {maxUnavailable: 1, maxSurge: 0}
podDisruptionBudget:
  enabled: true
  minAvailable: 2
resources:
  requests: {cpu: 100m, memory: 128Mi}
  limits: {cpu: 500m, memory: 256Mi}
ingressRoute:
  dashboard:
    enabled: false
log:
  level: INFO
accessLog:
  enabled: true
```

```bash
helm template traefik traefik/traefik --version 43.0.0 -n traefik-system -f infrastructure/ingress/traefik-values.yaml > /tmp/traefik-rendered.yaml
helm upgrade --install traefik traefik/traefik --version 43.0.0 -n traefik-system --create-namespace -f infrastructure/ingress/traefik-values.yaml --wait --timeout 5m
kubectl -n traefik-system get pods,svc,pdb -o wide
kubectl get ingressclass
```

`infrastructure/ingress/orders-ingress.yaml`:

```yaml
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: orders-ingress
  namespace: orders-app
  annotations:
    traefik.ingress.kubernetes.io/router.entrypoints: web
spec:
  ingressClassName: traefik
  rules:
    - host: orders.local
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: orders-frontend
                port:
                  number: 80
```

```bash
kubectl apply --dry-run=server -f infrastructure/ingress/orders-ingress.yaml
kubectl apply -f infrastructure/ingress/orders-ingress.yaml
kubectl -n orders-app get ingress
kubectl -n ha-test exec dns-client -- wget -qO- --header='Host: orders.local' http://traefik.traefik-system.svc.cluster.local/api/orders
```

Observed: ingress created, host orders.local, seven JSON records returned through Traefik → NGINX → FastAPI → PostgreSQL. Service ClusterIP 10.96.24.120, NodePorts 30080 and 30443; ingress ADDRESS blank, consistent with the NodePort design. HTTPS is not configured simply because the secure port exists.

![Traefik ingress verification](docs/screenshots/10-ingress.png)

## 17. External access without port-forward (pending validation)

The existing cluster does not publish application NodePorts to the host. A separate HAProxy container on the verified `kind` bridge network provides a loopback-only published port. No existing cluster recreation is necessary. HAProxy itself is a single point of failure. Use dynamic worker IP discovery and rerender the config if addresses change.

From `infrastructure/ingress/`:

```bash
WORKER1=$(kubectl get node three-tier-ha-worker -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
WORKER2=$(kubectl get node three-tier-ha-worker2 -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
WORKER3=$(kubectl get node three-tier-ha-worker3 -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
cat > haproxy.cfg <<CFG
global
    log stdout format raw local0
    maxconn 4096
defaults
    log global
    mode tcp
    option tcplog
    timeout connect 5s
    timeout client 60s
    timeout server 60s
frontend ingress_http
    bind *:8080
    default_backend traefik_http
backend traefik_http
    balance roundrobin
    option tcp-check
    server worker1 ${WORKER1}:30080 check inter 2s fall 3 rise 2
    server worker2 ${WORKER2}:30080 check inter 2s fall 3 rise 2
    server worker3 ${WORKER3}:30080 check inter 2s fall 3 rise 2
CFG
podman machine ssh 'mkdir -p ~/orders-ingress'
cat haproxy.cfg | podman machine ssh 'cat > ~/orders-ingress/haproxy.cfg'
podman machine ssh 'sudo podman run -d --name orders-ingress-lb --network kind --restart=unless-stopped -p 127.0.0.1:8888:8080 -v "$HOME/orders-ingress/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro,Z" docker.io/library/haproxy:3.0-alpine'
```

If the container exists already, inspect it instead of running a duplicate. Validate the host-side listener and hostname independently:

```bash
podman ps -a --filter name=orders-ingress-lb
podman port orders-ingress-lb
podman logs --tail=30 orders-ingress-lb
curl -v --connect-timeout 5 -H 'Host: orders.local' http://127.0.0.1:8888/healthz
# Add hostname only if missing; do not overwrite existing hosts entries.
grep -w orders.local /etc/hosts || printf '\n127.0.0.1 orders.local\n' | sudo tee -a /etc/hosts
curl -fsS --resolve orders.local:8888:127.0.0.1 http://orders.local:8888/api/orders | jq
curl -fsS http://orders.local:8888/api/orders | jq
```

Expected GUI: **http://orders.local:8888/**. Last supplied output showed the hosts file lacked the required entry and a silent curl returned no data. A correction was provided, but HAProxy container state and successful external response have not yet been supplied. The internal Ingress test is confirmed; external access is not. Keep the endpoint local because authentication and TLS are pending. For new labs a non-mDNS hostname such as `orders.test` can avoid `.local` resolution ambiguity; changing it requires updating both Ingress and client resolution.

## 18. Validation and future work

| Test | Evidence status |
|---|---|
| Six-node cluster | Verified: all Ready |
| CoreDNS HA and internal/external DNS | Verified |
| etcd health | Verified: three healthy members |
| etcd snapshot and control plane failover | Procedure reported working; detailed output not captured |
| PostgreSQL cluster | Verified: three Running instances |
| Replicated rows | Verified: seven on each instance |
| Database primary failover | Prior test record and current primary observed; timing and exact event sequence not captured |
| FastAPI health/readiness and GET | Verified |
| NGINX rollout | Verified |
| Traefik install and internal host routing | Verified |
| External HAProxy endpoint | Pending |
| Full CRUD, backend and ingress load distribution | Partial / pending detailed tests |
| Measured end-to-end failure tests | Pending |
| TLS, authentication, enforced NetworkPolicy | Pending |
| Metrics, logs, GitOps and disaster recovery | Pending |

Next: verify browser access; capture actual GUI screenshot; test service endpoint distribution; simulate single ingress/backend replica loss, then a single worker outage only after checking database quorum and backups. Measure HTTP success/failure and recovery times. Restore healthy nodes before additional exercises. For database backups use a dedicated PostgreSQL backup/restore solution; etcd snapshots alone do not protect database files. Consider MetalLB, TLS via cert-manager, authentication, verified CNI policy support, Prometheus/Grafana, centralized logs and Argo CD. Use a registry and immutable image versions for GitOps rather than manual image preload.

## 19. Repository structure and Git workflow

```text
applications/
  backend/        # FastAPI, Containerfile, Deployment, Service, PDB
  database/       # CloudNativePG Cluster
  frontend/       # NGINX, HTML, Kustomize, Deployment, Service, PDB
  ha-test.yaml
infrastructure/
  kind-ha.yaml
  coredns-patch.yaml
  coredns-pdb.yaml
  ingress/        # Traefik values, Ingress, HAProxy config
scripts/          # etcd health and backup
  etcd.sh
  backup-etcd.sh
docs/screenshots/ # sanitized terminal evidence
gitops/           # reserved for later phases
tests/            # reserved for future automated tests
README.md
```

For the already initialized repository, do not add the remote again or force push. Review and commit the intended files:

```bash
git status --short
git remote -v
git add README.md docs/screenshots/ applications/backend/ applications/database/ applications/frontend/ infrastructure/ingress/
git diff --cached --stat
git diff --cached --name-only
git commit -m "Document three-tier Kubernetes HA application and Traefik ingress"
git push origin main
```

Exclude credentials, Secret exports, kubeconfigs, image archives, backups, raw private logs and temporary Helm values backups. Do not stage `*.bak` files; remove them from the staging area if needed. Existing files should be reviewed before committing. This documentation update is not a source-code replacement and has not been executed against the live cluster.
