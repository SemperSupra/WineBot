"""Classify synthetic guest GUI discovery without emitting window titles or paths."""

import os
import stat

TITLE = "winebot-candidate-probe.txt"


def classify(status, listing):
    if status != 200:
        return "window_http_failure", None
    if not isinstance(listing, dict) or "error" not in listing:
        return "window_listing_invalid", None
    if listing["error"] is not None:
        return "window_listing_failed", None
    windows = listing.get("windows")
    if (not isinstance(windows, list) or type(listing.get("count")) is not int
            or listing["count"] != len(windows)):
        return "window_listing_invalid", None
    ids = set()
    titles = []
    for item in windows:
        if not isinstance(item, dict):
            return "window_listing_invalid", None
        identity, title = item.get("id"), item.get("title")
        if (not isinstance(identity, str) or not identity.isascii() or not identity.isdecimal()
                or identity in ids or not isinstance(title, str)):
            return "window_listing_invalid", None
        ids.add(identity)
        titles.append(title)
    matches = [title for title in titles if title.startswith(TITLE)]
    if len(matches) > 1:
        return "window_target_ambiguous", None
    if len(matches) == 1:
        return "window_target_ready", matches[0]
    if any(TITLE.removesuffix(".txt") in title for title in titles):
        return "window_target_title_variant", None
    if any(title in ("", "N/A") for title in titles):
        return "window_title_unresolved", None
    return "window_target_missing", None


def seed_status(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "window_seed_invalid"
            if source.read(6) != b"seed\n":
                return "window_seed_changed"
    except FileNotFoundError:
        return "window_seed_missing"
    except OSError:
        return "window_seed_invalid"
    return "window_seed_ready"


def self_test():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    def listing(*titles):
        return {"error": None, "count": len(titles), "windows": [
            {"id": str(i + 10), "title": title} for i, title in enumerate(titles)]}

    cases = (
        (200, listing(TITLE + " - Notepad"), "window_target_ready"),
        (200, listing(TITLE), "window_target_ready"),
        (503, listing(TITLE), "window_http_failure"),
        (200, {**listing(TITLE), "error": "synthetic failure"}, "window_listing_failed"),
        (200, {**listing(TITLE), "count": True}, "window_listing_invalid"),
        (200, {**listing(TITLE), "count": 2}, "window_listing_invalid"),
        (200, {"count": 1, "windows": [{"id": "1", "title": TITLE}]}, "window_listing_invalid"),
        (200, {"error": None, "count": 2, "windows": [{"id": "1", "title": TITLE}] * 2}, "window_listing_invalid"),
        (200, {"error": None, "count": 1, "windows": [{"id": "\u0661", "title": TITLE}]}, "window_listing_invalid"),
        (200, listing(TITLE, TITLE + " - Notepad"), "window_target_ambiguous"),
        (200, listing("Notepad - " + TITLE), "window_target_title_variant"),
        (200, listing(TITLE.removesuffix(".txt") + " - Notepad"), "window_target_title_variant"),
        (200, listing("N/A"), "window_title_unresolved"),
        (200, listing("Other"), "window_target_missing"),
        (200, listing(), "window_target_missing"),
    )
    count = 0
    for status, value, expected in cases:
        label, title = classify(status, value)
        if label != expected or (title is not None) != (expected == "window_target_ready"):
            raise ValueError("synthetic window classifier failed")
        count += 1
    with TemporaryDirectory() as root:
        path = Path(root) / "seed"
        def check(candidate, expected):
            nonlocal count
            if seed_status(candidate) != expected:
                raise ValueError("synthetic seed classifier failed")
            count += 1
        check(path, "window_seed_missing")
        path.write_bytes(b"seed\n")
        check(path, "window_seed_ready")
        alias = Path(root) / "alias"
        alias.symlink_to(path)
        check(alias, "window_seed_invalid")
        alias.unlink()
        os.link(path, alias)
        check(path, "window_seed_invalid")
        alias.unlink()
        path.write_bytes(b"seed\nextra")
        check(path, "window_seed_changed")
        path.unlink()
        os.mkfifo(path)
        check(path, "window_seed_invalid")
        check(Path(root), "window_seed_invalid")
    print(f"WB_SERVICE_WINDOW_SELF_TEST count={count} scope=synthetic")


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["--self-test"]:
        raise SystemExit(2)
    self_test()
