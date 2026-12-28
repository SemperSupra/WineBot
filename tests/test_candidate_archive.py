"""Exercise archive checks without Docker or external dependencies."""

import gzip
import hashlib
import io
import json
import runpy
import tarfile
import tempfile
import unittest
from pathlib import Path

CHECK = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/ci/check-candidate-archive.py"))["inspect_archive"]


class ArchiveTest(unittest.TestCase):
    def test_graph(self):
        files = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}'}

        def blob(raw):
            digest = hashlib.sha256(raw).hexdigest()
            files["blobs/sha256/" + digest] = raw
            return {"digest": "sha256:" + digest, "size": len(raw)}

        layer = blob(b"fixture")
        layer["mediaType"] = "application/vnd.oci.image.layer.v1.tar"
        config = blob(json.dumps({
            "architecture": "amd64", "os": "linux",
            "rootfs": {"diff_ids": [layer["digest"]]},
            "config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}},
        }).encode())
        manifest = blob(json.dumps({"schemaVersion": 2, "config": config, "layers": [layer]}).encode())
        files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [manifest]}).encode()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar"

            def write(entries):
                with tarfile.open(path, "w") as archive:
                    for name, data in entries:
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))

            write(files.items())
            result = CHECK(path, config["digest"], "a" * 40)
            self.assertEqual(result["layers"], [layer["digest"]])
            self.assertEqual(result["local_manifest"], manifest["digest"])
            with self.assertRaises(ValueError):
                CHECK(path, config["digest"], "b" * 40)
            with self.assertRaises(ValueError):
                CHECK(path, layer["digest"], "a" * 40)
            original_names = set(files)
            original = files["index.json"]

            def replace_layer(payload, media):
                replacement = blob(payload)
                replacement["mediaType"] = media
                changed = blob(json.dumps({
                    "schemaVersion": 2, "config": config, "layers": [replacement],
                }).encode())
                files["index.json"] = json.dumps({
                    "schemaVersion": 2, "manifests": [changed],
                }).encode()
                write(files.items())

            compressed = "application/vnd.oci.image.layer.v1.tar+gzip"
            replace_layer(gzip.compress(b"fixture"), compressed)
            self.assertEqual(CHECK(path, config["digest"], "a" * 40)["diff_ids"], [layer["digest"]])
            for payload, media in (
                (b"changed", layer["mediaType"]),
                (gzip.compress(b"changed"), compressed),
                (b"fixture", "application/unknown"),
            ):
                replace_layer(payload, media)
                with self.assertRaises(ValueError):
                    CHECK(path, config["digest"], "a" * 40)
            second = blob(b"second")
            second["mediaType"] = layer["mediaType"]
            pair_config = blob(json.dumps({
                "architecture": "amd64", "os": "linux",
                "rootfs": {"diff_ids": [layer["digest"], second["digest"]]},
                "config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}},
            }).encode())
            for ordered in ([layer, second], [second, layer]):
                pair = blob(json.dumps({
                    "schemaVersion": 2, "config": pair_config, "layers": ordered,
                }).encode())
                files["index.json"] = json.dumps({
                    "schemaVersion": 2, "manifests": [pair],
                }).encode()
                write(files.items())
                if ordered[0] == layer:
                    self.assertEqual(CHECK(path, pair_config["digest"], "a" * 40)["layers"],
                                     [layer["digest"], second["digest"]])
                else:
                    with self.assertRaises(ValueError):
                        CHECK(path, pair_config["digest"], "a" * 40)
            files["index.json"] = original
            for name in list(files):
                if name not in original_names:
                    del files[name]
            for name in files:
                if name.startswith("blobs/"):
                    damaged = dict(files)
                    damaged[name] = b"x" * len(files[name])
                    write(damaged.items())
                    with self.assertRaises(ValueError):
                        CHECK(path, config["digest"], "a" * 40)
            write([*files.items(), ("index.json", files["index.json"])])
            with self.assertRaises(ValueError):
                CHECK(path, config["digest"], "a" * 40)


if __name__ == "__main__":
    unittest.main()
