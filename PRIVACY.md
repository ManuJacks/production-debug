# Privacy policy

Last updated: 2 December 2026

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

Results go back only to the MCP client that called the tool. What that client, or the AI model behind it, does with them is governed by that client's own privacy policy.

## Credentials

The server reads optional credentials from its environment or from a local file: `JENKINS_USER` and `JENKINS_TOKEN` (or `JENKINS_CREDENTIALS_FILE`), and the Azure Workload Identity variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and `AZURE_FEDERATED_TOKEN_FILE`. They are used only to authenticate to the service they belong to. They are never logged, stored, or sent anywhere else.

## Data stored locally

Incident bundles and the local `telemetry/` metric logs stay on the machine that wrote them, in the directories you choose. Bundles apply best-effort redaction of sensitive patterns. Review a bundle before you share it.

## Changes and contact

Changes to this policy are recorded in this file's Git history. For questions, open an issue at https://github.com/ManuJacks/production-debug/issues. Report security issues as described in [SECURITY.md](SECURITY.md).
