"""Validate immutable candidate subjects against independent Docker inspection."""
import json
import re
import sys
from pathlib import Path

source, runtime_id, instrumented_id, runtime_bytes, instrumented_bytes = sys.argv[1:]
assert re.fullmatch(r"[0-9a-f]{40}", source)
path = Path("/evidence/qualification.json")
assert path.stat().st_size <= 65536
report = json.loads(path.read_text())
assert report["schema"] == "winebot.candidate-images/1"
assert report["qualification"] == "pass"
assert report["source_revision"] == source
assert report["envelope"] == "single-operator-disposable-linux-oci"
assert report["wininspect_provider_bundled"] is False
assert report["hostile_actor_containment_qualified"] is False
assert report["physical_hardware_qualified"] is False
images = report["images"]
assert isinstance(images, list) and len(images) == 2
expected = {"runtime": (runtime_id, runtime_bytes), "instrumented": (instrumented_id, instrumented_bytes)}
assert {image["mode"] for image in images} == set(expected)
for image in images:
    image_id, image_bytes = expected[image["mode"]]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
    assert image["local_image_id"] == image_id
    assert type(image["bytes"]) is int and image["bytes"] == int(image_bytes)
print("WINE11_CANDIDATE stage=receipt_custody result=pass")
