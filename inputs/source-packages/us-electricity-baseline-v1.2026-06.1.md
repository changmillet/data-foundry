# U.S. Electricity Baseline `v1.2026-06.1` — Source Package Manifest

- **Registry ID**: `us-electricity-baseline-v1-2026-06-1` (see `docs/file-location-registry.json`)
- **Publisher**: Federal LCA Commons (NETL / U.S. EPA / NREL)
- **Repository**: `Federal_LCA_Commons/US_electricity_baseline`
- **Release Version**: `1.2026-06.1` (`2026-09-29`, 2023 electricity data)
- **Exact Upstream Commit**: `ac82eb31179a3a59196b8b30bd06e39e593b0261`
- **Format**: openLCA JSON-LD
- **Local Untracked Archive**: `.foundry/workspaces/uslci-fusion-20261205/openlca/dl/elci_baseline_jsonld.zip`
- **Archive Bytes**: `25,604,495`
- **Archive SHA-256**: `ad72866d7eb7b007238b5ad0db69731f3f8af8fa4dc101f69408dbf74486fbe8`
- **Associated Task**: `tasks/active/uslci-upgrade-20261205.md` (`tiangong-lca/foundry#345`)

## Package Inventory & Bridge Transitive Closure

- Full repository inventory: `959` processes, `2,301` flows, `27` sources, `9` actors, `38` flow_properties, `32` unit_groups, `92` locations, `3` dq_systems, `143` product_systems.
- UUID overlap with USLCI `v1.2026-09.0` processes: `0`; flow UUID overlap: `1,245`.
- Exact `USLCI to US Electricity Baseline` bridge resolution: **`27 / 27` unique name-matched providers**.
- Selected import universe (transitive `defaultProvider` closure of the 27 bridges):
  - **`614` processes** (`414` `UNIT_PROCESS`, `200` `LCI_RESULT`)
  - **`296,428` exchanges** (`107` processes exceed `1,000` exchanges; max `2,150`)
  - **`287` internal eLCI cut-off product inputs** (documented as upstream cut-offs)
  - **`5` UUIDs overlap** with the legacy `17` `v1.2025-06.0` 1-exchange library shells (overwritten in place with full inventories); the other `12` legacy shells are deletion candidates.
  - Uses `2,191` elementary flows (`948` not present in USLCI `v1.2026-09.0`).

## Reproduce Download

```bash
B="https://www.lcacommons.gov/lca-collaboration/ws/public"
tok=$(curl -sSL "$B/download/json/prepare/Federal_LCA_Commons/US_electricity_baseline")
curl -sSL -o elci_baseline_v1.2026-06.1_jsonld.zip "$B/download/json/$tok"
shasum -a 256 elci_baseline_v1.2026-06.1_jsonld.zip
# Expected commit: ac82eb31179a3a59196b8b30bd06e39e593b0261
```
