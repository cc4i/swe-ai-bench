# Task: fix(tui): make [4] Blast Radius target the live cursor row and gate it to graph-indexed kinds

## Problem Context
- graph: add SupportsRef/DefaultBottomUp aligned with Builder.Build (group-checked)
- enrich: Blast Radius dispatches live-target :topo (:topo --bottom-up for leaf kinds)
  instead of kind-less ':dash topo <namespace>/<name>' (unknown kind error); hidden
  on topology views and unindexed kinds (events, namespaces, ...)
- engine/tui/orchestrator: Deep RCA uses ChipCommandDeepRCASelected expanded at click
  time against the cursor row
- dash: ':dash topo <target>' preserves -n and builds in the resolved namespace

## Affected Scope
- `internal/tui/`
- `kaiscore/pkg/engine/`
- `kaiscore/pkg/graph/`
- `kaiscore/pkg/orchestrator/`

## Expected Interface
Ensure compatibility with the following newly introduced public signatures:
- `func ExpandSelectedTargetCommand(cmd string, target *ResourceRef) string`: ExpandSelectedTargetCommand rewrites ChipCommandDeepRCASelected into a concrete query for target ("Explain issues for <resource>/<namespa...
- `func SupportsRef(ref engine.ResourceRef) bool`: SupportsRef reports whether ref is a resource kind indexed by Builder.Build.
- `func DefaultBottomUp(ref engine.ResourceRef) bool`: DefaultBottomUp reports whether blast-radius traversal for ref should default to bottom-up.

## Instructions
Implement the requested change cleanly, keep edits minimal and focused on production code, and avoid modifying unrelated documentation, lockfiles, or dependency manifests.
