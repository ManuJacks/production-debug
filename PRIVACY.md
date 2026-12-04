# Privacy policy

Last updated: 4 December 2026

This policy covers the production-debug toolkit and its MCP server (`mcp/server.py`, installed as `production-debug-mcp`).

## Summary

production-debug collects no data about you. It has no analytics, no telemetry that leaves your machine, no accounts, and no backend run by the project. Everything runs on infrastructure you control, and it only contacts the systems you point it at.

## What the MCP server accesses

Each tool runs when your MCP client calls it, and only then. Depending on the tool, it may contact:

| Tool | Contacts |
|---|---|
| `k8s_list_pods`, `k8s_get_events`, `k8s_describe_pod`, `k8s_get_pod_logs` | The Kubernetes API server in your current kubeconfig context (or `PRODUCTION_DEBUG_KUBE_CONTEXT`), through `kubectl`, read-only |
| `run_dns_probe` | Your system's DNS resolvers, or the nameserver you give the tool |
| `check_tls_handshake`, `probe_registry_v2` | The host and port you give the tool |
| `jenkins_get_job_info` | The Jenkins URL you give the tool |
| `check_azure_workload_identity` | The Azure Instance Metadata Service (`169.254.169.254`) and `login.microsoftonline.com` |
| `inspect_worker_registry_trust` | The Kubernetes API server, to read the worker inspector's pods and logs in `debug-inspector` |
| `capture_network_trace_summary` | No remote host: it observes local traffic for a bounded time |
| `generate_incident_bundle` | No remote host: it writes an archive to a local directory |
| `record_diagnosis` | No remote host: it appends the AI's diagnosis to `diagnoses.jsonl` in a local directory |

Results go back only to the MCP client that called the tool. What that client, or the AI model behind it, does with them is governed by that client's own privacy policy.

Every tool refuses to run until `PRODUCTION_DEBUG_INCIDENT_ID` is set. The incident ID is an identifier you choose; use a ticket number, not a description that contains personal data.

## Credentials

The server reads optional credentials from its environment or from a local file: `JENKINS_USER` and `JENKINS_TOKEN` (or `JENKINS_CREDENTIALS_FILE`), and the Azure Workload Identity variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and `AZURE_FEDERATED_TOKEN_FILE`. They are used only to authenticate to the service they belong to. They are never logged, stored, or sent anywhere else.

## Data stored locally

Incident bundles and the local `telemetry/` metric logs stay on the machine that wrote them, in the directories you choose. Bundles apply best-effort redaction of sensitive patterns. Review a bundle before you share it.

The MCP server's debug log records each tool call: the incident ID, tool name, arguments, outcome fields (such as status, error and TLS verification result) and duration. Values are redacted and truncated, and full results are not logged. It goes to stderr, and to the file named by `PRODUCTION_DEBUG_MCP_LOG` if you set one. It stays where it was written.

In an incident session (`scripts/incident-session.sh`, [ADR 010](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md)), the operator pod also records the operator's bash history (commands with timestamps), the screen output of the logged shell and of every `node-shell`, and who opened and closed the session (the Kubernetes usernames). These stay in the pods until `close` bundles them, with the MCP debug log and diagnoses, into an archive in the directory you name. `close` also adds the Kubernetes API audit events for the session from the cluster's control-plane nodes: usernames, source IP addresses, client user agents, the objects requested and the response codes, and, where the cluster's audit policy records them, the bodies of RBAC changes. Command history and screen output can contain anything typed or shown, including secrets; the bundle's redaction is best-effort. Nothing is sent anywhere else.

## Changes and contact

Changes to this policy are recorded in this file's Git history. For questions, open an issue at https://github.com/ManuJacks/production-debug/issues. Report security issues as described in [SECURITY.md](SECURITY.md).
