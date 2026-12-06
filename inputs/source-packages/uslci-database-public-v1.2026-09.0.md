# USLCI Database Public `v1.2026-09.0` — Source Package Manifest

- **Registry ID**: `uslci-source-package-v1-2026-09-0` (see `docs/file-location-registry.json`)
- **Publisher**: National Renewable Energy Laboratory (NREL), Federal LCA Commons
- **Repository**: `National_Renewable_Energy_Laboratory/USLCI_Database_Public`
- **Release Version**: `1.2026-09.0` (`2026-09-30`)
- **Exact Upstream Commit**: `fddfc1a7a6c93e1a71f457446df7813245c828e6`
- **Format**: openLCA JSON-LD (`schemaVersion: 3`, `repositoryClientVersion: 6`, `repositoryServerVersion: 5`)
- **Local Untracked Archive**: `.foundry/workspaces/uslci-fusion-20261205/openlca/dl/uslci_latest_jsonld.zip`
- **Archive Bytes**: `32,056,606`
- **Archive SHA-256**: `d1b354d11b757efecd8f456077744e83b9c74b4df0d99e18256bdd0335ac5009`
- **Associated Task**: `tasks/active/uslci-upgrade-20261205.md` (`tiangong-lca/foundry#345`)

## Contents & Delta vs `v1.2026-03.0`

| Entity Folder | `v1.2026-03.0` | `v1.2026-09.0` | Added | Removed | Changed | Unchanged |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `processes` | 1,341 | 1,434 | 112 | 19 | 525 | 797 |
| `flows` | 4,314 | 5,708 | 1,416 | 22 | 1,053 | 3,239 |
| `sources` | 557 | 477 | 24 | 104 | 0 | 453 |
| `actors` | 70 | 76 | 9 | 3 | 0 | 67 |
| `flow_properties` | 6 | 21 | 15 | 0 | 0 | 6 |
| `unit_groups` | 1 | 14 | 13 | 0 | 0 | 1 |
| `locations` | 317 | 314 | 1 | 4 | 0 | 313 |
| `dq_systems` | 0 | 2 | 2 | 0 | 0 | 0 |

- Process types in `v1.2026-09.0`: `1,408` `UNIT_PROCESS`, `26` `LCI_RESULT`.
- Added flows breakdown: `1,310` `ELEMENTARY_FLOW` (includes FEDEFL v1.4 biogenic carbon flows), `103` `PRODUCT_FLOW`, `3` `WASTE_FLOW`.
- Embedded electricity baseline library was removed upstream in `v1.2026-09.0` and replaced by `27` `Electricity Bridge; ...; USLCI to US Electricity Baseline` processes, linked to `inputs/source-packages/us-electricity-baseline-v1.2026-06.1.md`.
- Disconnected external bridge processes intentionally left cut-off in this task (documented only): `56` `USLCI to USEEIO`, `9` `USLCI to USFS`.

## Reproduce Download

```bash
B="https://www.lcacommons.gov/lca-collaboration/ws/public"
tok=$(curl -sSL "$B/download/json/prepare/National_Renewable_Energy_Laboratory/USLCI_Database_Public")
curl -sSL -o uslci_v1.2026-09.0_jsonld.zip "$B/download/json/$tok"
shasum -a 256 uslci_v1.2026-09.0_jsonld.zip
# Expected commit: fddfc1a7a6c93e1a71f457446df7813245c828e6
```
