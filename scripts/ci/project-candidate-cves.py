"""Fixed-field CVE diagnostics; never project raw image metadata or log text."""
import json
import re
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text())
if data.get("Metadata", {}).get("ImageID") != sys.argv[2]:
    raise SystemExit("scanner image identity mismatch")
rows = []
for result in data.get("Results", []):
    for vuln in result.get("Vulnerabilities") or []:
        ident = vuln.get("VulnerabilityID", "")
        package = vuln.get("PkgName", "")
        fixed = vuln.get("FixedVersion", "")
        severity = vuln.get("Severity", "")
        if not re.fullmatch(r"(?:CVE-[0-9]{4}-[0-9]{4,}|GHSA-[a-z0-9-]{14})", ident):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_.+:/@-]{1,160}", package):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_.+~,: /@-]{1,160}", fixed):
            continue
        if severity not in {"HIGH", "CRITICAL"}:
            continue
        rows.append({"id": ident, "package": package, "fixed_version": fixed, "severity": severity})
for row in sorted(rows, key=lambda item: (item["id"], item["package"]))[:100]:
    print("WINE11_CANDIDATE_CVE " + json.dumps(row, sort_keys=True))
print("WINE11_CANDIDATE_CVE_COUNT " + str(len(rows)))
