#!/usr/bin/env bash
# SRE lab on macOS (Apple Silicon): Multipass VMs -> k3s -> observability + chaos.
# Usage: ./lab.sh <command>   (run ./lab.sh help)
set -euo pipefail
cd "$(dirname "$0")"

# ---- Sizing (tuned for a 16 GB M2; override via env) ------------------------
NODES=(cp1 w1 w2)
IMAGE="${IMAGE:-24.04}"
CPUS="${CPUS:-2}"
CP_MEM="${CP_MEM:-4G}"            # 3G was too tight: k3s (sqlite) crashed under load with the GPU layer
W_MEM="${W_MEM:-3584M}"
DISK="${DISK:-20G}"
K3S_VERSION="${K3S_VERSION:-}"          # empty = k3s stable channel

KCFG="$PWD/kubeconfig"
PW_FILE="$PWD/.grafana-password"
export KUBECONFIG="$KCFG"

log()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null || die "missing '$1' - run: ./lab.sh prereqs"; }
ip_of(){ multipass info "$1" | awk '/IPv4/{print $2; exit}'; }
domain(){ echo "$(ip_of cp1).nip.io"; }
render(){ sed "s/__DOMAIN__/$(domain)/g" "$1"; }

# Retry until the VM answers over ssh and cloud-init has finished (up to ~10 min).
wait_vm() {
  local n="$1" i
  for i in $(seq 1 60); do
    # Poll (no --wait): `cloud-init status --wait` over multipass exec can hang indefinitely.
    if multipass exec "$n" -- cloud-init status </dev/null 2>/dev/null | grep -q 'status: done'; then
      echo "$n ready"; return 0
    fi
    sleep 10
  done
  die "$n did not become ready; try: multipass restart $n"
}

prereqs() {
  log "Installing tools with Homebrew"
  brew install --cask multipass
  brew install kubectl helm k9s k6 kubeseal
}

vms() {
  need multipass
  for n in "${NODES[@]}"; do
    if multipass info "$n" >/dev/null 2>&1; then echo "$n already exists"; continue; fi
    mem="$W_MEM"; [[ $n == cp1 ]] && mem="$CP_MEM"
    log "Launching $n ($CPUS vCPU, $mem RAM, $DISK disk)"
    # Long timeout: first boots on a laptop can exceed multipass's 5-minute default.
    if ! multipass launch "$IMAGE" --name "$n" --cpus "$CPUS" --memory "$mem" --disk "$DISK" --timeout 900; then
      multipass info "$n" >/dev/null 2>&1 || die "launch of $n failed and no VM was created"
      echo "launch reported a timeout; waiting for $n to finish booting..."
    fi
    wait_vm "$n"
  done
  multipass list
}

cluster() {
  need multipass; need kubectl
  local cp_ip ver="" token
  cp_ip="$(ip_of cp1)"
  [[ -n $K3S_VERSION ]] && ver="INSTALL_K3S_VERSION=$K3S_VERSION"

  log "Installing k3s server on cp1 ($cp_ip)"
  multipass exec cp1 -- bash -c "curl -sfL https://get.k3s.io | $ver sh -s - server \
      --write-kubeconfig-mode 600 --tls-san $cp_ip"

  token="$(multipass exec cp1 -- sudo cat /var/lib/rancher/k3s/server/node-token)"
  for n in "${NODES[@]:1}"; do
    log "Joining $n"
    multipass exec "$n" -- bash -c "curl -sfL https://get.k3s.io | $ver \
      K3S_URL=https://$cp_ip:6443 K3S_TOKEN=$token sh -"
  done

  log "Writing kubeconfig to $KCFG"
  multipass exec cp1 -- sudo cat /etc/rancher/k3s/k3s.yaml \
    | sed "s/127.0.0.1/$cp_ip/; s/: default$/: sre-lab/" > "$KCFG"
  chmod 600 "$KCFG"

  kubectl wait --for=condition=Ready nodes --all --timeout=300s
  for n in "${NODES[@]:1}"; do kubectl label node "$n" node-role.kubernetes.io/worker=worker --overwrite; done
  kubectl get nodes -o wide
}

repos() {
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null
  helm repo add grafana     https://grafana.github.io/helm-charts      >/dev/null
  helm repo add chaos-mesh  https://charts.chaos-mesh.org              >/dev/null
  helm repo add sloth       https://slok.github.io/sloth               >/dev/null
  helm repo add podinfo     https://stefanprodan.github.io/podinfo     >/dev/null
  helm repo update >/dev/null
}

install_mon() {
  log "kube-prometheus-stack (Prometheus, Alertmanager, Grafana)"
  render values/kube-prometheus-stack.yaml | helm upgrade --install mon \
    prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \
    -f - --set grafana.adminPassword="$(cat "$PW_FILE")" --wait --timeout 15m
}

platform() {
  need helm; need kubectl; repos
  [[ -f $PW_FILE ]] || { openssl rand -base64 18 > "$PW_FILE"; chmod 600 "$PW_FILE"; }

  install_mon

  log "Loki (logs)"
  helm upgrade --install loki grafana/loki -n monitoring \
    -f values/loki.yaml --wait --timeout 10m

  log "Alloy (log shipper -> Loki)"
  helm upgrade --install alloy grafana/alloy -n monitoring \
    -f values/alloy.yaml --wait --timeout 5m

  log "Sloth (SLO -> Prometheus rules generator)"
  helm upgrade --install sloth sloth/sloth -n monitoring --wait --timeout 5m

  log "Chaos Mesh"
  render values/chaos-mesh.yaml | helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
    -n chaos-mesh --create-namespace -f - --wait --timeout 10m

  status
}

apps() {
  need helm; repos
  log "podinfo demo app"
  render values/podinfo.yaml | helm upgrade --install podinfo podinfo/podinfo \
    -n demo --create-namespace -f - --wait
  kubectl apply -f slo/podinfo-slo.yaml
  kubectl apply -f dashboards/
  status
}

status() {
  local d s=http; d="$(domain)"
  kubectl get nodes
  # https once ./lab.sh tls has installed the trusted wildcard cert (and it still matches cp1's current IP)
  kubectl -n kube-system get secret lab-wildcard-tls >/dev/null 2>&1 && [[ -f .tls/domain && "$(cat .tls/domain)" == "$d" ]] && s=https
  cat <<EOF

  Grafana       $s://grafana.$d        (user: admin, password in .grafana-password)
  Prometheus    $s://prometheus.$d
  Alertmanager  $s://alertmanager.$d
  Chaos Mesh    $s://chaos.$d
  podinfo       $s://podinfo.$d

  export KUBECONFIG=$KCFG
EOF
  [[ $s == https ]] || echo "  (HTTPS with a trusted certificate: ./lab.sh tls)"
}

# ---- HTTPS: one trusted wildcard certificate as Traefik's default certificate --------------------------------
# k3s' Traefik already serves every Ingress on :443, but with its self-signed "TRAEFIK DEFAULT CERT".
# mkcert (a local CA trusted by macOS / browsers) signs *.<cp1-ip>.nip.io; the CA's private key stays on the Mac.
# Rerun after cp1's IP changes (the hostnames change with it).
tls() {
  need mkcert; cluster_up || die "cluster not reachable; run: ./lab.sh start"
  [[ -f "$(mkcert -CAROOT)/rootCA.pem" ]] || die "run 'mkcert -install' once first (adds mkcert's local CA to the macOS trust store; asks for your password)"
  local d dir="$PWD/.tls"; d="$(domain)"
  mkdir -p "$dir"; chmod 700 "$dir"
  log "Wildcard certificate for *.$d"
  mkcert -cert-file "$dir/tls.crt" -key-file "$dir/tls.key" "*.$d" "$d"
  echo "$d" > "$dir/domain"
  kubectl -n kube-system create secret tls lab-wildcard-tls --cert="$dir/tls.crt" --key="$dir/tls.key" \
    --dry-run=client -o yaml | kubectl apply -f -
  kubectl apply -f - <<EOF
apiVersion: traefik.io/v1alpha1
kind: TLSStore
metadata:
  name: default            # Traefik's default certificate for every HTTPS route without its own
  namespace: kube-system
spec:
  defaultCertificate:
    secretName: lab-wildcard-tls
EOF
  log "Checking HTTPS (Traefik reloads the certificate in a few seconds)"
  local n ok; sleep 5
  for n in grafana prometheus alertmanager chaos podinfo; do
    ok="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "https://$n.$d/")" || ok="TLS error"
    printf '  https://%-28s %s\n' "$n.$d" "$ok"
  done
  echo "Safari/Chrome trust it now; restart Firefox once. Expires: $(openssl x509 -enddate -noout -in "$dir/tls.crt" | cut -d= -f2)"
}

load()  { need k6; k6 run -e BASE_URL="http://podinfo.$(domain)" load/podinfo.js; }

chaos() {
  local exp="${1:-}"
  [[ -n $exp ]] || { echo "experiments:"; ls chaos/ | sed 's/\.yaml$//;s/^/  /'; exit 0; }
  kubectl apply -f "chaos/$exp.yaml"
  echo "Running. Stop early with: kubectl delete -f chaos/$exp.yaml"
}

stop()  { multipass stop "${NODES[@]}"; }
start() {
  multipass start "${NODES[@]}"; kubectl wait --for=condition=Ready nodes -l '!type' --timeout=300s
  kubectl -n kube-system get deploy kwok-controller >/dev/null 2>&1 && kwok_kubelet_sync || true   # KWOK's pod IP may have changed
}

snapshot() {
  local name="${1:-snap-$(date +%Y%m%d-%H%M)}"
  log "Snapshotting as '$name' (VMs must stop briefly)"
  multipass stop "${NODES[@]}"
  for n in "${NODES[@]}"; do multipass snapshot "$n" --name "$name"; done
  start
}

restore() {
  local name="${1:?usage: ./lab.sh restore <snapshot-name>  (see: multipass list --snapshots)}"
  multipass stop "${NODES[@]}"
  for n in "${NODES[@]}"; do multipass restore "$n.$name" --destructive; done
  start
}

down() {
  read -r -p "Delete VMs ${NODES[*]} permanently? [y/N] " a
  [[ $a == y || $a == Y ]] || exit 0
  multipass delete --purge "${NODES[@]}"
  rm -f "$KCFG"
}

all() { vms; cluster; platform; apps; snapshot baseline; }

# ---- OpenStack all-in-one (Kolla-Ansible) in its own VM ----------------------
# Needs ~10 GB RAM: stop the k3s lab first (./lab.sh stop).
OS_VM="${OS_VM:-os-aio}"
OS_CPUS="${OS_CPUS:-4}"
OS_MEM="${OS_MEM:-10G}"
OS_DISK="${OS_DISK:-60G}"

os_push() {
  multipass transfer openstack/aio.sh openstack/globals.yml.tpl "$OS_VM:/home/ubuntu/"
  multipass exec "$OS_VM" -- chmod +x /home/ubuntu/aio.sh
}
os_run() { multipass exec "$OS_VM" -- /home/ubuntu/aio.sh "$@"; }

openstack() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    up)
      need multipass
      if multipass list --format csv | awk -F, 'NR>1 && $2=="Running"' | grep -qE '^(cp1|w1|w2),'; then
        die "k3s VMs are running; free the RAM first with: ./lab.sh stop"
      fi
      if ! multipass info "$OS_VM" >/dev/null 2>&1; then
        log "Launching $OS_VM ($OS_CPUS vCPU, $OS_MEM RAM, $OS_DISK disk)"
        multipass launch "$IMAGE" --name "$OS_VM" --cpus "$OS_CPUS" --memory "$OS_MEM" --disk "$OS_DISK" --timeout 900 \
          || multipass info "$OS_VM" >/dev/null 2>&1 || die "launch of $OS_VM failed"
      fi
      wait_vm "$OS_VM"
      os_push
      os_run prep install config ;;
    deploy) os_push; os_run config deploy init ;;
    init)   os_run init ;;
    status) os_run status
            echo; echo "  Horizon  http://$(ip_of "$OS_VM")   (user: admin, password: ./lab.sh openstack password)" ;;
    password) multipass exec "$OS_VM" -- awk '/^keystone_admin_password:/{print $2}' /etc/kolla/passwords.yml ;;
    shell)  multipass shell "$OS_VM" ;;
    stop)   multipass stop "$OS_VM" ;;
    start)  multipass start "$OS_VM" ;;
    snapshot) local name="${1:-os-$(date +%Y%m%d-%H%M)}"
              multipass stop "$OS_VM"; multipass snapshot "$OS_VM" --name "$name"; multipass start "$OS_VM" ;;
    down)   read -r -p "Delete VM $OS_VM permanently? [y/N] " a
            [[ $a == y || $a == Y ]] && multipass delete --purge "$OS_VM" ;;
    *) cat <<'EOF'
./lab.sh openstack up         create os-aio VM, prep network, install Kolla-Ansible
./lab.sh openstack deploy     bootstrap, prechecks, pull, deploy, post-deploy, demo resources
./lab.sh openstack init       (re)create demo network, image, flavor and test-vm
./lab.sh openstack status     services, agents, servers, containers, Horizon URL
./lab.sh openstack password   print the Horizon/Keystone admin password
./lab.sh openstack shell | stop | start | snapshot [name] | down
EOF
  esac
}

# ---- Simulated H100 fleet: KWOK fake nodes + GPU/InfiniBand fault injection -----
# 8 fake nodes (h100-01..08, 8 GPUs + 8 NDR HCAs each) cost a few MB: KWOK fakes the kubelet, gpusim fakes
# dcgm-exporter / IB counters and the node-side tools (nvidia-smi, dmesg, ibstat, ...). See gpu/README.md.
KWOK_VERSION="${KWOK_VERSION:-v0.8.0}"
export GPUSIM_STATE="$PWD/gpu/state.json"
gpusim() { python3 gpu/gpusim.py "$@"; }
cluster_up() { [[ -f $KCFG ]] && kubectl --request-timeout=5s get --raw /readyz >/dev/null 2>&1; }
gpu_ready() { cluster_up && kubectl get ns gpu-sim >/dev/null 2>&1; }

# KWOK (fake kubelets) is shared by the GPU and Ceph layers.
kwok_up() {
  log "KWOK $KWOK_VERSION (fake kubelets)"
  kubectl apply -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/kwok.yaml"
  kubectl apply -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/stage-fast.yaml"
  kubectl apply -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/metrics-usage.yaml"
  kwok_kubelet
}

# KWOK plays the kubelet for every fake node, so metrics-server and the API server (kubectl logs/exec) connect to it
# like to a kubelet. Out of the box that fails: its certificate is a placeholder (Acme Co, 127.0.0.1 only) and fake
# nodes keep the pod IP KWOK had when they were created, which is gone after a KWOK restart.
#  - KWOK runs on the workers, off cp1 (cp1 under pressure used to stall every fake node's lease at once)
#  - its serving certificate comes from the cluster CA (CSR API, signer kubernetes.io/kubelet-serving), valid for
#    every pod IP the workers can hand out, so a restart doesn't invalidate it
#  - kwok_kubelet_sync points every fake node at KWOK's current pod IP (run by start, gpu/ceph sync and here)
kwok_kubelet() {
  local d; d="$(mktemp -d)"; chmod 700 "$d"
  local cidrs; cidrs="$(kubectl get nodes -l node-role.kubernetes.io/worker -o jsonpath='{.items[*].spec.podCIDR}')"
  [[ -n $cidrs ]] || die "no worker podCIDRs found"
  if ! kubectl -n kube-system get secret kwok-kubelet-tls -o jsonpath='{.metadata.annotations.lab/cidrs}' 2>/dev/null | grep -qx "$cidrs"; then
    log "KWOK serving certificate from the cluster CA (pod IPs of: $cidrs)"
    local san; san="$(python3 -c 'import ipaddress,sys; print(",".join("IP:%s" % h for c in sys.argv[1:] for h in ipaddress.ip_network(c).hosts()))' $cidrs)"
    openssl ecparam -name prime256v1 -genkey -noout -out "$d/tls.key" 2>/dev/null
    openssl req -new -key "$d/tls.key" -subj "/O=system:nodes/CN=system:node:kwok-controller" \
      -addext "subjectAltName=$san" -out "$d/tls.csr"
    kubectl delete csr kwok-controller-serving --ignore-not-found >/dev/null
    kubectl apply -f - >/dev/null <<EOF
apiVersion: certificates.k8s.io/v1
kind: CertificateSigningRequest
metadata: { name: kwok-controller-serving }
spec:
  request: $(base64 < "$d/tls.csr" | tr -d '\n')
  signerName: kubernetes.io/kubelet-serving
  usages: [digital signature, server auth]
EOF
    kubectl certificate approve kwok-controller-serving >/dev/null
    local i; for i in $(seq 1 20); do
      kubectl get csr kwok-controller-serving -o jsonpath='{.status.certificate}' | base64 -d > "$d/tls.crt" 2>/dev/null
      [[ -s "$d/tls.crt" ]] && break; sleep 1
    done
    [[ -s "$d/tls.crt" ]] || die "the CSR was approved but not signed"
    kubectl -n kube-system create secret tls kwok-kubelet-tls --cert="$d/tls.crt" --key="$d/tls.key" --dry-run=client -o yaml \
      | kubectl annotate --local -f - lab/cidrs="$cidrs" -o yaml | kubectl apply -f - >/dev/null
  fi
  rm -rf "$d"
  # strategic merge: idempotent (volumes and mounts merge by name), and a no-op when nothing changed
  kubectl -n kube-system patch deploy kwok-controller --type=strategic -p '{"spec":{
    "strategy":{"type":"Recreate","rollingUpdate":null},
    "template":{"spec":{"hostNetwork":null,"nodeSelector":{"node-role.kubernetes.io/worker":"worker"},
      "containers":[{"name":"kwok-controller",
        "args":["--config=/root/.kwok/kwok.yaml","--node-ip=$(POD_IP)","--tls-cert-file=/etc/kwok-tls/tls.crt","--tls-private-key-file=/etc/kwok-tls/tls.key"],
        "volumeMounts":[{"name":"kwok-tls","mountPath":"/etc/kwok-tls","readOnly":true}]}],
      "volumes":[{"name":"kwok-tls","secret":{"secretName":"kwok-kubelet-tls"}}]}}}}' >/dev/null
  kubectl -n kube-system rollout status deploy/kwok-controller --timeout=180s >/dev/null
  kwok_kubelet_sync
}

kwok_kubelet_sync() {   # every fake node: InternalIP = KWOK's pod IP now, plus where metrics-server finds its usage
  local ip n cur path
  ip="$(kubectl -n kube-system get pods -l app=kwok-controller --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].status.podIP}' 2>/dev/null)" || return 0
  [[ -n $ip ]] || return 0
  kubectl get nodes -l type=kwok -o jsonpath='{range .items[*]}{.metadata.name} {.status.addresses[?(@.type=="InternalIP")].address} {.metadata.annotations.metrics\.k8s\.io/resource-metrics-path}{"\n"}{end}' \
  | while read -r n cur path; do
      [[ $cur == "$ip" ]] || kubectl patch node "$n" --subresource=status --type=merge \
        -p "{\"status\":{\"addresses\":[{\"type\":\"InternalIP\",\"address\":\"$ip\"},{\"type\":\"Hostname\",\"address\":\"$n\"}]}}" >/dev/null
      [[ -n $path ]] || kubectl annotate node "$n" metrics.k8s.io/resource-metrics-path="/metrics/nodes/$n/metrics/resource" >/dev/null
    done
}
kwok_down() {   # only once neither fake fleet is left
  [[ -n "$(kubectl get nodes -l type=kwok -o name 2>/dev/null)" ]] && return 0
  kubectl delete -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/metrics-usage.yaml" --ignore-not-found
  kubectl -n kube-system delete secret kwok-kubelet-tls --ignore-not-found; kubectl delete csr kwok-controller-serving --ignore-not-found
  kubectl delete -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/stage-fast.yaml" --ignore-not-found
  kubectl delete -f "https://github.com/kubernetes-sigs/kwok/releases/download/$KWOK_VERSION/kwok.yaml" --ignore-not-found
}

# Pull the llm-train pod->node map (the fake shell treats a node without a running pod as drained/idle).
gpu_pods() {
  gpu_ready || return 0
  local map   # only overwrite the saved map when kubectl succeeded (an API blip must not look like "all drained")
  map="$(kubectl get pods -n ml -l app=llm-train --field-selector=status.phase=Running \
    -o jsonpath='{range .items[*]}{.spec.nodeName}={.metadata.name}{"\n"}{end}')" || { echo "(could not read llm-train pods; keeping last known map)" >&2; return 0; }
  printf '%s\n' "$map" | gpusim set-pods
}

# Push fault state to the cluster: exporter ConfigMap, device-plugin allocatable, crashed training pods.
gpu_sync() {
  if ! gpu_ready; then echo "(cluster/gpu-sim not reachable: state saved in gpu/state.json; 'gpu ssh' works offline)"; return 0; fi
  kubectl -n gpu-sim create configmap gpusim-state --from-file=state.json="$GPUSIM_STATE" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kwok_kubelet_sync
  local n
  for n in $(gpusim nodes); do
    kubectl patch node "$n" --subresource=status --type=merge -p "$(gpusim status-patch "$n")" >/dev/null
  done
  for n in $(gpusim pending-restarts); do      # the job crashed on $n: torchrun restarts it
    kubectl delete pod -n ml -l app=llm-train --field-selector="spec.nodeName=$n" --wait=false >/dev/null 2>&1 || true
  done
}

gpu() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    up)
      need kubectl; need helm; cluster_up || die "cluster not reachable; run: ./lab.sh start"
      repos; install_mon      # values drop kubelet scrapes and node-exporter on the fake nodes
      kwok_up
      log "8 fake H100 nodes"
      gpusim node-manifests | kubectl apply -f -
      kubectl wait --for=condition=Ready node -l node-role.kubernetes.io/gpu --timeout=180s
      [[ -f $GPUSIM_STATE ]] || gpusim clear >/dev/null
      log "gpusim exporter, alerts, dashboard, llm-train"
      kubectl apply -f gpu/k8s/exporter.yaml
      kubectl -n gpu-sim create configmap gpusim-code --from-file=gpu/gpusim.py --dry-run=client -o yaml | kubectl apply -f -
      gpu_sync
      kubectl apply -f gpu/k8s/alerts.yaml -f gpu/k8s/dashboard.yaml -f gpu/k8s/llm-train.yaml
      kubectl -n gpu-sim rollout restart deploy/gpusim-exporter >/dev/null
      kubectl -n gpu-sim rollout status deploy/gpusim-exporter --timeout=180s
      gpu status ;;
    status)
      gpu_pods
      kubectl get nodes -l node-role.kubernetes.io/gpu -o custom-columns='NODE:.metadata.name,STATUS:.status.conditions[?(@.type=="Ready")].status,SCHED:.spec.unschedulable,GPU:.status.allocatable.nvidia\.com/gpu,IB:.status.allocatable.rdma/ib,ZONE:.metadata.labels.topology\.kubernetes\.io/zone'
      echo; kubectl get pods -n ml -o wide
      echo; gpusim show ;;
    faults) gpusim faults ;;
    fault)  [[ $# -ge 2 ]] || die "usage: ./lab.sh gpu fault <type> <node> [gpu|hca index]   (types: ./lab.sh gpu faults)"
            gpu_pods; gpusim add "$@"; gpu_sync
            echo "Metrics reach Prometheus in ~1-2 min (ConfigMap sync + scrape)." ;;
    drill)  gpu_pods; gpusim drill "$@"; gpu_sync
            echo; echo "Investigate with Grafana (GPU Fleet), alerts, kubectl and ./lab.sh gpu ssh <node>."
            echo "Answer: ./lab.sh gpu reveal    Reset: ./lab.sh gpu clear" ;;
    reveal) gpusim reveal ;;
    show)   gpusim show ;;
    clear)  gpusim clear; gpu_sync
            if gpu_ready; then kubectl uncordon $(gpusim nodes) >/dev/null; fi ;;
    ssh)    [[ $# -ge 1 ]] || die "usage: ./lab.sh gpu ssh <node>   (nodes: $(gpusim nodes))"
            gpu_pods; gpu_sync >/dev/null; gpusim shell "$1" ;;
    run)    [[ $# -ge 2 ]] || die "usage: ./lab.sh gpu run <node> '<command>'   e.g. ./lab.sh gpu run h100-03 'dmesg -T | grep Xid'"
            gpu_pods; gpu_sync >/dev/null; gpusim run "$@" ;;
    nccl)   gpu_pods; gpusim run h100-01 all_reduce_perf -b 1M -e 8G -f 4 -g 1 ;;
    atp)    gpu_pods; python3 gpu/atp.py "$@" ;;                  # acceptance test: versions, topology, DCGM, HPL, NCCL, GDS
    compliance) gpu_pods; python3 gpu/atp.py --compliance "$@" ;;   # locked-version check only
    handover) gpu_pods; python3 gpu/handover.py "$@" ;;             # customer acceptance report (ATP + NetBox + Slurm gates)
    vfio)   gpu_vfio "$@" ;;                                       # GPU passthrough to VMs (VFIO)
    l10)    python3 gpu/l10.py "${@:-help}" ;;                     # manufacturer L10 evidence review
    bmc)    python3 gpu/bmc.py "${@:-help}" ;;                     # BMC (iDRAC) Redfish/IPMI: audit + apply the standard
    fixtures) gpusim fixtures "${1:-gpu/faults}" ;;
    down)
      kubectl delete -f gpu/k8s/llm-train.yaml -f gpu/k8s/alerts.yaml -f gpu/k8s/dashboard.yaml --ignore-not-found
      kubectl delete -f gpu/k8s/exporter.yaml --ignore-not-found
      kubectl delete node $(gpusim nodes) --ignore-not-found
      kwok_down ;;
    *) cat <<'EOF'
./lab.sh gpu up                    KWOK + 8 fake H100 nodes + exporter + alerts + dashboard + llm-train
./lab.sh gpu status                nodes (allocatable GPUs / IB HCAs), training pods, active faults
./lab.sh gpu faults                list fault types (GPU: Xid 79/94/95/64/31, ECC, thermal, NVLink, PCIe; IB: down/flap/errors/width/congestion;
                                   build standard: firmware drift, Fabric Manager mismatch, PCIe x8, GDS compat mode)
./lab.sh gpu fault <type> <node> [n]   inject a fault (n = GPU or HCA index)
./lab.sh gpu drill [level 1-3]     inject a random HIDDEN fault and print the ticket
./lab.sh gpu reveal | show | clear answer key / active faults / heal everything (also uncordons)
./lab.sh gpu ssh <node>            fake root shell: nvidia-smi, dmesg, dcgmi, ibstat, perfquery, ibdiagnet, ...
./lab.sh gpu run <node> '<cmd>'    run one fake command, e.g. 'nvidia-smi -q -i 5 -d ECC'
./lab.sh gpu nccl                  nccl-tests all_reduce_perf across all 64 GPUs
./lab.sh gpu atp [node...]         acceptance test (ATP): locked versions, topology, PCIe, ECC, IB, DCGM r3,
                                   nvbandwidth, NCCL, HPL, GDS -> timed report in gpu/reports/ (exit 1 on defects)
./lab.sh gpu compliance [node...]  locked-version compliance only (gpu/locked-versions.json)
./lab.sh gpu handover [contract]   customer acceptance report: ATP vs contract SLA + handover gates (NetBox, cabling,
                                   tenant network, Slurm) -> gpu/reports/acceptance-*.md/.html (default gpu/contracts/acme-ai.json)
./lab.sh gpu fixtures [dir]        write every fault's outputs as text files (default gpu/faults)
./lab.sh gpu vfio help             GPU passthrough to VMs: container vs VM mode, vfio-pci, IOMMU groups, libvirt, drills
./lab.sh gpu l10 help              manufacturer L10 test evidence: check against the PO requirements + NetBox, drills
./lab.sh gpu bmc help              BMCs over Redfish/IPMI: audit/apply the standard BIOS + iDRAC settings, drills
./lab.sh gpu down                  remove the GPU layer
The fake shell, faults and fixtures work without the cluster (state in gpu/state.json).
EOF
  esac
}

# ---- Simulated Ceph storage cluster: 6 KWOK storage nodes + cephsim (ceph-mgr metrics, fake ceph CLI) ------------
# ceph-01..06, 4x 7.68 TB NVMe OSDs each (24 OSDs), 3 mons, CephFS 'ckpt' = llm-train's checkpoint store. See ceph/README.md.
export CEPHSIM_STATE="$PWD/ceph/state.json"
# GPU passthrough (VFIO): a node is in container mode (host NVIDIA driver, device plugin) or VM mode (vfio-pci,
# KubeVirt-style sandbox plugin). Mode lives in gpu/state.json; the node label is what the GPU Operator acts on.
vfiosim() { python3 gpu/vfiosim.py "$@"; }
vfio_k8s() {        # apply the workload label, move pods off VM-mode nodes, resync allocatable
  gpu_ready || return 0
  local n want have
  while read -r n want; do
    have="$(kubectl get node "$n" -o jsonpath='{.metadata.labels.nvidia\.com/gpu\.workload\.config}' 2>/dev/null)"
    [[ "$have" == "$want" || ( -z "$have" && "$want" == container ) ]] && continue
    kubectl label node "$n" nvidia.com/gpu.workload.config="$want" --overwrite >/dev/null
    if [[ $want == vm-passthrough ]]; then      # a mode change needs the node empty: its training pod goes Pending
      kubectl delete pod -n ml -l app=llm-train --field-selector="spec.nodeName=$n" --wait=false >/dev/null 2>&1 || true
    fi
    echo "  $n: nvidia.com/gpu.workload.config=$want"
  done < <(vfiosim k8s-label)
  gpu_sync >/dev/null
}
gpu_vfio() {
  local sub="${1:-help}"; shift || true
  case $sub in
    mode|add|drill|clear) vfiosim "$sub" "$@"; vfio_k8s ;;
    status|show|host|vm|shell|faults|reveal) vfiosim "$sub" "$@" ;;
    *) cat <<'EOF'
./lab.sh gpu vfio status                 per node: container or VM mode, GPU driver (nvidia / vfio-pci), VM, what k8s sees
./lab.sh gpu vfio mode <node> vm|container   switch a node (relabels it for the GPU Operator, moves its pod, syncs allocatable)
./lab.sh gpu vfio host <node> '<cmd>'    hypervisor host: lspci -nnk, iommu-groups, dmesg, virsh list|start|dumpxml, lsmod, racadm
./lab.sh gpu vfio vm <node> '<cmd>'      inside the guest: nvidia-smi, lspci, dmesg, systemctl status nvidia-fabricmanager, NCCL -g 8
./lab.sh gpu vfio shell <node>           interactive host shell; 'virsh console tenant-vm-01' enters the guest
./lab.sh gpu vfio faults | drill [level] | add <type> <node> | reveal | clear
EOF
  esac
}

cephsim() { python3 ceph/cephsim.py "$@"; }
ceph_ready() { cluster_up && kubectl get ns ceph-sim >/dev/null 2>&1; }

ceph_sync() {
  if ! ceph_ready; then echo "(cluster/ceph-sim not reachable: state saved in ceph/state.json; 'ceph ssh' works offline)"; return 0; fi
  kubectl -n ceph-sim create configmap cephsim-state --from-file=state.json="$CEPHSIM_STATE" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kwok_kubelet_sync
}

ceph() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    up)
      need kubectl; need helm; cluster_up || die "cluster not reachable; run: ./lab.sh start"
      repos; install_mon      # values drop kubelet scrapes on the fake nodes (h100-*, ceph-0*)
      kubectl -n kube-system get deploy kwok-controller >/dev/null 2>&1 || kwok_up
      log "6 fake Ceph storage nodes"
      cephsim node-manifests | kubectl apply -f -
      kubectl wait --for=condition=Ready node -l node-role.kubernetes.io/storage --timeout=180s
      local n; for n in $(cephsim nodes); do
        kubectl patch node "$n" --subresource=status --type=merge -p "$(cephsim status-patch "$n")" >/dev/null
      done
      [[ -f $CEPHSIM_STATE ]] || cephsim clear >/dev/null
      log "cephsim exporter, alerts, dashboard"
      kubectl apply -f ceph/k8s/exporter.yaml
      kubectl -n ceph-sim create configmap cephsim-code --from-file=ceph/cephsim.py --dry-run=client -o yaml | kubectl apply -f -
      ceph_sync
      kubectl apply -f ceph/k8s/alerts.yaml -f ceph/k8s/dashboard.yaml
      kubectl -n ceph-sim rollout restart deploy/cephsim-exporter >/dev/null
      kubectl -n ceph-sim rollout status deploy/cephsim-exporter --timeout=180s
      ceph status ;;
    status)
      if cluster_up; then
        kubectl get nodes -l node-role.kubernetes.io/storage -o custom-columns='NODE:.metadata.name,STATUS:.status.conditions[?(@.type=="Ready")].status,ZONE:.metadata.labels.topology\.kubernetes\.io/zone,MON:.metadata.labels.ceph\.io/mon'
        echo; kubectl get pods -n ceph-sim -o wide 2>/dev/null; echo
      fi
      cephsim run ceph-02 ceph -s; cephsim show ;;
    faults) cephsim faults ;;
    fault)  [[ $# -ge 1 ]] || die "usage: ./lab.sh ceph fault <type> [osd id | host]   (types: ./lab.sh ceph faults)"
            cephsim add "$@"; ceph_sync
            echo "Metrics reach Prometheus in ~1-2 min (ConfigMap sync + scrape)." ;;
    drill)  cephsim drill "$@"; ceph_sync
            echo; echo "Investigate with Grafana (Ceph Cluster), alerts and ./lab.sh ceph ssh ceph-01 (admin host)."
            echo "Answer: ./lab.sh ceph reveal    Reset: ./lab.sh ceph clear" ;;
    reveal) cephsim reveal ;;
    show)   cephsim show ;;
    clear)  cephsim clear; ceph_sync ;;
    ssh)    cephsim shell "${1:-ceph-01}" ;;
    run)    [[ $# -ge 2 ]] || die "usage: ./lab.sh ceph run <host> '<command>'   e.g. ./lab.sh ceph run ceph-01 'ceph health detail'"
            cephsim run "$@" ;;
    fixtures) cephsim fixtures "${1:-ceph/faults}" ;;
    down)
      kubectl delete -f ceph/k8s/alerts.yaml -f ceph/k8s/dashboard.yaml -f ceph/k8s/exporter.yaml --ignore-not-found
      kubectl delete node $(cephsim nodes) --ignore-not-found
      kwok_down ;;
    *) cat <<'EOH'
./lab.sh ceph up                   KWOK + 6 fake Ceph storage nodes + exporter (ceph-mgr metrics) + alerts + dashboard
./lab.sh ceph status               storage nodes, exporter pod, 'ceph -s', active faults
./lab.sh ceph faults               list fault types (OSD crash/disk/full/slow, host down, mon, flags, scrub, MTU)
./lab.sh ceph fault <type> [target]   inject a fault (target = OSD id, host, or mon host)
./lab.sh ceph drill [level 1-3]    inject a random HIDDEN fault and print the ticket
./lab.sh ceph reveal | show | clear   answer key / active faults / heal everything
./lab.sh ceph ssh [host]           fake root shell (default ceph-01, the admin host): ceph, rados, smartctl, dmesg, ...
./lab.sh ceph run <host> '<cmd>'   run one fake command, e.g. 'ceph osd df tree'
./lab.sh ceph fixtures [dir]       write every fault's outputs as text files (default ceph/faults)
./lab.sh ceph down                 remove the Ceph layer
The fake shell, faults and fixtures work without the cluster (state in ceph/state.json).
EOH
  esac
}

# ---- Slurm (simulated) on the 8 GPU nodes -------------------------------------------
# The same h100-01..08 seen through Slurm: GPU faults from ./lab.sh gpu show up as drained nodes, plus
# Slurm's own faults (slurmd, MUNGE, gres.conf, partitions, reservations, unkillable jobs). No VM, no RAM.
slurmsim() { python3 slurm/slurmsim.py "$@"; }

slurm() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    run)    [[ $# -ge 1 ]] || die "usage: ./lab.sh slurm run '<command>'   e.g. ./lab.sh slurm run 'sinfo -R'"
            slurmsim run "$*" ;;
    shell)  slurmsim shell ;;
    drill|clear)                                 # a drill can inject a GPU fault: push it to the cluster too
            slurmsim "$cmd" "$@"; if gpu_ready; then gpu_sync >/dev/null; fi ;;
    faults|reveal|show|add|demo|render) slurmsim "$cmd" "$@" ;;
    *) cat <<'EOF'
./lab.sh slurm shell              login-node shell: sinfo, squeue, sbatch, srun, scontrol, sacct, scancel, ssh <node> ...
./lab.sh slurm run '<cmd>'        one command, e.g. 'sinfo -R' or 'sbatch slurm/jobs/nccl-2node.sbatch'
./lab.sh slurm demo               submit a sample workload (training job, 2-node NCCL, HPL)
./lab.sh slurm faults             Slurm fault types (+ GPU faults a drill can inject)
./lab.sh slurm drill [level 1-3]  hidden fault + a customer ticket       ./lab.sh slurm reveal | show | clear
./lab.sh slurm add <type> [node]  inject a specific Slurm fault
./lab.sh slurm render [dir]       write slurm.conf, gres.conf, topology.conf, cgroup.conf, nhc.conf (default slurm/etc)
Job run times are compressed 30x (a 9-minute HPL finishes in ~18 s). State: slurm/state.json.
EOF
  esac
}

# ---- NetBox-style source of truth -> MAAS (Terraform), switch configs, Netris intent, Slurm topology --
netbox() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    validate|render|plan|apply|cabling|assign|unassign|show|faults|drill|reveal|clear|add|seed) python3 netbox/sot.py "$cmd" "$@" ;;
    *) cat <<'EOF'
./lab.sh netbox validate          check the source of truth (netbox/sot.json): IPs, MACs, cables, rail-optimized IB cabling
./lab.sh netbox render            generate configs: terraform/maas/fleet.auto.tfvars.json, netbox/out/{netris.json,
                                  switches/*.nvue, topology.conf, inventory.ini}
./lab.sh netbox plan | apply      diff / push the network intent (switch ports, tenant V-Nets, IB partitions)
./lab.sh netbox cabling [-v]      compare NetBox cabling with what devices see (LLDP, ibnetdiscover, Redfish MACs)
./lab.sh netbox assign <tenant> <nodes> | unassign <nodes>     e.g. assign acme-ai 'h100-[01-08]'
./lab.sh netbox show <device>     rack, serial, interfaces, cables, IPs
./lab.sh netbox faults | drill [level] | add <type> [node] | reveal | clear
EOF
  esac
}

# ---- Bare-metal provisioning layer: MAAS controller VM + Terraform -----------------
# A real MAAS (region + rack) in its own VM, configured entirely by Terraform (terraform/maas).
# No PXE-bootable hardware on a Mac, so the Dell fleet is modelled in Terraform (plan-only) and the
# k3s VMs are enrolled as already-deployed machines (MAAS "brownfield" import). See maas/README.md.
MAAS_VM="${MAAS_VM:-maas}"
MAAS_CPUS="${MAAS_CPUS:-2}"
MAAS_MEM="${MAAS_MEM:-4G}"            # 3G ran out of memory (MAAS 3.7 = region + rack + Temporal + PostgreSQL)
MAAS_DISK="${MAAS_DISK:-25G}"
MAAS_DIR="$PWD/.maas"              # admin password + API key (gitignored)
MAAS_TF="terraform/maas"

maas_url() { echo "http://$(ip_of "$MAAS_VM"):5240/MAAS"; }
# multipass exec sometimes never returns after the remote command has finished: cap every call.
mpx() { local t="$1"; shift; perl -e 'alarm shift; exec @ARGV' "$t" multipass exec "$@"; }
maas_cli() { mpx 120 "$MAAS_VM" -- maas admin "$@"; }
maas_env() {
  [[ -s $MAAS_DIR/api-key ]] || die "no MAAS API key yet; run: ./lab.sh maas up"
  export MAAS_API_URL; MAAS_API_URL="$(maas_url)"
  export MAAS_API_KEY; MAAS_API_KEY="$(cat "$MAAS_DIR/api-key")"
  export TF_VAR_rack_controller_hostname="$MAAS_VM"
  # After ./lab.sh maas enroll, let Terraform tag the imported k3s machines.
  [[ -f $MAAS_DIR/enrolled ]] && export TF_VAR_tag_lab_nodes=true || true
}
maas_machines() {
  maas_cli machines read | python3 -c '
import json, sys
ms = json.load(sys.stdin)
print("%-10s %-12s %-14s %-10s %s" % ("HOSTNAME", "STATUS", "POOL", "ZONE", "TAGS"))
for m in sorted(ms, key=lambda m: m["hostname"]):
    print("%-10s %-12s %-14s %-10s %s" % (m["hostname"], m["status_name"], m["pool"]["name"],
          m["zone"]["name"], ",".join(m["tag_names"]) or "-"))
print("(%d machines)" % len(ms))'
}

maas() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    up)
      need multipass
      if ! multipass info "$MAAS_VM" >/dev/null 2>&1; then
        log "Launching $MAAS_VM ($MAAS_CPUS vCPU, $MAAS_MEM RAM, $MAAS_DISK disk)"
        multipass launch "$IMAGE" --name "$MAAS_VM" --cpus "$MAAS_CPUS" --memory "$MAAS_MEM" --disk "$MAAS_DISK" --timeout 900 \
          || multipass info "$MAAS_VM" >/dev/null 2>&1 || die "launch of $MAAS_VM failed"
      fi
      wait_vm "$MAAS_VM"
      mkdir -p "$MAAS_DIR"; chmod 700 "$MAAS_DIR"
      [[ -s $MAAS_DIR/admin-password ]] || { openssl rand -base64 18 | tr -d '/+=' > "$MAAS_DIR/admin-password"; chmod 600 "$MAAS_DIR/admin-password"; }
      log "Installing MAAS in $MAAS_VM (first run downloads ~500 MB of snaps)"
      multipass transfer maas/bootstrap.sh "$MAAS_VM:/home/ubuntu/bootstrap.sh"
      multipass exec "$MAAS_VM" -- env MAAS_URL="$(maas_url)" MAAS_ADMIN_PASSWORD="$(cat "$MAAS_DIR/admin-password")" \
        bash /home/ubuntu/bootstrap.sh > "$MAAS_DIR/api-key.tmp"
      mv "$MAAS_DIR/api-key.tmp" "$MAAS_DIR/api-key"; chmod 600 "$MAAS_DIR/api-key"
      maas ui
      echo; echo "Next: ./lab.sh maas tf init && ./lab.sh maas tf plan" ;;
    status)
      multipass info "$MAAS_VM" | awk '/^(Name|State|IPv4|Memory usage)/'
      echo; printf 'API: '; curl -s -o /dev/null -w '%{http_code}\n' "$(maas_url)/api/2.0/version/" || true
      printf 'Boot images importing: '; maas_cli boot-resources is-importing 2>/dev/null || echo "?"
      echo; maas_machines ;;
    machines) maas_machines ;;
    ui)  echo "  MAAS UI   $(maas_url)/   user: admin   password: cat .maas/admin-password" ;;
    cli) maas_cli "$@" ;;                         # e.g. ./lab.sh maas cli fabrics read
    enroll)
      # Brownfield import: register running VMs as Deployed machines and upload their hardware inventory.
      local url key n; url="$(maas_url)"; key="$(cat "$MAAS_DIR/api-key")"
      for n in "${@:-${NODES[@]}}"; do
        log "Enrolling $n as a deployed machine"
        mpx 600 "$n" -- bash -c '
          set -e; cd /tmp
          curl -fsSO "$1/maas-run-scripts" && chmod +x maas-run-scripts
          [ -f "$2-creds.yaml" ] || sudo ./maas-run-scripts register-machine --hostname "$2" "$1" "$3"
          sudo ./maas-run-scripts report-results --config "$2-creds.yaml"' _ "$url" "$n" "$key"
      done
      touch "$MAAS_DIR/enrolled"
      maas_machines
      echo; echo "Known limit: on k3s nodes MAAS can't store the hardware data (commissioning shows Failed)."
      echo "flannel.1 (10.42.x.0/32) and cni0 (10.42.x.0/24) are nested subnets on one host, which MAAS rejects."
      echo "Details: ./lab.sh maas cli events query hostname=w1 limit=2"
      echo; echo "Tag them from Terraform: ./lab.sh maas tf apply   (tag_lab_nodes is now on)" ;;
    tf)
      need terraform; maas_env
      terraform -chdir="$MAAS_TF" "${@:-plan}" ;;
    fleet-plan)                                   # show what Terraform would do to a real Dell fleet
      need terraform; maas_env
      terraform -chdir="$MAAS_TF" plan -var enroll_dell_fleet=true -var deploy_dell_fleet=true -var idrac_password=plan-only ;;
    shell) multipass shell "$MAAS_VM" ;;
    stop)  multipass stop "$MAAS_VM" ;;
    start) multipass start "$MAAS_VM" ;;
    snapshot) local name="${1:-maas-$(date +%Y%m%d-%H%M)}"
              multipass stop "$MAAS_VM"; multipass snapshot "$MAAS_VM" --name "$name"; multipass start "$MAAS_VM" ;;
    down)
      read -r -p "Delete VM $MAAS_VM and its Terraform state permanently? [y/N] " a
      [[ $a == y || $a == Y ]] || exit 0
      multipass delete --purge "$MAAS_VM"
      rm -rf "$MAAS_DIR" "$MAAS_TF"/terraform.tfstate* "$MAAS_TF"/.terraform ;;
    *) cat <<'EOF'
./lab.sh maas up              create the maas VM, install MAAS 3.7 (region+rack), admin user, API key
./lab.sh maas tf <args>       run terraform in terraform/maas with MAAS creds set (init|plan|apply|destroy|...)
./lab.sh maas fleet-plan      terraform plan with the 14-server Dell fleet enrolled + deployed (plan only)
./lab.sh maas enroll [vm...]  import running VMs (default cp1 w1 w2) as Deployed machines with hardware inventory
./lab.sh maas status          VM, API, image import and machine list
./lab.sh maas machines | ui | cli <args> | shell | stop | start | snapshot [name] | down
The maas VM is not part of ./lab.sh stop|start|snapshot (k3s only): manage it with the commands above.
EOF
  esac
}

# ---- CI/CD: GitHub Actions (CI) -> Git -> Argo CD (GitOps) -> Argo Rollouts (canary, gated on Prometheus) --------
GITOPS_REPO="${GITOPS_REPO:-$(git remote get-url origin 2>/dev/null | sed -E 's#^git@github.com:#https://github.com/#')}"
GITOPS_REV="${GITOPS_REV:-main}"
ARGOCD_CHART="${ARGOCD_CHART:-10.20.0}"
ROLLOUTS_CHART="${ROLLOUTS_CHART:-2.43.12}"
SEALED_SECRETS="${SEALED_SECRETS:-v0.41.2}"   # controller manifest from the GitHub release (the Helm repo URL is gone)
STG=gitops/envs/staging; PROD=gitops/envs/prod      # one folder per environment, same base (gitops/apps/web/base)
RNS=apps                                            # namespace of the Rollout that ro() and the canary controls act on
ro() { kubectl -n "$RNS" get rollout web -o jsonpath="$1" 2>/dev/null; }
env_ns() { case "${1:-prod}" in staging) echo apps-staging ;; prod) echo apps ;; *) die "environment: staging or prod" ;; esac; }

cicd_status() {
  kubectl -n argocd get application web >/dev/null 2>&1 || { echo "Argo CD app 'web' not found: ./lab.sh cicd up"; return 0; }
  printf 'Git      %s @ %s   (in Git: staging podinfo %s, prod podinfo %s)\n' "$GITOPS_REPO" "$GITOPS_REV" \
    "$(awk '/newTag:/{print $2}' $STG/kustomization.yaml)" "$(awk '/newTag:/{print $2}' $PROD/kustomization.yaml)"
  local env app steps
  for env in staging prod; do
    RNS="$(env_ns $env)"; app=web; [[ $env == staging ]] && app=web-staging
    echo; echo "== $env  (Argo CD app $app, namespace $RNS)"
    kubectl -n argocd get application $app >/dev/null 2>&1 || { echo "  not registered: ./lab.sh cicd up"; continue; }
    printf 'Argo CD  sync=%s health=%s revision=%s\n' \
      "$(kubectl -n argocd get application $app -o jsonpath='{.status.sync.status}')" \
      "$(kubectl -n argocd get application $app -o jsonpath='{.status.health.status}')" \
      "$(kubectl -n argocd get application $app -o jsonpath='{.status.sync.revision}' | cut -c1-7)"
    steps="$(kubectl -n "$RNS" get rollout web -o json 2>/dev/null | jq '.spec.strategy.canary.steps | length')"
    if [[ "$(ro '{.status.currentStepIndex}')" == "$steps" && "$(ro '{.status.phase}')" == Healthy ]]; then
      printf 'Rollout  phase=Healthy, fully promoted (100%% on %s)\n' "$(ro '{.status.stableRS}')"
    else
      printf 'Rollout  phase=%s step=%s/%s canary pods=%s/%s %s\n' "$(ro '{.status.phase}')" "$(ro '{.status.currentStepIndex}')" \
        "$steps" "$(ro '{.status.updatedReplicas}')" "$(ro '{.spec.replicas}')" "$(ro '{.status.message}')"
    fi
    echo "Pods"
    kubectl -n "$RNS" get pods -l app=web -o custom-columns='  NAME:.metadata.name,HASH:.metadata.labels.rollouts-pod-template-hash,IMAGE:.spec.containers[0].image,READY:.status.containerStatuses[0].ready' --no-headers \
      | while read -r n h i r; do
          role=stable; [[ $h == "$(ro '{.status.stableRS}')" ]] || role=canary
          printf '  %-28s %-7s %-40s ready=%s\n' "$n" "$role" "$i" "$r"
        done
    echo "Analysis (canary 5xx ratio, limit 0.05)"
    kubectl -n "$RNS" get analysisrun --sort-by=.metadata.creationTimestamp -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.phase}{"\t"}{range .status.metricResults[*]}{range .measurements[*]}{.value} {end}{end}{"\n"}{end}' 2>/dev/null \
      | tail -3 | tr -d '[]' | awk -F'\t' '{n=split($3,v," "); m=""; for(i=1;i<=n;i++) m=m sprintf("%.3f ",v[i]); printf "  %-34s %-12s %s\n", $1, $2, m}'
  done
  RNS=apps
}

cicd() {
  local sub="${1:-help}"; shift || true
  case "$sub" in
    up)
      cluster_up || die "cluster not reachable; run: ./lab.sh start"
      helm repo add argo https://argoproj.github.io/argo-helm >/dev/null; helm repo update argo >/dev/null
      log "Argo Rollouts $ROLLOUTS_CHART (canary controller + dashboard)"
      render values/argo-rollouts.yaml | helm upgrade --install argo-rollouts argo/argo-rollouts --version "$ROLLOUTS_CHART" \
        -n argo-rollouts --create-namespace -f - --wait --timeout 10m
      log "Argo CD $ARGOCD_CHART (GitOps)"
      render values/argo-cd.yaml | helm upgrade --install argocd argo/argo-cd --version "$ARGOCD_CHART" \
        -n argocd --create-namespace -f - --wait --timeout 15m
      log "Sealed Secrets $SEALED_SECRETS (decrypts SealedSecrets from Git; only this controller holds the private key)"
      kubectl apply -f "https://github.com/bitnami-labs/sealed-secrets/releases/download/$SEALED_SECRETS/controller.yaml" >/dev/null
      kubectl -n kube-system rollout status deploy/sealed-secrets-controller --timeout=5m
      local a
      for a in web-staging web; do
        log "Application $a <- $GITOPS_REPO ($GITOPS_REV)"
        render gitops/argocd/$a-app.yaml | sed "s#__REPO__#$GITOPS_REPO#; s#__REV__#$GITOPS_REV#" | kubectl apply -f -
      done
      cicd ui ;;
    status) cicd_status ;;
    watch)  while true; do clear; date '+%T'; cicd_status; sleep 3; done ;;
    sync)   kubectl -n argocd annotate application web web-staging argocd.argoproj.io/refresh=hard --overwrite >/dev/null
            echo "Asked Argo CD to re-read Git now (normally it polls every 30 s)." ;;
    release)   # a new version goes to STAGING first: edit Git like a developer would; you review, commit and push (or PR)
      local tag="${1:-}" buggy=false; [[ -n $tag ]] || die "usage: ./lab.sh cicd release <podinfo tag, e.g. 6.16.0> [--buggy]"
      [[ ${2:-} == --buggy ]] && buggy=true
      sed -i '' -E "s/(newTag: ).*/\1$tag/" $STG/kustomization.yaml
      sed -i '' -E "s/^PODINFO_RANDOM_ERROR=.*/PODINFO_RANDOM_ERROR=$buggy/; s/^PODINFO_UI_MESSAGE=.*/PODINFO_UI_MESSAGE=web $tag via GitOps (staging)/" $STG/config.env
      git --no-pager diff -- $STG
      $buggy && echo "(--buggy: this release returns 5xx for a share of requests. The canary analysis should stop it.)"
      cat <<EOF

Next, the GitOps way:
  ./lab.sh cicd ci                                   # the same checks GitHub Actions runs on the PR
  git checkout -b release-$tag && git commit -am "web: release $tag" && git push -u origin release-$tag
  gh pr create --fill                                # CI runs; merge when green -> Argo CD syncs staging within 30 s
  (lab shortcut: commit on main and git push)
Then: ./lab.sh cicd watch       and when staging is Healthy and fully promoted: ./lab.sh cicd promote-prod
EOF
      ;;
    promote-prod)   # PROD gets exactly what staging runs: copy the tag and config, open a PR. The PR is the approval.
      local tag cur; tag="$(awk '/newTag:/{print $2}' $STG/kustomization.yaml)"; cur="$(awk '/newTag:/{print $2}' $PROD/kustomization.yaml)"
      if [[ "$(kubectl -n apps-staging get rollout web -o jsonpath='{.status.phase}' 2>/dev/null)" != Healthy ]]; then
        echo "WARNING: staging is not Healthy (or not reachable). Promote only what ran clean in staging."
      fi
      sed -i '' -E "s/(newTag: ).*/\1$tag/" $PROD/kustomization.yaml
      sed -e 's/ (staging)$//' $STG/config.env > $PROD/config.env
      if git --no-pager diff --quiet -- $PROD; then echo "prod already runs what staging runs ($tag): nothing to promote."; return 0; fi
      git --no-pager diff -- $PROD
      cat <<EOF

Promotion $cur -> $tag. Prod changes only through a PR:
  git checkout -b promote-$tag && git commit -am "web: promote $tag to prod" && git push -u origin promote-$tag
  gh pr create --fill        # CI's promotion gate checks staging on main runs $tag; a reviewer approves; merge = deploy
Then: ./lab.sh cicd watch
EOF
      ;;
    ci)      ci/check.sh ;;
    seal)   # encrypt a secret for one environment; only the cluster can decrypt it, so the encrypted file goes in Git
      local env="${1:-}" ns f; shift || true
      [[ $env == staging || $env == prod ]] && (( $# )) || die "usage: ./lab.sh cicd seal <staging|prod> KEY=VALUE [KEY=VALUE...]   (values: use a file, see gitops/README.md)"
      need kubeseal; ns="$(env_ns "$env")"; f="gitops/envs/$env/web-secrets.sealed.yaml"
      local args=() kv; for kv in "$@"; do args+=(--from-literal="$kv"); done
      kubectl create secret generic web-secrets -n "$ns" "${args[@]}" --dry-run=client -o yaml \
        | kubeseal --controller-namespace kube-system --controller-name sealed-secrets-controller --format yaml > "$f"
      grep -q 'web-secrets.sealed.yaml' "gitops/envs/$env/kustomization.yaml" \
        || { awk '{print} $0=="  - ../../apps/web/base"{print "  - web-secrets.sealed.yaml"}' "gitops/envs/$env/kustomization.yaml" > "$f.k" \
             && mv "$f.k" "gitops/envs/$env/kustomization.yaml"; }
      echo "Wrote $f (keys: $(printf '%s ' "${@%%=*}")). Encrypted for namespace $ns only: safe to commit, useless anywhere else."
      echo "Commit and push (or PR) it; Argo CD syncs it and the controller creates Secret $ns/web-secrets."
      echo "Note: pods read the mounted file, which updates in place; nothing restarts on a secret change." ;;
    seal-backup)   # without this key, a rebuilt cluster can't decrypt anything in Git
      mkdir -p .lab-ssh && chmod 700 .lab-ssh
      kubectl -n kube-system get secret -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml > .lab-ssh/sealed-secrets-key.yaml
      chmod 600 .lab-ssh/sealed-secrets-key.yaml
      echo "Sealing key(s) saved to .lab-ssh/sealed-secrets-key.yaml (gitignored). On site: a password manager / HSM, never Git."
      echo "Restore on a new cluster BEFORE the controller starts: kubectl apply -f .lab-ssh/sealed-secrets-key.yaml" ;;
    promote) kubectl -n "$(env_ns "${1:-prod}")" patch rollout web --subresource=status --type merge -p '{"status":{"promoteFull":true}}'
             echo "Skipping the remaining canary steps (${1:-prod})." ;;
    abort)   kubectl -n "$(env_ns "${1:-prod}")" patch rollout web --subresource=status --type merge -p '{"status":{"abort":true}}'
             echo "Aborted: the canary is scaled away, stable keeps all traffic. Git still asks for the new version:"
             echo "fix forward or 'git revert' the release, then push." ;;
    retry)   kubectl -n "$(env_ns "${1:-prod}")" patch rollout web --subresource=status --type merge -p '{"status":{"abort":false}}'
             echo "Retrying the aborted release." ;;
    ui)  local d s=http; d="$(domain)"
         kubectl -n kube-system get secret lab-wildcard-tls >/dev/null 2>&1 && [[ -f .tls/domain && "$(cat .tls/domain)" == "$d" ]] && s=https
         cat <<EOF

  Argo CD          $s://argocd.$d     user: admin
                   password: kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d
  Rollouts         $s://rollouts.$d   (canary steps, analysis, promote/abort)
  web staging      $s://web-staging.$d
  web prod         $s://web.$d        (the GitOps-managed app)
  GitHub Actions   ${GITOPS_REPO%.git}/actions
EOF
         ;;
    down)
      kubectl -n argocd delete application web web-staging --ignore-not-found --wait=true
      helm uninstall argocd -n argocd 2>/dev/null || true
      helm uninstall argo-rollouts -n argo-rollouts 2>/dev/null || true
      kubectl delete ns argocd argo-rollouts apps apps-staging --ignore-not-found ;;
    *) cat <<'EOF'
./lab.sh cicd up                 install Argo CD + Argo Rollouts, register apps web-staging (gitops/envs/staging) and web (gitops/envs/prod)
./lab.sh cicd status | watch     per environment: Git revision, Argo CD sync/health, canary step, pods, analysis results
./lab.sh cicd release <tag> [--buggy]   new version into STAGING (in Git: 6.16.0; try 6.17.0, or 6.15.0 as a downgrade); you commit + push
./lab.sh cicd promote-prod       copy what staging runs into prod; you open the PR (CI promotion gate + review = approval)
./lab.sh cicd seal <env> K=V...  encrypt a secret for staging or prod (kubeseal) -> gitops/envs/<env>/web-secrets.sealed.yaml
./lab.sh cicd seal-backup        back up the controller's private key to .lab-ssh/ (lose it = re-seal every secret)
./lab.sh cicd ci                 run the CI checks locally (same script as GitHub Actions)
./lab.sh cicd sync               make Argo CD read Git now
./lab.sh cicd promote | abort | retry [staging|prod]   manual canary controls (default prod; the Rollouts dashboard buttons)
./lab.sh cicd ui | down
Flow: release PR -> CI -> merge -> staging canary -> promote-prod PR -> CI gate + review -> merge -> prod canary
EOF
  esac
}

# ---------------------------------------------------------------------------------------------
# Ansible: config push for the lab VMs (real, over SSH) and the GPU fleet (inventory from NetBox, via the simulator)
# ---------------------------------------------------------------------------------------------
VENV=.ci-venv
venv() {   # pinned Python tools (ci/requirements.txt); reinstalled when the file changes
  local want; want="$(shasum ci/requirements.txt | cut -c1-12)"
  if [[ ! -x $VENV/bin/python || "$(cat $VENV/.req 2>/dev/null)" != "$want" ]]; then
    log "Python tools (ansible-core, ansible-lint, PyYAML) into $VENV"
    [[ -x $VENV/bin/python ]] || python3 -m venv $VENV
    $VENV/bin/pip install -q --disable-pip-version-check -r ci/requirements.txt && echo "$want" > $VENV/.req
  fi
}
ap() {   # the vault password file is lab-only and gitignored; CI never has it (and never needs it: lint and syntax check only)
  local b="$PWD/$VENV/bin" v=""; [[ -f "$PWD/.lab-ssh/vault-pass" ]] && v="$PWD/.lab-ssh/vault-pass"
  (cd ansible && { [[ -n $v ]] && export ANSIBLE_VAULT_PASSWORD_FILE="$v"; true; } && ANSIBLE_CONFIG=ansible.cfg PATH="$b:$PATH" command "$@"); }   # command: skip the ansible() function
ansible_inventory() {   # current VM IPs from multipass (they change when VMs are recreated)
  mkdir -p ansible/inventory
  { echo "# GENERATED by ./lab.sh ansible setup from 'multipass list'. Not committed."
    echo "lab_vms:"; echo "  children:"
    echo "    control_plane:"; echo "      hosts:"; echo "        cp1: {ansible_host: $(ip_of cp1)}"
    echo "    workers:"; echo "      hosts:"
    for n in "${NODES[@]:1}"; do echo "        $n: {ansible_host: $(ip_of "$n")}"; done
  } > ansible/inventory/lab.yml
}
ansible() {
  local cmd="${1:-help}"; shift || true
  case $cmd in
    setup)
      need multipass; venv
      mkdir -p .lab-ssh && chmod 700 .lab-ssh
      [[ -f .lab-ssh/id_ed25519 ]] || ssh-keygen -q -t ed25519 -N '' -C sre-lab-ansible -f .lab-ssh/id_ed25519
      local pub n; pub="$(cat .lab-ssh/id_ed25519.pub)"
      for n in "${NODES[@]}"; do
        multipass exec "$n" -- bash -c "grep -qF '$pub' ~/.ssh/authorized_keys || echo '$pub' >> ~/.ssh/authorized_keys"
      done
      ansible_inventory
      ap ansible lab_vms -m ansible.builtin.ping -o ;;
    ping)   venv; ansible_inventory; ap ansible lab_vms -m ansible.builtin.ping -o ;;
    check)  venv; ansible_inventory; ap ansible-playbook "${1:-site.yml}" --check --diff "${@:2}" ;;   # dry run: what would change
    apply)  venv; ansible_inventory; ap ansible-playbook "${1:-site.yml}" --diff "${@:2}" ;;
    gpu)    venv; ap ansible-playbook gpu-standard.yml "$@" ;;
    rollout) venv; ap ansible-playbook bmc-rollout.yml "$@" ;;   # canary 1 -> 3 -> rest, stops on the first failure
    vault-init)   # lab only: a random vault password (gitignored) and an encrypted BMC root password in Git
      venv; mkdir -p .lab-ssh && chmod 700 .lab-ssh
      [[ -f .lab-ssh/vault-pass ]] || { openssl rand -base64 32 > .lab-ssh/vault-pass; chmod 600 .lab-ssh/vault-pass; }
      if [[ -f ansible/group_vars/gpu/vault.yml ]]; then echo "vault.yml exists. View: ./lab.sh ansible vault view   Change: ./lab.sh ansible vault edit"
      else
        printf 'vault_bmc_root_password: "%s"\n' "$(openssl rand -base64 24)" > ansible/group_vars/gpu/vault.yml
        ap ansible-vault encrypt group_vars/gpu/vault.yml && head -1 ansible/group_vars/gpu/vault.yml
      fi ;;
    vault)  venv; ap ansible-vault "${1:-view}" group_vars/gpu/vault.yml ;;   # view | edit | rekey
    lint)   venv; ap ansible-playbook --syntax-check site.yml && ap ansible-lint ;;
    report) ls -t ansible/reports/run-*.md 2>/dev/null | head -1 | xargs cat ;;
    *) cat <<'EOF'
./lab.sh ansible setup             Python tools, an SSH key for the lab VMs, inventory from multipass, ping
./lab.sh ansible check [playbook]  dry run with diff (default site.yml): what would change, nothing is changed
./lab.sh ansible apply [playbook]  apply it (base.yml, security.yml, monitoring.yml, gpu-standard.yml, or site.yml)
./lab.sh ansible gpu               GPU fleet (inventory rendered from NetBox) against the locked versions, via the simulator
./lab.sh ansible rollout [args]    BMC standard across the GPU fleet: 1 node, then 3, then the rest; stops on any failure
                                   (--tags precheck = audit only, --skip-tags drain, --limit h100-05)
./lab.sh ansible vault-init        lab only: vault password in .lab-ssh/ + the encrypted BMC password (group_vars/gpu/vault.yml)
./lab.sh ansible vault [view|edit|rekey]
./lab.sh ansible lint              syntax check + ansible-lint (production profile), as CI does
./lab.sh ansible report            timing of the last run (every task timed: ansible/reports/run-*.md)
EOF
  esac
}

# ---------------------------------------------------------------------------------------------
# Integrated system test (IST): the whole stack together, plus HA and backup/recovery checks
# ---------------------------------------------------------------------------------------------
ist() { python3 ist/ist.py "$@"; }

help() {
  cat <<'EOF'
./lab.sh prereqs          install multipass, kubectl, helm, k9s, k6 via brew
./lab.sh all              vms + cluster + platform + apps + 'baseline' snapshot
./lab.sh vms | cluster | platform | apps    run a single stage
./lab.sh status           show URLs
./lab.sh tls              HTTPS: trusted wildcard cert (mkcert) for Grafana, Prometheus, ...
./lab.sh load             run k6 load test against podinfo
./lab.sh chaos [name]     list or run a Chaos Mesh experiment
./lab.sh snapshot [name] | restore <name>
./lab.sh stop | start     pause/resume VMs (saves battery)
./lab.sh down             delete everything
./lab.sh openstack help   OpenStack all-in-one (Kolla-Ansible) commands
./lab.sh gpu help         simulated 8x H100 fleet: GPU / InfiniBand fault drills
./lab.sh ceph help        simulated Ceph storage cluster (24 OSDs): storage fault drills
./lab.sh maas help        bare-metal provisioning layer: MAAS controller VM driven by Terraform
./lab.sh netbox help      source of truth (NetBox-style): renders MAAS fleet, switch configs, tenant networks
./lab.sh slurm help       simulated Slurm on the 8 GPU nodes: scheduler / node-health drills
./lab.sh cicd help        CI/CD: GitHub Actions -> Argo CD (GitOps) -> Argo Rollouts canary gated on Prometheus
./lab.sh ansible help     Ansible: config push to the lab VMs + GPU build-standard check, every task timed
./lab.sh ist help         integrated system test: whole stack + HA failover + backup/restore -> ist/reports/
EOF
}

"${1:-help}" "${@:2}"
