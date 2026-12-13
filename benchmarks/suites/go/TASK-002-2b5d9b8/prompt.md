# Enable Live Watch Refresh for Namespaces and Watchable Resource Tables in TUI

## Problem Context

Resource list views in the TUI (`internal/tui/`) rely on live Kubernetes watch notifications to refresh table contents automatically when cluster state changes. Currently, live watch subscription and refresh handling does not cover the namespaces resource table (`:ns`) or other watchable resource tables beyond a restricted subset, nor does it consistently resolve fallback watch targets when table metadata is absent or re-arm watches after returning from mutation confirmation flows.

As a result, cluster-scoped tables such as namespaces (`:ns`) and PersistentVolumes (`:pv`) fail to display the `● LIVE` indicator, fail to subscribe to cluster-scoped watch notifications, and remain stale when resources change state—for example, leaving a deleted namespace stuck as `Terminating` in the table after it has been removed from the cluster. At the same time, sensitive resources (`v1/secrets`) must remain excluded from live watch subscriptions.

## Requirements

1. **Enable live watch on watchable resource list tables**: Any `engine.ViewSpec` with `Kind == engine.ViewDynamicTable` and `SubMode == engine.ViewSubModeResourceList` whose target resource is watchable—including `engine.GVRNamespaces` (`v1/namespaces`) and `engine.GVRPersistentVolumes` (`v1/persistentvolumes`), as well as existing watchable tables—must activate live watch mode when `tui.Options.WatchNotifier` is configured.
2. **Exclude `v1/secrets` from live watch**: Resource list tables targeting `engine.GVRSecrets` (`v1/secrets`, such as `:sec`) must remain non-live. The TUI must not subscribe to `WatchNotifier` for `engine.GVRSecrets` and must not display the `● LIVE` indicator while viewing secrets.
3. **Use cluster-scoped watch targets for cluster-scoped resources**: When subscribing to `WatchNotifier.Subscribe(ctx, gvr, ns)` for cluster-scoped GVRs (including `engine.GVRNamespaces`, `engine.GVRNodes`, and `engine.GVRPersistentVolumes`), the `ns` argument must be the empty string `""`, regardless of the active workspace namespace.
4. **Refresh table contents on debounced watch notifications**: When an active watch subscription emits an event, the TUI must honor `tui.Options.WatchDebounce`, trigger a refresh dispatch of the active resource table, and update the rendered view with the latest rows (for example, removing a previously `Terminating` namespace row once it is deleted).
5. **Render the live status indicator accurately**: Active live-watched resource tables must include the exact observable phrase `● LIVE` in the rendered output (`tui.SanitizeMultiline(m.View().Content)`). Non-live views (including `v1/secrets`) must omit `● LIVE`.
6. **Re-arm live watch when returning from confirmation views**: After triggering a resource deletion from a watchable resource table (for example, pressing `D` on a namespace row in `:ns` to open `engine.ViewDiffConfirmation` / `engine.ViewSubModeDiffConfirm`, confirming with `a` to dispatch `engine.ActionConfirm` and reach `ConfirmOutcome == "applied"`, and pressing `Esc` to return to `:ns`), the TUI must refresh the resource table, display `● LIVE`, and re-arm the live watch subscription so subsequent watch events continue to refresh the table.
7. **Support fallback watch target resolution when `TableMeta` is `nil`**: If a resource list `engine.ViewSpec` has `TableMeta == nil`, the TUI must derive the `(engine.GVR, namespace)` watch target from the active TUI command:
   - `:ns` (no arguments) resolves to `(engine.GVRNamespaces, "")`.
   - `:no` resolves to `(engine.GVRNodes, "")`.
   - `:ns <namespace>` (for example, `:ns prod`) resolves to `(engine.GVRPods, "<namespace>")`.
8. **Cancel superseded and exited watch subscriptions**: Switching from a live-watched table to another view (including navigating from `:pv` to `:sec`) or quitting the TUI (`q`) must cancel the previous subscription context so no stale subscribers remain active.

## Public API & CLI Contracts

No new CLI flags or binary version strings are introduced by this change. The required public Go API, TUI commands, keybindings, resource versions, and observable output phrases are:

- **TUI Model & Options (`internal/tui`)**:
  - `tui.Model` with methods `Init() tea.Cmd`, `Update(tea.Msg) (tea.Model, tea.Cmd)`, `View()`, and `ActiveView() *engine.ViewSpec`.
  - `tui.NewModel(tui.Options)` accepting `Dispatcher`, `InitialView`, `AutoRefreshInterval`, `WatchNotifier`, and `WatchDebounce`.
  - `tui.SanitizeMultiline(string) string` used to inspect plain-text rendered view content.
- **Watch Notifier Interface Contract**:
  - `Subscribe(ctx context.Context, gvr engine.GVR, ns string) <-chan struct{}` must be invoked with the resolved `engine.GVR` and namespace string (`""` for cluster-scoped resources, or the target namespace for namespaced resources).
  - `WatchVersion(gvr engine.GVR, ns string) uint64` remains compatible with the watch notifier contract.
- **Engine Types & Constants**:
  - GVRs: `engine.GVR`, `engine.GVRNamespaces` (`v1` / `namespaces`), `engine.GVRNodes` (`v1` / `nodes`), `engine.GVRPersistentVolumes` (`v1` / `persistentvolumes`), `engine.GVRPods` (`v1` / `pods`), and `engine.GVRSecrets` (`v1` / `secrets`).
  - View kinds and submodes: `engine.ViewSpec` (`Kind`, `SubMode`, `Title`, `Tier`, `Columns`, `Rows`, `TableMeta`, `Target`, `PendingConfirmation`, `ConfirmOutcome`, `AuditID`), `engine.ViewDynamicTable`, `engine.ViewDiffConfirmation`, `engine.ViewSubModeResourceList`, `engine.ViewSubModeDiffConfirm`, `engine.TableMetadata` (`GVR`, `Namespace`), `engine.TableRow`, and `engine.ResourceRef`.
  - Confirmation workflow types: `engine.Action`, `engine.ActionConfirm`, `engine.PolicyPropose`, and `engine.PendingConfirmation`.
- **TUI Commands & Keybindings**:
  - `:ns` — list namespaces (cluster-scoped).
  - `:ns <namespace>` — switch/view pods in `<namespace>` (namespaced).
  - `:no` — list nodes (cluster-scoped).
  - `:pv` — list PersistentVolumes (cluster-scoped).
  - `:sec` — list secrets (excluded from live watch).
  - `:delete <target>` — initiated via `D` on a selected resource row; confirmed via `a`; dismissed back to the resource table via `Esc`.
  - `q` — quit the TUI and cancel active watch subscriptions.
- **Exact Observable Output Phrases**:
  - `● LIVE` — displayed in rendered output when live watch is active on a watchable resource table, and absent when viewing `v1/secrets`.
  - `Terminating` — visible in `:ns` while a namespace is terminating and absent once a post-deletion watch notification refreshes the table.
  - `applied` — `ConfirmOutcome` value on `engine.ViewSpec` after confirming deletion.

## Edge Cases

- **Non-empty workspace namespace with cluster-scoped tables**: When the active workspace namespace is set (for example, `prod` or `default`) and the user views a cluster-scoped table (`:ns`, `:no`, or `:pv`), the watch subscription must pass `""` as the namespace rather than the workspace namespace.
- **Disambiguating `:ns` vs. `:ns <namespace>` when `TableMeta` is `nil`**: Bare `:ns` lists cluster-scoped namespaces and must subscribe to `(engine.GVRNamespaces, "")`. Parameterized `:ns <namespace>` (such as `:ns prod`) targets pods in that namespace and must subscribe to `(engine.GVRPods, "<namespace>")` rather than subscribing to namespaces.
- **Navigating from a live table to `v1/secrets`**: When transitioning directly from a live-watched table (such as `:pv`) to `:sec` (`engine.GVRSecrets`), the active watch subscription from the prior table must be canceled so the active subscriber count drops to zero, the total subscription count does not increase, and `● LIVE` disappears from the view.
- **Delete confirmation lifecycle on `:ns`**: When navigating past the synthetic `"all"` row to a namespace row, opening the delete confirmation view (`D`), applying the deletion (`a`), and pressing `Esc` to return to `:ns`, the returned table may initially show the namespace as `Terminating`. The watch subscription must be re-armed on return with `(engine.GVRNamespaces, "")` so that a subsequent cluster delete notification refreshes the table and removes the deleted namespace row.
- **Missing `TableMeta` on `ViewSpec`**: Resource list views returned with `TableMeta == nil` must not panic or silently drop live watch support when the active command maps to a known watchable resource (`:ns`, `:no`, `:ns <namespace>`).
- **Debounced notifications and subscription teardown**: Watch notifications must be debounced using `WatchDebounce` before dispatching a table refresh, and quitting the model (`q`) must cancel the watch context cleanly without leaking goroutines or leaving subscribers registered.

## Acceptance Criteria

- Opening `:ns` with a `WatchNotifier` configured displays `● LIVE`, registers exactly 1 active watch subscription targeting `(engine.GVRNamespaces, "")`, and removes a `Terminating` namespace row from the rendered view after a watch notification triggers a debounced refresh.
- Deleting a namespace from `:ns` via `D` then `a` (yielding `ConfirmOutcome == "applied"`) and returning via `Esc` refreshes `:ns`, displays `● LIVE`, arms a watch subscription targeting `(engine.GVRNamespaces, "")`, and removes the `Terminating` namespace row once a subsequent watch notification arrives.
- Opening `:pv` displays `● LIVE` and subscribes to `(engine.GVRPersistentVolumes, "")` even when the workspace has a non-empty active namespace.
- Navigating from `:pv` to `:sec` (`engine.GVRSecrets`) removes `● LIVE`, cancels the prior watch subscription so active subscribers equal `0`, and does not create any new watch subscription.
- When a resource list `engine.ViewSpec` has `TableMeta == nil`, fallback watch target resolution subscribes to `(engine.GVRNamespaces, "")` for `:ns`, `(engine.GVRNodes, "")` for `:no`, and `(engine.GVRPods, "prod")` for `:ns prod`.
- Existing TUI navigation, mutation hotkeys, and live watch lifecycle behaviors continue to function without regressions, and quitting (`q`) cleans up active watch subscriptions.

## Target Scope

- `internal/tui/`

Keep edits minimal and focused on production code within `internal/tui/`. Do not modify unrelated documentation, lockfiles, or dependency manifests.
