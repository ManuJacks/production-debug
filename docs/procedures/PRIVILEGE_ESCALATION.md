# Privilege Escalation Procedure

> **Classification**: Operational Procedure — Production Access  
> **Applies to**: `production-debug` on Kubernetes clusters and VM/bare-metal hosts  
> **Owner**: On-call SRE / Platform Engineering  
> **Related ADRs**: [ADR-001 Safe-by-Default](../adr/001-safe-by-default-execution.md), [ADR-004 No SSH by Default](../adr/004-production-access-no-ssh-by-default.md), [ADR 010 Incident sessions](../adr/010-incident-sessions-mcp-pod-and-operator-pod.md)

---

## Why Escalation Exists

The standard `production-debug` pod, and the AI's MCP pod, run as non-root
UID 10001 with every Linux capability dropped and a read-only root
filesystem. That covers reading the cluster. Some work needs root on a node:

| Need | Examples |
|---|---|
| Node firewall and service proxy | `iptables`, `ipvsadm`, `conntrack` |
| Container runtime | `crictl ps/inspect/logs/pull`, `systemctl restart containerd` |
| Node files | `/etc/containerd/certs.d/…`, kubelet configuration, journald |
| Host namespaces | `nsenter` into a process, host network capture |

On Kubernetes this is done **only by a human operator, in an incident
session** ([ADR 010](../adr/010-incident-sessions-mcp-pod-and-operator-pod.md)),
with `node-shell`. There is no standing privileged pod: the former
`k8s/debug-pod-privileged.yaml` ran as the AI's diagnostic identity and was
removed.

> [!IMPORTANT]
> The AI's identity (`prod-debug-sa`) never gets node access, `exec`, or pod
> creation. Node-level evidence for the AI comes from the read-only worker
> inspector.

---

## Decision Tree

```
Need to look at or change something on a node?
         │
         ▼
Can the AI's read-only tools or the worker inspector show it?
         │
    YES ─┤──────────────► Use them (MCP pod). Done.
         │
        NO
         ▼
Is an incident session open?
         │
     NO ─┤──────────────► Open one with your admin credentials:
         │                scripts/incident-session.sh --env <env> start --incident <id>
        YES
         ▼
scripts/incident-session.sh console   →   node-shell <node>
```

---

## Procedure: Kubernetes — node-shell from the operator console

### Step 1 — Open the session (if not already open)

```bash
scripts/incident-session.sh --env <env> start --incident <id> --ttl 2h \
    [--grant <incident-namespace>]
```

Run it with your own admin credentials: it refuses ServiceAccounts, and
records your username on every object it creates. The operator's
cluster-admin grant expires at `--ttl` (at most 4 hours).

### Step 2 — Open the console and a node shell

```bash
scripts/incident-session.sh console
```

In the console:

```bash
node-shell <node>                                   # interactive root shell (chroot /host)
node-shell <node> -- systemctl restart containerd   # one command
node-shell <node> -- tee /etc/x < local-file        # write a file on the node from the console
node-shell <node> -- systemd-run --on-active=3 systemctl restart containerd   # restart without cutting the shell
```

Each call creates one privileged pod pinned to `<node>`: host PID, IPC and
network namespaces, the node's root filesystem at `/host`, no ServiceAccount
token, an image pinned by digest, a 1-hour deadline. It is deleted when the
shell or command ends. The admission policy `production-debug-operator-pods`
refuses any pod in `debug-operator` that is not this shape.

### Step 3 — Diagnose and fix

The node's own tools work inside the shell (`crictl`, `systemctl`,
`journalctl`, `iptables`, `ipvsadm`, `nsenter`). Restarting containerd
directly (`systemctl restart containerd`) cuts the node shell's own
connection, and your console's if it runs on that node: hand it to systemd as
above, and run `scripts/incident-session.sh console` again to reattach. The
session log for each
node shell, `node-shell-<node>-<time>.log`, records everything shown on
screen, both ways. The node's shell history is not written.

### Step 4 — Close the session and keep the evidence

```bash
scripts/incident-session.sh close --out <dir>
```

This bundles the operator's bash history, session log and node-shell logs
with the AI's debug log and diagnoses and the API server's audit events for
the session, verifies the bundle locally, and only
then removes the pods and grants. Close before the session's deadline:
`scripts/incident-session.sh status` shows it.

> [!WARNING]
> `kubectl debug node/<node>` is not used: it creates an unlabelled pod with a
> mutable image tag that the operator-pod policy would refuse in
> `debug-operator`, and that nothing deletes afterwards.

---

## Procedure: VM / Bare-Metal — Docker or Podman

For VM-based incidents where you need elevated network access:

```bash
# Standard launch (NET_ADMIN + NET_RAW already granted):
./vm/run-debug-vm.sh

# Explicit capability list for full tool coverage:
docker run --rm -it \
  --name prod-debug-elevated-$(date +%s) \
  --cap-add=NET_ADMIN \
  --cap-add=NET_RAW \
  --cap-add=SYS_PTRACE \
  --cap-add=SYS_ADMIN \
  --pid=host \
  --net=host \
  -v /run/containerd/containerd.sock:/run/containerd/containerd.sock:ro \
  -v /var/log:/var/log:ro \
  -v /var/log/incident-bundles:/tmp/incident-bundle \
  -e CONTAINER_RUNTIME_ENDPOINT=unix:///run/containerd/containerd.sock \
  ghcr.io/manujacks/production-debug:latest bash

# CRI-O runtime alternative (swap socket path):
# -v /var/run/crio/crio.sock:/run/containerd/containerd.sock:ro \
# -e CONTAINER_RUNTIME_ENDPOINT=unix:///run/containerd/containerd.sock
```

> [!WARNING]
> `--pid=host` and `--net=host` on a VM give the container visibility into **all processes and all network interfaces** on the host. This is intentional for node-level triage but must be short-lived and logged.

---

## Capability Reference

| Capability | Standard / MCP pod | Operator console | Node shell | What it enables |
|---|:---:|:---:|:---:|---|
| Any Linux capability | ❌ (all dropped) | ❌ (all dropped) | ✅ (privileged) | iptables, tcpdump, nsenter, … |
| `hostPID` / `hostIPC` / `hostNetwork` | ❌ | ❌ | ✅ | nsenter by PID, host network view |
| Node root filesystem | ❌ | ❌ | ✅ (`/host`, chroot) | containerd, kubelet and system files; `systemctl` |
| Kubernetes API | read-only grants (ADR 008/009) | cluster-admin for the session | none (no token) | |

---

## Post-Incident Requirements

1. **Close the session** with `scripts/incident-session.sh close --out <dir>` and attach the bundle to the ticket.
2. **Summarise what was accessed and why** in the ticket; the bundle's `session.json` records who opened and closed the session.
3. **File a blameless post-mortem** if the incident was Sev1/Sev2 (see `docs/procedures/INCIDENT_EVIDENCE_TEMPLATE.md`).
4. **Confirm the session ended** in the ticket with `scripts/incident-session.sh status` output.
5. **Consider an ADR update** if a new tool or capability requirement was discovered.
