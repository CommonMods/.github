"""Offline packaging and delivery checks. No credentials or network access required."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import deliver


class DeliveryTests(unittest.TestCase):
    def test_only_fabric_requires_resource_loader(self):
        self.assertEqual(self.target[2]["relations"]["projects"],
                         [{"slug": "fabric-api", "type": "requiredDependency"}])
        neo = deliver.target("CommonMods/f2-snips", "neoforge", "26.4", "Test")
        self.assertNotIn("relations", neo[2])

    def setUp(self):
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        Path("versions").mkdir()
        Path("versions/targets.json").write_text(json.dumps({
            "1.20.1": {"fabric": "0.20.1"},
            "26.4": {"neoforge": "26.4.0.21-beta"},
        }))
        Path("versions/mod.properties").write_text("modId=f2_snips\nmodName=F2 Snips\nmodVersion=1.0.0\n")
        self.target = deliver.target("CommonMods/f2-snips", "fabric", "1.20.1", "Crop screenshots")
        self.jar = Path("loaders/fabric/build/libs", self.target[0])
        self.jar.parent.mkdir(parents=True)
        with ZipFile(self.jar, "w") as archive:
            archive.writestr("fabric.mod.json", "{}")
            archive.writestr("Example.class", b"test")
        self.out = Path("candidate")
        env = patch.dict(os.environ, {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": "a" * 40, "GH_TOKEN": "test", "CURSEFORGE_TOKEN": "test",
            "CURSEFORGE_PROJECT_ID": "42", "EXPECTED_SHA256": deliver.sha(self.jar.read_bytes()),
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        network = patch("deliver.request", side_effect=AssertionError("Unexpected network request"))
        self.request = network.start()
        self.addCleanup(network.stop)

    def prepare(self):
        return deliver.prepare(self.out, "fabric", *self.target)

    def test_preview_preserves_only_expected_jar(self):
        self.jar.with_name("sources.jar").write_text("source")
        self.assertEqual(self.prepare(), os.environ["EXPECTED_SHA256"])
        self.assertEqual(list(self.out.iterdir()), [self.out / self.jar.name])
        self.assertEqual((self.out / self.jar.name).read_bytes(), self.jar.read_bytes())
        self.request.assert_not_called()

    def test_rejects_unlisted_or_mismatched_target(self):
        for name, loader, game in [("chat-slice", "fabric", "1.20.1"), ("f2-snips", "../forge", "1.20.1"),
                                   ("f2-snips", "neoforge", "1.20.1")]:
            with self.assertRaises(ValueError):
                deliver.target("CommonMods/" + name, loader, game, "test")

    def test_beta_runtime_gets_beta_file_on_shared_tag(self):
        other = deliver.target("CommonMods/f2-snips", "neoforge", "26.4", "Crop screenshots")
        self.assertEqual(self.target[1], other[1])
        self.assertEqual("beta", other[2]["releaseType"])
        self.assertEqual(["26.4", "NeoForge", "Client"], other[2]["gameVersionNames"])

    def test_tampered_bytes_and_non_manual_triggers_never_reach_network(self):
        self.prepare()
        (self.out / self.jar.name).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Artifact content"):
            deliver.deliver(self.out, *self.target)
        os.environ["GITHUB_EVENT_NAME"] = "push"
        with self.assertRaisesRegex(ValueError, "Manual"):
            deliver.deliver(self.out, *self.target)
        self.request.assert_not_called()

    def test_approval_required(self):
        self.prepare()
        with patch("deliver.github", return_value={"protection_rules": []}):
            with self.assertRaisesRegex(ValueError, "reviewers"):
                deliver.deliver(self.out, *self.target)

    def test_retry_sends_only_missing_file_and_preserves_digest(self):
        self.prepare()
        release = {"id": 1, "body": "Crop screenshots", "assets": []}
        sent = []

        def github(path, method="GET", body=None):
            if path == "environments/release":
                return {"protection_rules": [{"type": "required_reviewers", "reviewers": [1]}]}
            if path == "releases/tags/v1.0.0":
                return release
            if path == "git/ref/tags/v1.0.0":
                return {"object": {"sha": os.environ["GITHUB_SHA"]}}
            if method == "POST":
                item = {"id": len(sent) + 1, "name": path.split("?name=")[1],
                        "state": "uploaded", "digest": "sha256:" + deliver.sha(body)}
                release["assets"].append(item)
                sent.append(body)
                return item
            self.assertEqual((path, method), ("releases/assets/2", "PATCH"))
            release["assets"][1]["label"] = body["label"]
            return release["assets"][1]

        rejected = HTTPError("example", 400, "invalid metadata", {}, None)
        with patch("deliver.github", side_effect=github), \
                patch("deliver.curseforge", side_effect=[rejected, 123]) as curseforge:
            with self.assertRaises(HTTPError):
                deliver.deliver(self.out, *self.target)
            deliver.deliver(self.out, *self.target)
            deliver.deliver(self.out, *self.target)
            self.assertEqual(2, len(sent))
            self.assertEqual(2, curseforge.call_count)
            self.assertEqual(sent[0], curseforge.call_args.args[-1])
            release["assets"][0]["digest"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(ValueError, "Digest mismatch"):
                deliver.deliver(self.out, *self.target)
