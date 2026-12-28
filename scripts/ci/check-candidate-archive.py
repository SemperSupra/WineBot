"""Verify the single-image OCI graph locally. No extraction or publication."""

import gzip
import hashlib
import json
import os
import re
import sys
import tarfile
from pathlib import Path


def require(ok):
    if not ok:
        raise ValueError("archive contract")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def inspect_archive(path, image_id, revision):
    with tarfile.open(path, "r:") as archive:
        members = {}
        for member in archive:
            require(member.name not in members and len(members) < 10000)
            members[member.name] = member

        def read(name, descriptor=None, metadata=True):
            member = members[name]
            require(member.isfile() and 0 < member.size <= 16 * 1024**3)
            if metadata:
                require(member.size <= 4 * 1024**2)
            with archive.extractfile(member) as stream:
                if metadata:
                    raw = stream.read()
                    digest = hashlib.sha256(raw)
                else:
                    digest = hashlib.file_digest(stream, "sha256")
            identity = "sha256:" + digest.hexdigest()
            if descriptor is not None:
                require(type(descriptor["size"]) is int and descriptor["size"] == member.size)
                require(identity == descriptor["digest"])
            return json.loads(raw, object_pairs_hook=unique) if metadata else identity

        def blob(desc, metadata=True):
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", desc["digest"]))
            return read("blobs/" + desc["digest"].replace(":", "/"), desc, metadata)

        require(read("oci-layout")["imageLayoutVersion"] == "1.0.0")
        index = read("index.json")
        require(index["schemaVersion"] == 2 and len(index["manifests"]) == 1)
        subject = index["manifests"][0]
        manifest = blob(subject)
        require(manifest["schemaVersion"] == 2 and manifest["config"]["digest"] == image_id)
        config = blob(manifest["config"])
        require(config["os"] == "linux" and config["architecture"] == "amd64")
        require(config["config"]["Labels"]["org.opencontainers.image.revision"] == revision)
        layers = manifest["layers"]
        require(0 < len(layers) == len(config["rootfs"]["diff_ids"]) <= 256)
        raw_types = {
            "application/vnd.oci.image.layer.v1.tar",
            "application/vnd.docker.image.rootfs.diff.tar",
        }
        compressed_types = {
            "application/vnd.oci.image.layer.v1.tar+gzip",
            "application/vnd.docker.image.rootfs.diff.tar.gzip",
        }
        remaining = 16 * 1024**3
        verified = []
        for layer, expected in zip(layers, config["rootfs"]["diff_ids"], strict=True):
            media = layer["mediaType"]
            require(media in raw_types or media in compressed_types)
            stored = blob(layer, False)
            if media in raw_types:
                remaining -= layer["size"]
                require(remaining >= 0 and stored == expected)
            else:
                member = members["blobs/sha256/" + stored[7:]]
                digest = hashlib.sha256()
                with archive.extractfile(member) as stream, gzip.GzipFile(fileobj=stream, mode="rb") as decoded:
                    while chunk := decoded.read(min(1024**2, remaining + 1)):
                        remaining -= len(chunk)
                        require(remaining >= 0)
                        digest.update(chunk)
                require("sha256:" + digest.hexdigest() == expected)
            verified.append(stored)
        return {"local_manifest": subject["digest"], "config": image_id,
                "layers": verified, "diff_ids": config["rootfs"]["diff_ids"]}


def main():
    archive, image, revision, mode, inventory, output = sys.argv[1:]
    require(mode in ("runtime", "instrumented"))
    evidence = inspect_archive(archive, image, revision)
    receipt = Path("artifacts/candidate-images/qualification.json").read_bytes()
    report = json.loads(receipt, object_pairs_hook=unique)
    require(report["source_revision"] == revision)
    require(report["run_id"] == os.environ["GITHUB_RUN_ID"])
    require(report["run_attempt"] == os.environ["GITHUB_RUN_ATTEMPT"])
    require([i["local_image_id"] for i in report["images"] if i["mode"] == mode] == [image])
    inventory = Path(inventory)
    require(inventory.is_file() and not inventory.is_symlink())
    with inventory.open("rb") as stream:
        sbom = hashlib.file_digest(stream, "sha256").hexdigest()
    evidence.update(mode=mode, revision=revision, run=report["run_id"],
                    attempt=report["run_attempt"], sbom_sha256=sbom,
                    qualification_sha256=hashlib.sha256(receipt).hexdigest(),
                    publication_admitted=False)
    with Path(output).open("x", encoding="utf-8") as stream:
        json.dump(evidence, stream)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("WINE11_CANDIDATE stage=local_archive result=fail")
    print("WINE11_CANDIDATE stage=local_archive result=pass")
