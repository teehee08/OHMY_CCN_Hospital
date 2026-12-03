"""Collect 2024 hospital demand and SNF turnover evidence for the Brooklyn network."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parent
NETWORK = ROOT / "nyc_data/brooklyn_2024/network.json"
OUTPUT = ROOT / "outputs/brooklyn-2024-turnover/sources"
SPARCS = "https://health.data.ny.gov/resource/sf4k-39ay.json"
HCRIS = "https://data.cms.gov/sites/default/files/2026-10/0f2b9acd-7ed2-4984-b0d7-6ec003493c1c/CostReportsnf_Final_24.csv"
PAC = "https://data.cms.gov/sites/default/files/2026-07/aef4ec54-f674-41a1-9abb-b10e084910ab/RY26_PACPUF_SNF_2024_main_S.csv"
POS = "https://data.cms.gov/sites/default/files/2025-01/b5fb8b31-8e6e-41d0-8d73-8da1e2185ee2/PQWB.POSQ.OTHER.DATA.DEC24.csv"
HCRIS_FIELDS = {
    "hcris_admissions_2024": "SNF Admissions Total",
    "hcris_discharges_2024": "SNF Discharges Total",
    "hcris_occupied_days_2024": "Total Days Total",
    "hcris_available_days_2024": "Total Bed Days Available",
    "hcris_snf_available_days_2024": "SNF Bed Days Available",
    "hcris_snf_beds_2024": "SNF Number of Beds",
}


def fetch(url):
    with urlopen(url, timeout=45) as response:
        return response.read()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def facility_rows(raw, id_field, ids, fields, *, encoding="utf-8-sig", query=None):
    rows = {}
    for row in csv.DictReader(io.StringIO(raw.decode(encoding), newline="")):
        facility = row[id_field].strip()
        if facility not in ids or (query is not None and not query(row)):
            continue
        if facility in rows:
            raise ValueError(f"Multiple matching records for {facility} in {id_field}")
        rows[facility] = {key: row[key].strip() for key in (id_field, *fields)}
    return rows


def integer(value):
    return int(value) if value not in ("", "*") else None


def number(value):
    return float(value) if value not in ("", "*") else None


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def build(output, *, network_path=NETWORK):
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError("Choose an empty output directory for this source snapshot")
    network_path = Path(network_path).resolve()
    network_raw = network_path.read_bytes()
    network = json.loads(network_raw)
    hospital_ids = {row["id"] for row in network["hospitals"]}
    snf_ids = {row["id"] for row in network["snfs"]}
    if len(hospital_ids) != 13 or len(snf_ids) != 40 or not all(s.isdigit() for s in hospital_ids | snf_ids):
        raise ValueError("Expected the existing 13 hospital PFIs and 40 SNF CCNs")
    hospitals_sql = ",".join(f"'{i}'" for i in sorted(hospital_ids))
    sparcs_query = SPARCS + "?" + urlencode({
        "$select": "permanent_facility_id,patient_disposition,count(*) as discharge_count",
        "$where": f"hospital_county='Kings' and permanent_facility_id in ({hospitals_sql})",
        "$group": "permanent_facility_id,patient_disposition",
        "$order": "permanent_facility_id,patient_disposition",
        "$limit": 10000,
    })
    urls = {"sparcs": sparcs_query, "hcris": HCRIS, "pac": PAC, "pos": POS}
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        payloads = dict(zip(urls, pool.map(fetch, urls.values())))

    sparcs = json.loads(payloads["sparcs"])
    discharges = defaultdict(Counter)
    for row in sparcs:
        hospital = row["permanent_facility_id"]
        disposition = row.get("patient_disposition")
        if hospital not in hospital_ids or disposition in discharges[hospital]:
            raise ValueError("Unexpected hospital or duplicate disposition in SPARCS aggregation")
        discharges[hospital][disposition] = int(row["discharge_count"])
    if set(discharges) != hospital_ids or not all(group["Skilled Nursing Home"] > 0 for group in discharges.values()):
        raise ValueError("SPARCS aggregation does not cover the model network")

    hcris = facility_rows(payloads["hcris"], "Provider CCN", snf_ids,
                         ("Fiscal Year Begin Date", "Fiscal Year End Date", "SNF Average Length of Stay Total",
                          *HCRIS_FIELDS.values()))
    pac = facility_rows(payloads["pac"], "PRVDR_ID", snf_ids,
                       ("YEAR", "YEAR_TYPE", "STATE", "SMRY_CTGRY", "SRVC_CTGRY", "TOT_EPSD_STAY_CNT", "TOT_SRVC_DAYS"),
                       query=lambda row: (row["YEAR"], row["YEAR_TYPE"], row["STATE"], row["SMRY_CTGRY"], row["SRVC_CTGRY"])
                       == ("2024", "FY", "NY", "PROVIDER", "SNF"))
    pos = facility_rows(payloads["pos"], "PRVDR_NUM", snf_ids,
                       ("CRTFD_BED_CNT", "BED_CNT", "STATE_CD", "PRVDR_CTGRY_CD"), encoding="cp1252")
    if set(pac) != snf_ids or set(pos) != snf_ids:
        raise ValueError("CMS Original Medicare and POS records must cover all 40 facilities")

    hospitals = [{"hospital_id": hospital["id"], "name": hospital["name"],
                  "annual_all_discharges": sum(discharges[hospital["id"]].values()),
                  "annual_to_snf": discharges[hospital["id"]]["Skilled Nursing Home"]}
                 for hospital in network["hospitals"]]
    facilities = []
    for facility in network["snfs"]:
        snf = facility["id"]
        cost = hcris.get(snf, {})
        period = [cost.get("Fiscal Year Begin Date"), cost.get("Fiscal Year End Date")]
        calendar_record = period == ["01/01/2024", "12/31/2024"]
        cost_values = {key: integer(cost[field]) if calendar_record else None for key, field in HCRIS_FIELDS.items()}
        stays = integer(pac[snf]["TOT_EPSD_STAY_CNT"])
        covered_days = integer(pac[snf]["TOT_SRVC_DAYS"])
        certified = integer(pos[snf]["CRTFD_BED_CNT"])
        if not stays or not covered_days or not certified or pos[snf]["PRVDR_CTGRY_CD"] != "02":
            raise ValueError(f"Incomplete positive 2024 Medicare or certification data for {snf}")
        if not cost:
            gap = "provider_absent_from_cost_report_puf"
        elif not calendar_record:
            gap = "cost_report_dates_do_not_match_calendar_2024"
        elif cost_values["hcris_admissions_2024"] is None or cost_values["hcris_discharges_2024"] is None:
            gap = "calendar_cost_report_turnover_fields_blank"
        else:
            gap = None
        facilities.append({"snf_id": snf, "name": facility["name"], "certified_beds": certified,
                           **cost_values, "hcris_report_period": period, "hcris_turnover_gap": gap,
                           "hcris_reported_snf_mean_los_days_2024":
                           number(cost["SNF Average Length of Stay Total"]) if calendar_record else None,
                           "pac_stays_fy2024": stays, "pac_covered_days_fy2024": covered_days,
                           "pac_covered_days_per_stay_fy2024": covered_days / stays})

    complete = [row for row in facilities if row["hcris_turnover_gap"] is None]
    provenance = {
        "network": {"file": (network_path.relative_to(ROOT).as_posix()
                             if network_path.is_relative_to(ROOT) else network_path.name),
                    "sha256": sha(network_raw), "use": "Facility ID and display-name scope for source collection."},
        "sparcs": {"landing": "https://health.data.ny.gov/Health/Hospital-Inpatient-Discharges-SPARCS-De-Identified/sf4k-39ay",
                   "period": "Calendar year 2024 (366 days)", "population": "All inpatient discharge encounters at the 13 Kings County PFIs",
                   "disposition": "Exact match Skilled Nursing Home, from any payer and to any receiving facility"},
        "hcris": {"landing": "https://data.cms.gov/provider-compliance/cost-reports/skilled-nursing-facility-cost-report",
                  "period": "Exact January 1 through December 31, 2024 reports only",
                  "fields": {**HCRIS_FIELDS, "hcris_reported_snf_mean_los_days_2024": "SNF Average Length of Stay Total"},
                  "population": "All-payer admissions and discharges of the reported SNF component, across all origins",
                  "bed_days_scope": "Total Days Total and Total Bed Days Available are whole-report values. SNF Bed Days Available is a separate component field.",
                  "stay_scope": "Provider-reported overall SNF average length of stay pools long and short stays. Patient-level hospital transfer stays are not observed."},
        "pac": {"landing": "https://data.cms.gov/provider-summary-by-type-of-service/medicare-post-acute-care-hospice/medicare-post-acute-care-utilization-skilled-nursing-facility-by-geography-and-provider",
                "period": "Federal fiscal year 2024 (October 2023 to September 2024, 366 days)",
                "population": "Original Medicare fee-for-service provider aggregate, all admission origins",
                "stay_scope": "TOT_SRVC_DAYS / TOT_EPSD_STAY_CNT measures covered days per reported stay, an aggregate proxy for post-acute stay duration."},
        "pos": {"landing": "https://catalog.data.gov/dataset/provider-of-services-file-quality-improvement-and-evaluation-system-2024-12-02",
                "period": "2024 Q4 provider certification snapshot", "fields": {"certified_beds": "CRTFD_BED_CNT"}},
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    for label, url in urls.items():
        provenance[label].update(download=url, sha256=sha(payloads[label]), bytes=len(payloads[label]))
    summary = {
        "hospital_count": len(hospitals), "snf_count": len(facilities),
        "hospital_annual_all_discharges": sum(row["annual_all_discharges"] for row in hospitals),
        "hospital_annual_to_any_snf": sum(row["annual_to_snf"] for row in hospitals),
        "hcris_exact_calendar_reports": sum(row["hcris_report_period"] == ["01/01/2024", "12/31/2024"] for row in facilities),
        "hcris_complete_turnover_reports": len(complete),
        "hcris_observed_admissions": sum(row["hcris_admissions_2024"] for row in complete),
        "hcris_observed_discharges": sum(row["hcris_discharges_2024"] for row in complete),
        "pac_stays_fy2024": sum(row["pac_stays_fy2024"] for row in facilities),
        "pac_covered_days_fy2024": sum(row["pac_covered_days_fy2024"] for row in facilities),
        "certified_beds_q4_2024": sum(row["certified_beds"] for row in facilities),
    }
    bundle = {"hospitals": hospitals, "snfs": facilities, "summary": summary, "provenance": provenance,
              "omissions": {"hcris_turnover": [{"snf_id": row["snf_id"], "name": row["name"],
                                               "reason": row["hcris_turnover_gap"], "reported_period": row["hcris_report_period"]}
                                              for row in facilities if row["hcris_turnover_gap"]],
                            "cross_source": ["Origin-hospital to receiving-SNF linkage and share entering the 40 facilities",
                                             "Admission-ready timestamps and dated SNF bed release events",
                                             "Openings allocable to these 13 hospitals and actual patient compatibility",
                                             "Patient-level all-payer post-acute stay distribution"]}}
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "public_source_rows.json", {"sparcs": sparcs, "hcris": hcris, "pac": pac, "pos": pos})
    write_json(output / "sources.json", bundle)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return bundle


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", type=Path, default=NETWORK)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    build(args.output_dir, network_path=args.network)
