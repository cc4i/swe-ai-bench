# Alias :hubble to flows and support :ns -A / --all-namespaces in orchestrator

## Problem Context
Two CLI command behaviors in the orchestrator need to be aligned with user expectations and command palette affordances:
1. The `:hubble` command alias is not routed to the flows handler in active cluster command dispatch, even though `:flows` and `:hubble` refer to the same Hubble network flows view.
2. Running `:ns -A` or `:ns --all-namespaces` parses the all-namespaces flag with an empty target argument, causing the `:ns` verb handler to treat it as a bare `:ns` (listing namespaces) instead of switching the workspace scope to all namespaces (`""`).

## Requirements
1. In `kaiscore/pkg/orchestrator/orchestrator.go`, route the `"hubble"` verb to the same handler as `"flows"` in `dispatchActiveClusterCommand` so `:hubble` and its flags (such as `--verdict` and `--limit`) execute identically to `:flows`.
2. In `kaiscore/pkg/orchestrator/tier0_verbs.go`, update the `:ns` verb handler so that when `cmd.allNamespaces` is true (from `-A` or `--all-namespaces`), it does not fall into the bare namespace-list branch even though `cmd.target` is empty; instead, it sets the workspace namespace to `""` (all namespaces) via `o.SetNamespace("")` and renders the all-namespaces Pods view.

## Public API & CLI Contracts
- `(*Orchestrator).Dispatch(ctx, engine.Action{Kind: engine.ActionCLI, Input: ...}, ...)`: 
  - `":hubble"` dispatches to the flows view with `TableMeta.ViewKey == "flows"` and returns flow rows (e.g. verdict `"DROPPED"`).
  - `":hubble --verdict DROPPED --limit 15"` forwards the active workspace namespace, `Verdict: "DROPPED"`, and `Limit: 15` in `engine.FlowQuery` and returns a view with `TableMeta.ViewKey == "flows"`.
  - `":ns"` (bare) lists namespaces (`TableMeta.GVR == engine.GVRNamespaces`) without modifying `orch.Workspace().Namespace`.
  - `":ns -A"` and `":ns --all-namespaces"` set `orch.Workspace().Namespace` to `""` and return the Pods table view (`TableMeta.GVR == engine.GVRPods`) across all namespaces with a title containing `"all namespaces"`.
  - `":ns <name>"` (e.g. `":ns kube-system"`) continues to set `orch.Workspace().Namespace` to `<name>`.

## Edge Cases
- Bare `:ns` with no target and no `-A`/`--all-namespaces` flag must remain read-only and must not mutate the active workspace namespace.
- Switching to a specific namespace (e.g. `:ns kube-system`) and then running `:ns --all-namespaces` must clear the workspace namespace back to `""` and list pods across all namespaces.
- Flags passed after `:hubble` (`--verdict`, `--limit`, etc.) must be parsed and applied to the resulting `FlowQuery` identically to `:flows`.

## Acceptance Criteria
- `:hubble` and `:hubble --verdict DROPPED --limit 15` return `TableMeta.ViewKey == "flows"` with matching flow rows and `FlowQuery` fields.
- Bare `:ns` lists namespaces (`engine.GVRNamespaces`) without changing `Workspace().Namespace`.
- `:ns -A` and `:ns --all-namespaces` switch `Workspace().Namespace` to `""` and return all-namespaces pods (`engine.GVRPods`, title containing `"all namespaces"`).

## Target Scope
- `kaiscore/pkg/orchestrator/orchestrator.go`
- `kaiscore/pkg/orchestrator/tier0_verbs.go`
