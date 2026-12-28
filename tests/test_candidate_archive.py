"""Exercise archive checks without Docker or external dependencies."""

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
