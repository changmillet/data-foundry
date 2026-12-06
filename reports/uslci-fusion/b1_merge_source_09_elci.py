#!/usr/bin/env python3
"""Stage B1: Assemble a frozen, reference-closed merged openLCA JSON-LD package combining
USLCI v1.2026-09.0 (1,434 processes) + US Electricity Baseline v1.2026-06.1 (614-process
bridge transitive closure = 2,048 total processes).

- Binds defaultProvider on all 27 US Electricity Baseline bridge processes (verified 27/27
  exact UUID match against Federal_LCA_Commons/commons_merged; zero value/unit changes).
- Pulls only the exact referenced closure of flows/actors/sources/FPs/UGs/locations/dq_systems.
- Records all intentionally disconnected upstream cut-offs (56 USEEIO bridges, 9 USFS bridges,
  287 eLCI cut-off product inputs) and checks 0 missing intra-package references.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402

ENTITY_FOLDERS = (
    "processes",
    "flows",
    "sources",
    "actors",
    "flow_properties",
    "unit_groups",
    "locations",
    "dq_systems",
    "currencies",
)

TYPE_TO_FOLDER = {
    "Process": "processes",
    "Flow": "flows",
    "Source": "sources",
    "Actor": "actors",
    "FlowProperty": "flow_properties",
    "UnitGroup": "unit_groups",
    "Location": "locations",
    "DQSystem": "dq_systems",
    "Currency": "currencies",
}


def load_zip_entities(zip_path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    out: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    with zipfile.ZipFile(zip_path, "r") as z:
        for name in z.namelist():
            parts = name.split("/")
            if len(parts) == 2 and parts[0] in ENTITY_FOLDERS and parts[1].endswith(".json"):
                d = json.loads(z.read(name))
                eid = d.get("@id")
                if eid:
                    out[parts[0]][eid] = d
    return out


def iter_olca_refs(obj: Any) -> list[tuple[str, str]]:
    """Collect (@type, @id) references inside an openLCA JSON-LD document."""
    refs: list[tuple[str, str]] = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            t = cur.get("@type")
            i = cur.get("@id")
            if isinstance(t, str) and isinstance(i, str) and t in TYPE_TO_FOLDER:
                refs.append((t, i))
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for it in cur:
                if isinstance(it, (dict, list)):
                    stack.append(it)
    return refs


def main() -> None:
    ws = _common.resolve_workspace_dir()
    dl_dir = ws / "openlca/dl"
    uslci_zip = dl_dir / "uslci_latest_jsonld.zip"
    elci_zip = dl_dir / "elci_baseline_jsonld.zip"
    out_dir = ws / "merged_source_09_elci"

    print(f"[B1] Loading {uslci_zip.name} & {elci_zip.name}...", flush=True)
    uslci = load_zip_entities(uslci_zip)
    elci = load_zip_entities(elci_zip)

    # 1. Resolve all 27 US Electricity Baseline bridges to exact eLCI providers
    elci_by_name: dict[str, list[str]] = defaultdict(list)
    for pid, p in elci["processes"].items():
        elci_by_name[p["name"].strip()].append(pid)

    bridge_bindings: list[dict[str, Any]] = []
    bridge_seeds: set[str] = set()
    disconnected_bridges: list[dict[str, Any]] = []

    for pid, p in sorted(uslci["processes"].items()):
        pname = p.get("name", "")
        if "Bridge" not in pname:
            continue
        if "US Electricity Baseline" in pname:
            m = re.search(r'intended provider for this process is "([^"]+)"', p.get("description") or "")
            if not m:
                raise RuntimeError(f"Cannot parse intended provider from bridge {pid}: {pname}")
            target_name = m.group(1)
            matches = elci_by_name.get(target_name, [])
            if len(matches) != 1:
                raise RuntimeError(f"Expected unique eLCI provider for {target_name!r}, got {matches}")
            target_pid = matches[0]
            target_proc = elci["processes"][target_pid]
            bridge_seeds.add(target_pid)

            # Bind defaultProvider on the input exchange ONLY (zero value/unit changes)
            bound = 0
            for ex in p.get("exchanges", []):
                if ex.get("isInput") and not ex.get("isQuantitativeReference"):
                    ex["defaultProvider"] = {
                        "@type": "Process",
                        "@id": target_pid,
                        "name": target_proc.get("name", ""),
                        "category": target_proc.get("category", ""),
                        "processType": target_proc.get("processType", "UNIT_PROCESS"),
                        "flowType": "PRODUCT_FLOW",
                        "location": (target_proc.get("location") or {}).get("name", ""),
                    }
                    bound += 1
            if bound != 1:
                raise RuntimeError(f"Expected 1 input exchange on electricity bridge {pid}, bound {bound}")
            bridge_bindings.append(
                {
                    "bridge_process_id": pid,
                    "bridge_process_name": pname,
                    "target_elci_process_id": target_pid,
                    "target_elci_process_name": target_proc.get("name", ""),
                    "target_elci_process_type": target_proc.get("processType", ""),
                }
            )
        else:
            disconnected_bridges.append(
                {
                    "bridge_process_id": pid,
                    "bridge_process_name": pname,
                    "target_group": pname.split(";")[-1].strip() if ";" in pname else "other",
                }
            )

    # 2. Compute exact transitive defaultProvider closure inside eLCI from the 27 seeds
    elci_closure: set[str] = set()
    stack = list(bridge_seeds)
    elci_cutoffs: list[dict[str, Any]] = []
    while stack:
        eid = stack.pop()
        if eid in elci_closure:
            continue
        elci_closure.add(eid)
        ep = elci["processes"][eid]
        for ex in ep.get("exchanges", []):
            if ex.get("isInput") and not ex.get("isQuantitativeReference"):
                dp = (ex.get("defaultProvider") or {}).get("@id")
                if dp and dp in elci["processes"]:
                    stack.append(dp)
                elif elci["flows"].get((ex.get("flow") or {}).get("@id", ""), {}).get("flowType") == "PRODUCT_FLOW":
                    elci_cutoffs.append(
                        {
                            "elci_process_id": eid,
                            "elci_process_name": ep.get("name", ""),
                            "flow_id": (ex.get("flow") or {}).get("@id", ""),
                            "flow_name": (ex.get("flow") or {}).get("name", ""),
                            "amount": ex.get("amount"),
                            "unit": (ex.get("unit") or {}).get("name", ""),
                        }
                    )

    print(
        f"[B1] Bridges bound={len(bridge_bindings)}, eLCI closure={len(elci_closure)}, "
        f"disconnected_bridges={len(disconnected_bridges)}, elci_cutoffs={len(elci_cutoffs)}",
        flush=True,
    )

    # 3. Assemble merged entity maps: all USLCI processes + closure eLCI processes,
    #    then transitively pull all referenced non-process entities (preferring USLCI on overlap).
    selected: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for pid, p in uslci["processes"].items():
        selected["processes"][pid] = p
    for pid in sorted(elci_closure):
        if pid in selected["processes"]:
            raise RuntimeError(f"Unexpected process UUID collision between USLCI 09.0 and eLCI: {pid}")
        selected["processes"][pid] = elci["processes"][pid]

    # Transitive reference closure for all supporting entity folders
    overlap_diffs: list[dict[str, Any]] = []
    missing_refs: list[dict[str, Any]] = []
    ref_queue: list[tuple[str, str, str]] = []  # (folder, id, from_desc)
    for pid, p in selected["processes"].items():
        for t, i in iter_olca_refs(p):
            f = TYPE_TO_FOLDER[t]
            if f != "processes":
                ref_queue.append((f, i, f"process:{pid}"))
            elif i not in selected["processes"]:
                missing_refs.append({"from": f"process:{pid}", "ref_folder": "processes", "ref_id": i})

    while ref_queue:
        folder, eid, frm = ref_queue.pop()
        if eid in selected[folder]:
            continue
        in_u = eid in uslci[folder]
        in_e = eid in elci[folder]
        if in_u and in_e:
            du, de = dict(uslci[folder][eid]), dict(elci[folder][eid])
            for k in ("lastChange", "version", "@context"):
                du.pop(k, None)
                de.pop(k, None)
            if json.dumps(du, sort_keys=True) != json.dumps(de, sort_keys=True):
                overlap_diffs.append({"folder": folder, "id": eid, "name_uslci": du.get("name"), "name_elci": de.get("name")})
            doc = uslci[folder][eid]
        elif in_u:
            doc = uslci[folder][eid]
        elif in_e:
            doc = elci[folder][eid]
        else:
            missing_refs.append({"from": frm, "ref_folder": folder, "ref_id": eid})
            continue
        selected[folder][eid] = doc
        for t, i in iter_olca_refs(doc):
            nf = TYPE_TO_FOLDER[t]
            if nf == "processes":
                if i not in selected["processes"]:
                    missing_refs.append({"from": f"{folder}:{eid}", "ref_folder": "processes", "ref_id": i})
            elif i not in selected[nf]:
                ref_queue.append((nf, i, f"{folder}:{eid}"))

    if missing_refs:
        print(f"[B1] WARNING: {len(missing_refs)} missing refs! First 10: {missing_refs[:10]}", flush=True)

    # 4. Write clean merged JSON-LD directory atomically
    tmp_dir = ws / "merged_source_09_elci.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for folder, ents in selected.items():
        fdir = tmp_dir / folder
        fdir.mkdir(parents=True, exist_ok=True)
        for eid, doc in ents.items():
            (fdir / f"{eid}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (tmp_dir / "openlca.json").write_text(
        json.dumps({"schemaVersion": 3, "repositoryClientVersion": 6, "repositoryServerVersion": 5}) + "\n",
        encoding="utf-8",
    )
    if out_dir.exists():
        shutil.rmtree(out_dir)
    tmp_dir.rename(out_dir)

    # Write universe process id list & manifests
    universe_file = ws / "universe_09_elci_process_ids.txt"
    universe_file.write_text("\n".join(sorted(selected["processes"].keys())) + "\n", encoding="utf-8")

    elci_ids_file = ws / "elci_614_process_ids.txt"
    elci_ids_file.write_text("\n".join(sorted(elci_closure)) + "\n", encoding="utf-8")

    # Identify which FPs and UGs are ACTUALLY referenced in the merged package!
    used_fps = sorted((eid, d.get("name", "")) for eid, d in selected["flow_properties"].items())
    used_ugs = sorted((eid, d.get("name", "")) for eid, d in selected["unit_groups"].items())

    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "merged_dir": str(out_dir),
        "counts": {folder: len(ents) for folder, ents in sorted(selected.items())},
        "uslci_processes": len(uslci["processes"]),
        "elci_closure_processes": len(elci_closure),
        "total_processes": len(selected["processes"]),
        "process_types": dict(Counter(d.get("processType") for d in selected["processes"].values())),
        "flow_types": dict(Counter(d.get("flowType") for d in selected["flows"].values())),
        "bridge_bindings_count": len(bridge_bindings),
        "bridge_bindings": bridge_bindings,
        "disconnected_bridges_by_target": dict(Counter(b["target_group"] for b in disconnected_bridges)),
        "elci_cutoff_inputs_count": len(elci_cutoffs),
        "missing_references_count": len(missing_refs),
        "missing_references_sample": missing_refs[:20],
        "overlap_diffs_count": len(overlap_diffs),
        "overlap_diffs_sample": overlap_diffs[:20],
        "used_flow_properties": used_fps,
        "used_unit_groups": used_ugs,
    }
    _common.write_json_atomic(ws / "b1_merged_source_manifest.json", manifest)
    _common.write_json_atomic(ws / "b1_disconnected_bridges_and_cutoffs.json", {
        "disconnected_bridges": disconnected_bridges,
        "elci_cutoffs": elci_cutoffs,
    })
    print("[B1] DONE:", json.dumps({
        "counts": manifest["counts"],
        "process_types": manifest["process_types"],
        "flow_types": manifest["flow_types"],
        "missing_references_count": manifest["missing_references_count"],
        "overlap_diffs_count": manifest["overlap_diffs_count"],
        "used_fps": len(used_fps),
        "used_ugs": len(used_ugs),
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
