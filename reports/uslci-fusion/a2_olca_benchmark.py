#!/usr/bin/env python3
"""Stage A2 / B6: Resumable openLCA IPC batch LCIA + key LCI benchmark runner.

Connects to local headless openLCA IPC server (default http://localhost:8095),
creates a temporary ProductSystem per process (PREFER_DEFAULTS, preferUnitProcesses=True),
computes TRACI 2.1 (all 10 categories) + IPCC (AR6-100, AR5-100, Gross Biogenic) + key LCI
elementary flow totals, disposes the result & deletes the temporary ProductSystem to keep
Derby small, and checkpoints every process in SQLite (WAL) before exporting CSV + JSON summary.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any
import urllib.request

KEY_LCI_FLOW_NAMES = {
    "carbon dioxide",
    "methane",
    "dinitrogen monoxide",
    "nitrous oxide",
    "sulfur dioxide",
    "nitrogen oxides",
    "particulate matter, <= 2.5um",
    "particulate matter, > 2.5um and <= 10um",
    "water",
    "water, fresh",
}


def rpc(url: str, method: str, params: Any, timeout: int = 600) -> Any:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    if "error" in data:
        raise RuntimeError(f"RPC {method} error: {data['error']}")
    return data.get("result")


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS olca_results (
            process_id TEXT PRIMARY KEY,
            process_name TEXT,
            process_type TEXT,
            library TEXT,
            ref_flow_id TEXT,
            ref_flow_name TEXT,
            ref_amount REAL,
            ref_unit TEXT,
            status TEXT,
            error TEXT,
            traci_json TEXT,
            ipcc_json TEXT,
            key_lci_json TEXT,
            total_lci_nonzero INTEGER,
            seconds REAL
        )
        """
    )
    con.commit()
    return con


def extract_key_lci(flow_values: list[dict[str, Any]]) -> tuple[dict[str, float], int]:
    """Summarize key elementary flow totals (signed: emission positive, resource negative in openLCA)."""
    totals: dict[str, float] = {}
    nonzero = 0
    for fv in flow_values:
        amt = float(fv.get("amount") or 0.0)
        if amt == 0.0:
            continue
        nonzero += 1
        fl = fv.get("enviFlow", {}).get("flow", {}) if "enviFlow" in fv else fv.get("flow", {})
        fname = (fl.get("name") or "").strip()
        fcat = (fl.get("category") or "").strip()
        low = fname.lower()
        key = None
        if low == "carbon dioxide":
            if "emission/air" in fcat.lower():
                key = "CO2_air_kg"
            elif "resource" in fcat.lower():
                key = "CO2_resource_kg"
        elif low.startswith("carbon dioxide,") and "biogenic" in low and "emission/air" in fcat.lower():
            key = "CO2_biogenic_air_kg"
        elif low == "methane" and "emission/air" in fcat.lower():
            key = "CH4_air_kg"
        elif low in ("dinitrogen monoxide", "nitrous oxide") and "emission/air" in fcat.lower():
            key = "N2O_air_kg"
        elif low == "sulfur dioxide" and "emission/air" in fcat.lower():
            key = "SO2_air_kg"
        elif low == "nitrogen oxides" and "emission/air" in fcat.lower():
            key = "NOx_air_kg"
        elif "particulate matter" in low and "2.5" in low and "emission/air" in fcat.lower():
            key = "PM25_air_kg"
        elif low.startswith("water") and "resource" in fcat.lower():
            key = "Water_resource_kg"
        if key:
            totals[key] = totals.get(key, 0.0) + amt
    return totals, nonzero


def compute_one(
    url: str,
    pid: str,
    traci_id: str,
    ipcc_id: str,
) -> dict[str, Any]:
    t0 = time.time()
    p = rpc(url, "data/get", {"@type": "Process", "@id": pid})
    qref = next((e for e in p.get("exchanges", []) if e.get("isQuantitativeReference")), None)
    rec: dict[str, Any] = {
        "process_id": pid,
        "process_name": p.get("name", ""),
        "process_type": p.get("processType", ""),
        "library": p.get("library") or "",
        "ref_flow_id": (qref.get("flow") or {}).get("@id", "") if qref else "",
        "ref_flow_name": (qref.get("flow") or {}).get("name", "") if qref else "",
        "ref_amount": float(qref.get("amount") or 0.0) if qref else 0.0,
        "ref_unit": (qref.get("unit") or {}).get("name", "") if qref else "",
        "status": "ok",
        "error": "",
        "traci": {},
        "ipcc": {},
        "key_lci": {},
        "total_lci_nonzero": 0,
    }
    sys_id = None
    try:
        sysref = rpc(
            url,
            "data/create/system",
            {
                "process": {"@type": "Process", "@id": pid},
                "config": {"providerLinking": "PREFER_DEFAULTS", "preferUnitProcesses": True},
            },
        )
        sys_id = sysref["@id"]

        # 1. TRACI 2.1 + total LCI flows (USE_DEFAULT_ALLOCATION matches USLCI official methodology)
        res = rpc(
            url,
            "result/calculate",
            {
                "target": {"@type": "ProductSystem", "@id": sys_id},
                "impactMethod": {"@type": "ImpactMethod", "@id": traci_id},
                "allocation": "USE_DEFAULT_ALLOCATION",
            },
        )
        rid = res["@id"]
        try:
            while not rpc(url, "result/state", {"@id": rid}).get("isReady"):
                time.sleep(0.1)
            for item in rpc(url, "result/total-impacts", {"@id": rid}) or []:
                ic = item.get("impactCategory", {})
                rec["traci"][ic.get("name", "")] = float(item.get("amount") or 0.0)
            flows = rpc(url, "result/total-flows", {"@id": rid}) or []
            rec["key_lci"], rec["total_lci_nonzero"] = extract_key_lci(flows)
        finally:
            rpc(url, "result/dispose", {"@id": rid})

        # 2. IPCC (AR6-100 / AR5-100 / Gross Biogenic)
        res2 = rpc(
            url,
            "result/calculate",
            {
                "target": {"@type": "ProductSystem", "@id": sys_id},
                "impactMethod": {"@type": "ImpactMethod", "@id": ipcc_id},
                "allocation": "USE_DEFAULT_ALLOCATION",
            },
        )
        rid2 = res2["@id"]
        try:
            while not rpc(url, "result/state", {"@id": rid2}).get("isReady"):
                time.sleep(0.1)
            for item in rpc(url, "result/total-impacts", {"@id": rid2}) or []:
                ic = item.get("impactCategory", {})
                rec["ipcc"][ic.get("name", "")] = float(item.get("amount") or 0.0)
        finally:
            rpc(url, "result/dispose", {"@id": rid2})
    except Exception as exc:
        rec["status"] = "error"
        rec["error"] = str(exc)[:500]
    finally:
        if sys_id:
            try:
                rpc(url, "data/delete", {"@type": "ProductSystem", "@id": sys_id})
            except Exception:
                pass
    rec["seconds"] = round(time.time() - t0, 3)
    return rec


def export_csv(con: sqlite3.Connection, csv_path: Path, summary_path: Path) -> None:
    rows = con.execute("SELECT * FROM olca_results ORDER BY process_id").fetchall()
    traci_cats: set[str] = set()
    ipcc_cats: set[str] = set()
    lci_keys: set[str] = set()
    parsed = []
    for r in rows:
        tr = json.loads(r[10] or "{}")
        ip = json.loads(r[11] or "{}")
        lc = json.loads(r[12] or "{}")
        traci_cats.update(tr.keys())
        ipcc_cats.update(ip.keys())
        lci_keys.update(lc.keys())
        parsed.append((r, tr, ip, lc))

    tcols = sorted(traci_cats)
    icols = sorted(ipcc_cats)
    lcols = sorted(lci_keys)
    headers = [
        "process_id",
        "process_name",
        "process_type",
        "library",
        "ref_flow_id",
        "ref_flow_name",
        "ref_amount",
        "ref_unit",
        "status",
        "error",
        "total_lci_nonzero",
        "seconds",
    ] + [f"TRACI:{c}" for c in tcols] + [f"IPCC:{c}" for c in icols] + [f"LCI:{c}" for c in lcols]

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for r, tr, ip, lc in parsed:
            w.writerow(
                [r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[13], r[14]]
                + [tr.get(c, "") for c in tcols]
                + [ip.get(c, "") for c in icols]
                + [lc.get(c, "") for c in lcols]
            )

    ok_cnt = sum(1 for r, _, _, _ in parsed if r[8] == "ok")
    err_cnt = sum(1 for r, _, _, _ in parsed if r[8] != "ok")
    nonzero_gwp = sum(1 for r, tr, _, _ in parsed if r[8] == "ok" and abs(tr.get("Global warming", 0.0)) > 0)
    summary = {
        "total_rows": len(parsed),
        "ok": ok_cnt,
        "error": err_cnt,
        "nonzero_traci_gwp": nonzero_gwp,
        "traci_categories": tcols,
        "ipcc_categories": icols,
        "key_lci_columns": lcols,
        "csv_path": str(csv_path),
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8095")
    ap.add_argument("--universe-file", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--tag", default="03")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    db_path = out_dir / f"olca_baseline_{args.tag}.sqlite"
    csv_path = out_dir / f"olca_baseline_{args.tag}.csv"
    summary_path = out_dir / f"olca_baseline_{args.tag}_summary.json"

    methods = {m["name"]: m["@id"] for m in rpc(args.url, "data/get/descriptors", {"@type": "ImpactMethod"})}
    traci_id = methods["TRACI 2.1"]
    ipcc_id = methods["IPCC"]

    ids = [l.strip() for l in Path(args.universe_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.limit > 0:
        ids = ids[: args.limit]

    con = init_db(db_path)
    done = {r[0] for r in con.execute("SELECT process_id FROM olca_results WHERE status='ok'").fetchall()}
    todo = [i for i in ids if i not in done]
    print(f"[olca-{args.tag}] total={len(ids)} already_ok={len(done)} todo={len(todo)}", flush=True)

    t_start = time.time()
    for idx, pid in enumerate(todo, 1):
        rec = compute_one(args.url, pid, traci_id, ipcc_id)
        con.execute(
            """
            INSERT OR REPLACE INTO olca_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                rec["process_id"],
                rec["process_name"],
                rec["process_type"],
                rec["library"],
                rec["ref_flow_id"],
                rec["ref_flow_name"],
                rec["ref_amount"],
                rec["ref_unit"],
                rec["status"],
                rec["error"],
                json.dumps(rec["traci"], ensure_ascii=False),
                json.dumps(rec["ipcc"], ensure_ascii=False),
                json.dumps(rec["key_lci"], ensure_ascii=False),
                rec["total_lci_nonzero"],
                rec["seconds"],
            ),
        )
        if idx % 20 == 0 or idx == len(todo):
            con.commit()
            elapsed = time.time() - t_start
            rate = idx / max(elapsed, 0.001)
            eta = (len(todo) - idx) / max(rate, 0.001)
            print(
                f"[olca-{args.tag}] {idx}/{len(todo)} (total ok={len(done)+idx}) rate={rate:.2f}/s eta={eta/60:.1f}m last={rec['status']} ({rec['seconds']}s)",
                flush=True,
            )

    con.commit()
    export_csv(con, csv_path, summary_path)
    print(f"[olca-{args.tag}] DONE -> {csv_path} & {summary_path}", flush=True)


if __name__ == "__main__":
    main()
