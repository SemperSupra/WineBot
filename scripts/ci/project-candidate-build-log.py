"""Bounded public dependency diagnostics; never print raw build commands/logs."""
import re
import sys
from pathlib import Path

tail = Path(sys.argv[1]).read_text(errors="replace")[-262144:]
patterns = {
    "apt_missing_package": r"Unable to locate package ([A-Za-z0-9.+:~-]{1,100})",
    "apt_missing_version": r"Version '([A-Za-z0-9.+:~_-]{1,100})' for '([A-Za-z0-9.+:~-]{1,100})' was not found",
    "apt_no_candidate": r"Package '([A-Za-z0-9.+:~-]{1,100})' has no installation candidate",
    "pip_no_distribution": r"No matching distribution found for ([A-Za-z0-9_.+<>=!~,-]{1,160})",
    "curl_failure": r"curl: \(([0-9]{1,3})\)",
    "command_exit": r"exit code: ([0-9]{1,3})",
    "dockerfile_line": r"(base\.Dockerfile|Dockerfile):([0-9]{1,5})",
}
rows = []
for category, pattern in patterns.items():
    for match in re.finditer(pattern, tail):
        rows.append((category, ",".join(match.groups())))
for category, detail in list(dict.fromkeys(rows))[-20:]:
    print(f"WINE11_CANDIDATE_BUILD category={category} detail={detail}")
for marker, phrase in {
    "dns_resolution": "Temporary failure resolving",
    "checksum_failure": "checksum mismatch",
    "storage_exhausted": "No space left on device",
    "permission_failure": "Permission denied",
}.items():
    if phrase.lower() in tail.lower():
        print(f"WINE11_CANDIDATE_BUILD category={marker}")
