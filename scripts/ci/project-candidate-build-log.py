"""Bounded public dependency diagnostics; never print raw build commands/logs."""
import re
import sys
from pathlib import Path

with Path(sys.argv[1]).open("rb") as handle:
    handle.seek(0, 2)
    handle.seek(max(0, handle.tell() - 262144))
    tail = handle.read(262144).decode("utf-8", errors="replace")
categories_only = sys.argv[2:] == ["--categories-only"]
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
categories = {category for category, _ in rows}
if not categories_only:
    for category, detail in list(dict.fromkeys(rows))[-20:]:
        print(f"WINE11_CANDIDATE_BUILD category={category} detail={detail}")
for marker, phrase in {
    "dns_resolution": "Temporary failure resolving",
    "checksum_failure": "checksum mismatch",
    "storage_exhausted": "No space left on device",
    "permission_failure": "Permission denied",
    "registry_pull_limit": "You have reached your pull rate limit",
}.items():
    if phrase.lower() in tail.lower():
        categories.add(marker)
        if not categories_only:
            print(f"WINE11_CANDIDATE_BUILD category={marker}")
if re.search(r"auth\.docker\.io/token[^\r\n]*\b429\b", tail, re.IGNORECASE):
    categories.add("registry_auth_http_429")
    if not categories_only:
        print("WINE11_CANDIDATE_BUILD category=registry_auth_http_429")
if categories_only:
    for category in sorted(categories or {"unknown"}):
        print(f"WINE11_CANDIDATE_BUILD category={category}")
