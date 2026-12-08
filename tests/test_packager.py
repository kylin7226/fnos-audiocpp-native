import fcntl
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import select
import signal
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import release
import check_payload
import upstream_drift


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


models = load("models", "payload/bin/provision-models.py")
service = load("service", "payload/bin/service.py")


class Versions(unittest.TestCase):
    def test_all_event_origins(self):
        for event in ("schedule", "workflow_dispatch", "push"):
            result = release.resolve({"GITHUB_EVENT_NAME": event, "CALL_BASE": "0.9.5", "IN_REV": "000"}, [])
            self.assertEqual(result["ref"], "v0.9.5")
            self.assertEqual(result["kind"], "release")
        self.assertEqual(release.resolve({"GITHUB_REF": "refs/tags/v0.9.4-002"}, [])["version"], "0.9.4-002")

    def test_revision_uses_maximum(self):
        result = release.resolve({"IN_REF": "v0.9.4"}, ["v0.9.4-002", "v0.9.4-010", "v1.0.0-999"])
        self.assertEqual(result["version"], "0.9.4-011")
        self.assertEqual(result["kind"], "preview")

    def test_blank_ref_uses_latest_formal_upstream_release(self):
        upstream = [[{"tag_name": "v0.9.6", "draft": False, "prerelease": False},
                     {"tag_name": "v0.9.7-drama", "draft": False, "prerelease": False},
                     {"tag_name": "v0.9.8", "draft": False, "prerelease": True},
                     {"tag_name": "v0.9.7", "draft": False, "prerelease": False}]]
        with patch.object(release, "api", return_value=upstream) as api:
            result = release.resolve({"IN_REF": ""}, ["v0.9.7-001"])
        self.assertEqual((result["ref"], result["version"], result["kind"]), ("v0.9.7", "0.9.7-002", "preview"))
        api.assert_called_once_with("repos/0xShug0/audio.cpp/releases?per_page=100", paginate=True)
        with patch.object(release, "api", return_value=[[]]), self.assertRaises(ValueError):
            release.resolve({"IN_REF": ""}, [])

    def test_invalid_versions_are_rejected(self):
        for tag in ("v0.9.4", "v0.9.2-drama3-base-small-000", "v01.2.3-001", "v0.9.4-1000", "v0.9.4-0"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.parse_tag(tag)
        for base in ("0.9.5\nevil=1", "0.9.5;touch x", "0.9.5-beta", "v0.9.5"):
            with self.assertRaises(ValueError):
                release.resolve({"CALL_BASE": base, "IN_REV": "000"}, [])
        with self.assertRaises(ValueError):
            release.next_revision("0.9.4", ["v0.9.4-999"])


class Publication(unittest.TestCase):
    def setUp(self):
        self.tag = "v0.9.5-000"
        self.asset = {"name": "audiocpp_0.9.5-000_x86.fpk", "size": 42, "state": "uploaded",
                      "digest": "sha256:" + "a" * 64, "browser_download_url": "fixture:asset"}
        self.current = {"draft": False, "prerelease": False, "assets": [self.asset],
                        "tag_name": self.tag, "target_commitish": "sha"}
        self.index = {"apps": {"audiocpp": {"releases": {"0.9.5-000": {"packages": {"x86": {
            "sha256": "a" * 64, "size": 42, "download_url": "fixture:asset"}}}}}}}

    def detect(self, current, index=None, force="false", commit="sha", existing=None):
        with patch.object(release, "api", side_effect=[{"draft": False, "prerelease": False}, {}, [[current] if current else []]]), \
                patch.object(release, "release", return_value=current), \
                patch.object(release.subprocess, "check_output", return_value=commit):
            return release.detect("owner/repo", "0.9.5", force,
                                  existing if existing is not None else [self.tag], index or {}, "sha")

    def test_tag_without_release_rebuilds(self):
        self.assertEqual(self.detect(None)["action"], "build")
        self.assertEqual(self.detect(None)["rev"], "000")
        self.assertEqual(self.detect(None, commit="older-sha")["rev"], "001")

    def test_asset_without_index_only_syncs(self):
        self.assertEqual(self.detect(self.current)["action"], "sync")

    def test_complete_publication_is_noop(self):
        self.assertEqual(self.detect(self.current, self.index)["action"], "none")

    def test_draft_with_asset_only_syncs(self):
        self.current["draft"] = True
        self.assertEqual(self.detect(self.current, self.index)["action"], "sync")

    def test_force_increments(self):
        self.assertEqual(self.detect(self.current, self.index, force="true")["rev"], "001")

    def test_draft_without_git_tag_is_not_rebuilt(self):
        self.current["draft"] = True
        self.assertEqual(self.detect(self.current, existing=[])["action"], "sync")
        self.assertEqual(self.detect(self.current, existing=[], force="true")["rev"], "001")

    def test_annotated_tag_must_resolve_to_build_commit(self):
        ref = {"object": {"type": "tag", "sha": "tag-object"}}
        commit = {"object": {"type": "commit", "sha": "build-sha"}}
        with patch.object(release, "api", side_effect=[ref, commit]):
            release.assert_tag_sha("owner/repo", self.tag, "build-sha")
        with patch.object(release, "api", side_effect=[ref, commit]), self.assertRaises(ValueError):
            release.assert_tag_sha("owner/repo", self.tag, "different-sha")

    def test_corrupt_draft_is_not_published(self):
        self.current["draft"] = True
        with patch.object(release, "release", return_value=self.current), \
                patch.object(release, "download_asset", return_value=(Path("fixture"), "a" * 64)), \
                patch.object(check_payload, "check_fpk", side_effect=ValueError("invalid package")), \
                patch.object(release.subprocess, "run") as run, self.assertRaises(ValueError):
            release.publish("owner/repo", self.tag, "sha", Path("missing"))
        run.assert_not_called()

    def test_asset_digest_and_size_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / self.asset["name"]
            path.write_bytes(b"payload")
            self.asset.update(size=7, digest=None)
            with patch.object(release.subprocess, "run"):
                _, digest = release.download_asset("owner/repo", self.tag, self.asset, folder)
                self.assertEqual(digest, hashlib.sha256(b"payload").hexdigest())
                self.asset["digest"] = "sha256:" + "a" * 64
                with self.assertRaises(ValueError):
                    release.download_asset("owner/repo", self.tag, self.asset, folder)
                self.asset["size"] = 8
                with self.assertRaises(ValueError):
                    release.download_asset("owner/repo", self.tag, self.asset, folder)

    def test_missing_or_changed_indexed_asset_fails_closed(self):
        with self.assertRaises(ValueError):
            self.detect(None, self.index)
        self.asset["digest"] = "sha256:" + "b" * 64
        with self.assertRaises(ValueError):
            self.detect(self.current, self.index)

    def test_zero_byte_upload_placeholder_is_recoverable(self):
        self.asset.update(state="starter", size=0)
        self.assertEqual(self.detect(self.current)["action"], "build")

    def test_digest_null_is_absent_not_a_hash(self):
        self.assertIsNone(release.digest_of({"digest": None}))
        self.assertIsNone(release.digest_of({}))
        with self.assertRaises(ValueError):
            release.digest_of({"digest": "null"})

    def test_non_404_errors_are_not_treated_as_missing_release(self):
        for code in (403, 429, 500, 504):
            with patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", f"(HTTP {code})")):
                with self.assertRaises(RuntimeError):
                    release.api("fixture", optional=True)
        with patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "(HTTP 404)")):
            self.assertIsNone(release.api("fixture", optional=True))

    def test_latest_filters_special_and_prerelease_versions(self):
        versions = [{"tag_name": tag, "draft": False, "prerelease": pre} for tag, pre in
                    [("v0.9.6", False), ("v0.9.7-drama", False), ("v0.9.8", True), ("v0.9.5", False)]]
        with patch.object(release, "api", side_effect=[[versions], {}, [[]]]):
            result = release.detect("owner/repo", "", "false", [], {}, "sha")
        self.assertEqual(result["base"], "0.9.6")

    def test_draft_tag_lookup_falls_back_to_release_list(self):
        self.current["draft"] = True
        calls = []
        def fake(endpoint, optional=False, paginate=False):
            calls.append((endpoint, optional, paginate))
            return [[self.current]] if paginate else None
        with patch.object(release, "api", side_effect=fake):
            self.assertIs(release.release("owner/repo", self.tag), self.current)
        self.assertEqual(calls, [(f"repos/owner/repo/releases/tags/{self.tag}", True, False),
                                  ("repos/owner/repo/releases?per_page=100", False, True)])
        with patch.object(release, "api", side_effect=[None, [[]]]):
            self.assertIsNone(release.release("owner/repo", "v0.9.5-001"))
        self.current["prerelease"] = True
        with patch.object(release, "api", side_effect=fake), self.assertRaises(ValueError):
            release.release("owner/repo", self.tag)

    def test_tag_lookup_skips_list_for_published_release(self):
        with patch.object(release, "api", return_value=self.current) as api:
            self.assertIs(release.release("owner/repo", self.tag), self.current)
        api.assert_called_once_with(f"repos/owner/repo/releases/tags/{self.tag}", optional=True)

    def test_freshly_created_draft_is_verified_then_published(self):
        self.current["draft"] = True
        pages = [[]]
        self.asset.update(size=7, digest="sha256:" + hashlib.sha256(b"payload").hexdigest())
        def fake(endpoint, optional=False, paginate=False):
            return pages if paginate else None
        def run(command, **kwargs):
            if command[:3] == ["gh", "release", "upload"]:
                pages[0].append(self.current)
            if command[:3] == ["gh", "release", "download"]:
                Path(command[command.index("--dir") + 1], self.asset["name"]).write_bytes(b"payload")
            return subprocess.CompletedProcess(command, 0)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / self.asset["name"]).write_bytes(b"payload")
            with patch.object(release, "api", side_effect=fake), \
                    patch.object(release.subprocess, "run", side_effect=run) as commands, \
                    patch.object(check_payload, "check_fpk") as verify:
                release.publish("owner/repo", self.tag, "sha", Path(tmp))
        verify.assert_called_once()
        self.assertEqual(pages[0], [self.current])
        self.assertEqual(commands.call_args_list[-1].args[0],
                         ["gh", "release", "edit", self.tag, "--repo", "owner/repo", "--draft=false"])

    def test_unreadable_upload_is_not_published(self):
        def fake(endpoint, optional=False, paginate=False):
            return [[]] if paginate else None
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / self.asset["name"]).write_bytes(b"payload")
            with patch.object(release, "api", side_effect=fake), \
                    patch.object(release.subprocess, "run", side_effect=run) as commands, \
                    patch.object(release, "download_asset") as download, self.assertRaises(ValueError):
                release.publish("owner/repo", self.tag, "sha", Path(tmp))
        download.assert_not_called()
        self.assertEqual([call.args[0][:3] for call in commands.call_args_list],
                         [["gh", "release", "create"], ["gh", "release", "upload"]])

    def test_unpublished_empty_draft_reuses_revision(self):
        self.current["draft"] = True
        self.current["assets"] = []
        result = self.detect(self.current, existing=[], commit="older-sha")
        self.assertEqual((result["action"], result["rev"]), ("build", "000"))
        # tag 已存在（tag 推送流程）时，仍按 tag 指向的提交决定是否递增，不移动旧 tag。
        self.assertEqual(self.detect(self.current, commit="older-sha")["rev"], "001")

    def test_empty_draft_is_reused_with_current_target(self):
        self.current["draft"] = True
        empty = {**self.current, "assets": [], "target_commitish": "older-sha"}
        self.asset.update(size=7, digest="sha256:" + hashlib.sha256(b"payload").hexdigest())
        def run(command, **kwargs):
            if command[:3] == ["gh", "release", "upload"]:
                self.current["assets"] = [self.asset]
            return subprocess.CompletedProcess(command, 0)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / self.asset["name"]).write_bytes(b"payload")
            with patch.object(release, "release", side_effect=[empty, self.current]), \
                    patch.object(release, "api", return_value=None), \
                    patch.object(release.subprocess, "run", side_effect=run) as commands, \
                    patch.object(check_payload, "check_fpk"), \
                    patch.object(release, "download_asset",
                                 return_value=(Path(tmp) / self.asset["name"], self.asset["digest"][7:])):
                release.publish("owner/repo", self.tag, "sha", Path(tmp))
        self.assertEqual([call.args[0][:3] for call in commands.call_args_list],
                         [["gh", "release", "edit"], ["gh", "release", "upload"], ["gh", "release", "edit"]])
        self.assertEqual(commands.call_args_list[0].args[0],
                         ["gh", "release", "edit", self.tag, "--repo", "owner/repo", "--target", "sha"])

    def test_published_asset_is_never_uploaded_again(self):
        with patch.object(release, "release", return_value=self.current), patch.object(release.subprocess, "run") as run:
            release.publish("owner/repo", self.tag, "sha", Path("missing"))
            run.assert_not_called()


class Downloads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.content = b"GGUF" + b"verified model content" * 8
        cls.requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                cls.requests.append((self.path, self.headers.get("Range")))
                if self.path.startswith("/missing/"):
                    self.send_error(404)
                    return
                if "/api/" in self.path:
                    path = urllib.parse.urlparse(self.path).path
                    digest = "" if path.startswith("/nohash/") else hashlib.sha256(cls.content).hexdigest()
                    if path.endswith("/repo/files"):
                        body = json.dumps({"Code": 200, "Data": {"Files": [
                            {"Path": "dir/file.gguf", "Size": len(cls.content), "Sha256": digest}]}}).encode()
                    else:
                        body = json.dumps([{"path": "dir/file.gguf", "size": len(cls.content),
                                             "lfs": {"oid": digest}}]).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"<html>not a model</html>" if self.path.startswith("/html/") else cls.content
                start = int(self.headers["Range"][6:-1]) if self.headers.get("Range") else 0
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(body)-1}/{len(body)}")
                self.send_header("Content-Length", str(len(body) - start))
                self.end_headers()
                self.wfile.write(body[start:])
            def log_message(self, *args):
                pass
        cls.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.http.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "bin").mkdir()
        (self.root / "etc").mkdir()
        self.dest = self.root / "models/model.gguf"
        self.spec = {"filename": "model.gguf", "size": len(self.content),
                     "sha256": hashlib.sha256(self.content).hexdigest(), "hf": "model", "modelscope": "model"}
        (self.root / "etc/models.lock.json").write_text(json.dumps({"cosyvoice3": self.spec}))
        self.config = self.root / "server.json"
        self.config.write_text(json.dumps({"models_root": "unused-root", "models": [
            {"family": "cosyvoice3", "path": "models/model.gguf"}]}))
        self.env = {"AUDIOCPP_MODEL_SOURCE": "modelscope", "AUDIOCPP_MS_BASE_URL": self.base + "/ok",
                    "AUDIOCPP_HF_BASE_URL": self.base + "/ok", "AUDIOCPP_HF_MIRROR_BASE_URL": self.base + "/ok"}
        self.requests.clear()

    def run_download(self):
        with patch.dict(os.environ, self.env):
            return models.provision(self.config, self.root / "bin", self.root / "logs")

    def test_download_and_verified_skip(self):
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.requests.clear()
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.requests, [])

    def test_zero_byte_file_is_replaced(self):
        self.dest.parent.mkdir()
        self.dest.touch()
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)

    def test_html_response_fails_and_preserves_original(self):
        self.env.update({key: self.base + "/html" for key in self.env if key.endswith("BASE_URL")})
        self.dest.parent.mkdir()
        self.dest.write_bytes(b"old damaged file")
        self.assertEqual(self.run_download(), 1)
        self.assertEqual((self.root / "logs/model-download.status").read_text().strip(), "failed")
        self.assertEqual(self.dest.read_bytes(), b"old damaged file")

    def test_cross_source_partial_never_mixes(self):
        self.dest.parent.mkdir()
        url = self.base + "/missing/model"
        identity = hashlib.sha256((url + self.spec["sha256"]).encode()).hexdigest()[:20]
        self.dest.with_name(self.dest.name + "." + identity + ".part").write_bytes(b"GGUFOLD!")
        self.dest.with_suffix(".gguf.part").write_bytes(b"legacy partial")
        self.env["AUDIOCPP_MS_BASE_URL"] = self.base + "/missing"
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertIn(("/missing/model", "bytes=8-"), self.requests)
        self.assertIn(("/ok/model", None), self.requests)

    def test_same_source_resume_is_verified(self):
        self.dest.parent.mkdir()
        identity = hashlib.sha256((self.base + "/ok/model" + self.spec["sha256"]).encode()).hexdigest()[:20]
        partial = self.dest.with_name(self.dest.name + "." + identity + ".part")
        partial.write_bytes(self.content[:8])
        self.assertEqual(self.run_download(), 0)
        self.assertIn(("/ok/model", "bytes=8-"), self.requests)

    def test_all_sources_missing_returns_failure(self):
        self.env.update({key: self.base + "/missing" for key in self.env if key.endswith("BASE_URL")})
        self.assertEqual(self.run_download(), 1)

    def test_lock_does_not_overwrite_other_task_status(self):
        (self.root / "logs").mkdir()
        (self.root / "logs/model-download.status").write_text("running\n")
        with (self.root / ".model-download.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_download(), 75)
        self.assertEqual((self.root / "logs/model-download.status").read_text(), "running\n")

    def test_default_family_with_other_filename_is_not_downloaded(self):
        self.config.write_text(json.dumps({"models": [{"family": "cosyvoice3", "path": "custom.gguf"}]}))
        self.assertEqual(self.run_download(), 0)
        self.assertEqual((self.root / "logs/model-download.status").read_text(), "done\n")
        self.assertEqual(self.requests, [])
        self.assertFalse((self.root / "custom.gguf").exists())

    def use_download_block(self, **extra):
        entry = {"id": "extra", "family": "kokoro_tts", "path": "models/dir/file.gguf", "task": "tts",
                 "download": {"repo": "org/repo", "file": "dir/file.gguf", **extra}}
        self.config.write_text(json.dumps({"models": [entry]}))
        self.dest = self.root / "models/dir/file.gguf"
        self.sidecar = self.root / "models/dir/file.gguf.source.json"
        self.env.update({"AUDIOCPP_MS_BASE_URL": self.base + "/models",
                         "AUDIOCPP_HF_BASE_URL": self.base + "/hf",
                         "AUDIOCPP_HF_MIRROR_BASE_URL": self.base + "/hf"})

    def test_download_block_without_source_is_left_to_user(self):
        entry = {"id": "extra", "family": "kokoro_tts", "path": "models/dir/file.gguf"}
        self.config.write_text(json.dumps({"models": [entry]}))
        self.assertEqual(self.run_download(), 0)
        self.assertEqual((self.root / "logs/model-download.status").read_text(), "done\n")
        self.assertEqual(self.requests, [])
        self.assertFalse((self.root / "models/dir").exists())

    def test_download_block_pinned_in_config(self):
        self.use_download_block(sha256=hashlib.sha256(self.content).hexdigest().upper(), size=len(self.content))
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertEqual(self.requests, [("/models/org/repo/resolve/master/dir/file.gguf", None)])
        self.assertFalse(self.sidecar.exists())

    def test_download_block_uses_source_hash_and_remembers_it(self):
        self.use_download_block()
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertEqual(self.requests[0][0].split("?")[0], "/api/v1/models/org/repo/repo/files")
        self.assertEqual(self.requests[1], ("/models/org/repo/resolve/master/dir/file.gguf", None))
        self.assertEqual(json.loads(self.sidecar.read_text())["sha256"], hashlib.sha256(self.content).hexdigest())
        self.requests.clear()
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.requests, [])
        self.dest.write_bytes(b"GGUFtampered")
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertTrue(any("resolve/" in path for path, _ in self.requests))

    def test_download_block_falls_back_to_hf_api_for_hash(self):
        self.use_download_block()
        self.env["AUDIOCPP_MS_BASE_URL"] = self.base + "/missing/models"
        self.assertEqual(self.run_download(), 0)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertEqual(self.requests[0][0], "/missing/api/v1/models/org/repo/repo/files?Revision=master&Root=dir")
        self.assertEqual(self.requests[1][0], "/hf/api/models/org/repo/tree/main/dir")
        self.assertEqual(self.requests[-2:], [("/missing/models/org/repo/resolve/master/dir/file.gguf", None),
                                              ("/hf/org/repo/resolve/main/dir/file.gguf", None)])

    def test_download_block_never_downloads_without_hash(self):
        self.use_download_block()
        self.env.update({"AUDIOCPP_MS_BASE_URL": self.base + "/nohash/models",
                         "AUDIOCPP_HF_BASE_URL": self.base + "/missing",
                         "AUDIOCPP_HF_MIRROR_BASE_URL": self.base + "/missing"})
        self.assertEqual(self.run_download(), 1)
        self.assertEqual((self.root / "logs/model-download.status").read_text(), "failed\n")
        self.assertFalse(self.dest.exists())
        self.assertFalse(any("resolve/" in path for path, _ in self.requests))

    def test_download_block_with_incomplete_pin_fails(self):
        self.use_download_block(sha256=hashlib.sha256(self.content).hexdigest())
        self.assertEqual(self.run_download(), 1)
        self.assertEqual(self.requests, [])

    def test_download_block_with_unsafe_source_fails(self):
        self.use_download_block()
        self.config.write_text(json.dumps({"models": [{"family": "kokoro_tts", "path": "models/x.gguf", "download":
            {"repo": "org/repo", "file": "../../etc/passwd"}}]}))
        self.assertEqual(self.run_download(), 1)
        self.assertEqual(self.requests, [])


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="audiocpp test '")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copytree(ROOT / "app/cmd", self.root / "cmd")
        shutil.copytree(ROOT / "payload", self.root / "target")
        for folder in ("etc", "var", "shares/audiocpp/logs", "target/assets/demo_voices", "target/assets/silero_vad"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        for name in ("demo_1_man.wav", "demo_2_man.wav", "demo_3_woman.wav", "demo_4_woman.wav", "prompt_text"):
            (self.root / "target/assets/demo_voices" / name).write_bytes(b"fixture")
        (self.root / "target/assets/silero_vad/silero_vad_16k.safetensors").write_bytes(b"fixture")
        self.user = pwd.getpwuid(os.getuid()).pw_name
        (self.root / "etc/runtime.json").write_text(json.dumps({"username": self.user,
                                                               "data_root": str(self.root / "shares/audiocpp")}))
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("TRIM_")}
        with patch.dict(os.environ, self.env, clear=True):
            self.p = service.paths(self.root)

    def cmd(self, action):
        return subprocess.run(["/bin/bash", str(self.root / "cmd/main"), action], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def fixture_server(self):
        binary = self.p["dest"] / "bin/audiocpp_server"
        binary.write_text(f"#!{sys.executable}\nimport time\nprint('fixture server started', flush=True)\ntime.sleep(90)\n")
        binary.chmod(0o755)
        (self.p["data"] / "server.json").write_text('{"models": []}')

    def install_callback(self, env):
        return subprocess.run(["bash", str(self.root / "cmd/install_callback")], env=env,
                              capture_output=True, text=True, timeout=30)

    def install(self):
        with patch.object(service.subprocess, "Popen") as popen:
            result = service.install(self.p)
            self.assertEqual(result, 0)
            return popen.call_args.args[0]

    def server_env(self):
        (self.p["data"] / "server.json").write_text("{}")
        with patch.object(service.subprocess, "Popen") as popen:
            service.run(self.p)
        return popen.call_args.kwargs["env"]

    def server_command(self, config):
        (self.p["data"] / "server.json").write_text(json.dumps(config))
        with patch.object(service.subprocess, "Popen") as popen:
            service.run(self.p)
        return popen.call_args.args[0]

    def test_debug_log_is_off_unless_config_enables_it(self):
        for config in ({}, {"debug_log": False}, {"debug_log": "true"}):
            self.assertNotIn("--log", self.server_command(config))
        self.assertIn("--log", self.server_command({"debug_log": True}))

    def test_mesa_shader_cache_points_to_app_var(self):
        env = self.server_env()
        self.assertEqual(env["MESA_GLSL_CACHE_DIR"], str(self.p["var"] / "mesa-cache"))
        self.assertTrue((self.p["var"] / "mesa-cache").is_dir())

    def test_unusable_shader_cache_does_not_block_start(self):
        (self.p["var"] / "mesa-cache").write_text("not a directory")
        self.assertNotIn("MESA_GLSL_CACHE_DIR", self.server_env())

    def test_ssh_status_needs_no_trim_environment(self):
        self.assertEqual(self.cmd("status").returncode, 3)

    def test_old_config_migrates_relative_paths(self):
        config = {"host": "127.0.0.1", "models_root": "../models", "voice_dir": "voices", "models": [
            {"family": "custom", "path": "custom.gguf", "voice_presets": {"a": {"voice_ref": "voice.wav"}}}]}
        old = self.root / "etc/server.json"
        old.write_text(json.dumps(config))
        self.install()
        active = json.loads((self.p["data"] / "server.json").read_text())
        self.assertEqual(active["models"][0]["path"], str(self.root / "etc/custom.gguf"))
        self.assertEqual(active["models"][0]["voice_presets"]["a"]["voice_ref"], str(self.root / "etc/voice.wav"))
        self.assertEqual(json.loads(old.read_text()), config)
        self.assertEqual(active["host"], "127.0.0.1")

    def test_existing_shared_config_is_byte_preserved(self):
        path = self.p["data"] / "server.json"
        original = '{ "models": [], "custom": "保留配置" }\n'
        path.write_text(original)
        self.install()
        self.assertEqual(path.read_text(), original)

    def test_render_escapes_special_path_and_defaults(self):
        self.install()
        config = json.loads((self.p["data"] / "server.json").read_text())
        self.assertEqual(config["models_root"], str(self.p["data"] / "models"))
        self.assertFalse(config["models"][1]["default_request_options"]["keep_tags"])

    def test_install_io_failure_does_not_launch_download(self):
        p = dict(self.p)
        blocker = self.root / "blocker"
        blocker.write_text("file")
        p["data"] = blocker / "data"
        with patch.object(service.subprocess, "Popen") as popen, self.assertRaises(OSError):
            service.install(p)
        popen.assert_not_called()

    def test_install_and_manual_download_share_logs(self):
        args = self.install()
        self.assertEqual(args[-1], str(self.p["data"] / "logs"))
        (self.p["dest"] / "bin/provision-models.py").write_text("import sys; print(sys.argv[-1])\n")
        result = self.cmd("download-models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.p["data"] / "logs"))

    def test_unrelated_pid_is_not_running_or_killed(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            (self.p["var"] / "audiocpp.pid").write_text(json.dumps({"pid": child.pid, "identity": service.process_identity(child.pid)}))
            self.assertEqual(self.cmd("status").returncode, 3)
            self.assertEqual(self.cmd("stop").returncode, 0)
            self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait()

    def test_stale_start_time_never_matches(self):
        (self.p["var"] / "audiocpp.pid").write_text(json.dumps({"pid": os.getpid(), "identity": ["wrong", "boot"]}))
        self.assertFalse(service.running(self.p))

    def test_missing_runtime_asset_blocks_install(self):
        (self.p["dest"] / "assets/demo_voices/demo_3_woman.wav").unlink()
        with patch.object(service.subprocess, "Popen") as popen, self.assertRaises(FileNotFoundError):
            service.install(self.p)
        popen.assert_not_called()

    def test_download_error_exit_reaches_ssh_caller(self):
        (self.p["dest"] / "bin/provision-models.py").write_text("import sys; sys.exit(75)\n")
        self.assertEqual(self.cmd("download-models").returncode, 75)

    def test_upgrade_stops_downloader_and_child_only(self):
        ready = self.root / "child.pid"
        script = self.p["dest"] / "bin/provision-models.py"
        script.write_text("import pathlib, subprocess, sys, time\n"
                          "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                          f"pathlib.Path({str(ready)!r}).write_text(str(child.pid))\n"
                          "time.sleep(60)\n")
        child = subprocess.Popen([sys.executable, str(script)])
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        fd = None
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            fd = os.pidfd_open(int(ready.read_text()))
            result = subprocess.run(["bash", str(self.root / "cmd/upgrade_init")], env=self.env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            child.wait(timeout=5)
            self.assertTrue(select.select([fd], [], [], 0)[0])
            self.assertIsNone(unrelated.poll())
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait()
            unrelated.terminate()
            unrelated.wait()
            if fd is not None:
                if not select.select([fd], [], [], 0)[0]:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                os.close(fd)

    def test_start_stop_and_log_capture(self):
        self.fixture_server()
        try:
            result = self.cmd("start")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.cmd("status").returncode, 0)
            self.assertEqual(self.cmd("start").returncode, 0)
            self.assertIn("fixture server started", (self.p["data"] / "logs/server.log").read_text())
        finally:
            self.cmd("stop")
        self.assertEqual(self.cmd("status").returncode, 3)

    def test_install_callback_needs_no_path_environment(self):
        (self.p["dest"] / "bin/provision-models.py").write_text("import sys\nprint(sys.argv[-1])\n")
        result = self.install_callback({key: value for key, value in self.env.items() if key != "PATH"})
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = self.p["data"] / "logs/provision-launch.log"
        deadline = time.monotonic() + 5
        while not launch.read_text() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(launch.read_text().strip(), str(self.p["data"] / "logs"))
        self.assertFalse((self.p["data"] / "logs/service-error.log").exists())

    def test_start_needs_no_path_environment(self):
        # 第二种调用方式按名字找 python3（无 PATH 时 sys.executable 为空串），直接检验 service.py
        runners = [lambda action: ["/bin/bash", str(self.root / "cmd/main"), action],
                   lambda action: ["/bin/bash", "-c", 'exec python3 "$0" "$@"',
                                   str(service.SCRIPT), action, str(self.root)]]
        for run in runners:
            with self.subTest(command=run("start")[:3]):
                self.fixture_server()
                env = {key: value for key, value in self.env.items() if key != "PATH"}

                def cmd(action):
                    return subprocess.run(run(action), env=env, capture_output=True, text=True, timeout=30)

                try:
                    result = cmd("start")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(cmd("status").returncode, 0)
                finally:
                    cmd("stop")
                self.assertEqual(cmd("status").returncode, 3)
                self.assertIn("fixture server started", (self.p["data"] / "logs/server.log").read_text())

    def test_interpreter_is_absolute_and_replaces_empty_sys_executable(self):
        python = self.install()[0]
        self.assertTrue(os.path.isabs(python) and os.access(python, os.X_OK), python)
        with patch.dict(os.environ, {"AUDIOCPP_PYTHON": "/missing/python3"}, clear=True), \
                patch.object(service.shutil, "which", return_value=None), \
                patch.object(service.sys, "executable", ""), \
                patch.object(service.os, "access", return_value=False):
            with self.assertRaises(FileNotFoundError):
                service.interpreter()
        with patch.dict(os.environ, {}, clear=True), patch.object(service.shutil, "which", return_value=None), \
                patch.object(service.sys, "executable", ""):
            os.environ["AUDIOCPP_PYTHON"] = python
            self.assertEqual(service.interpreter(), python)

    def test_failure_details_reach_shared_log(self):
        (self.p["dest"] / "assets/demo_voices/demo_3_woman.wav").unlink()
        note = self.root / "note"
        env = {**self.env, "TRIM_TEMP_LOGFILE": str(note)}
        result = self.install_callback(env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("audio.cpp: 缺少参考音频资产", note.read_text())
        log = (self.p["data"] / "logs/service-error.log").read_text()
        self.assertIn("Traceback", log)
        self.assertIn("demo_3_woman.wav", log)

    def test_install_init_reports_missing_dependency(self):
        note = self.root / "note"
        env = {**self.env, "TRIM_TEMP_LOGFILE": str(note)}
        result = subprocess.run(["/bin/bash", str(self.root / "cmd/install_init")], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run(["/bin/bash", str(self.root / "cmd/install_init")],
                                env={**env, "PATH": str(self.root / "no-bin")},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn("curl", note.read_text())
        self.assertIn("curl", result.stderr)


class Moo(unittest.TestCase):
    def test_idempotence_and_immutable_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            index = temp / "moo.json"
            data = json.loads((ROOT / "moo.json").read_text())
            data["apps"]["audiocpp"]["releases"] = {}
            data["apps"]["audiocpp"].pop("version", None)
            index.write_text(json.dumps(data))
            fpk = temp / "test.fpk"
            def write_fpk(version, extra=""):
                content = f"appname = audiocpp\nversion = {version}\nplatform = x86\n{extra}".encode()
                with tarfile.open(fpk, "w:gz") as archive:
                    item = tarfile.TarInfo("manifest")
                    item.size = len(content)
                    archive.addfile(item, io.BytesIO(content))
            def update():
                return subprocess.run([sys.executable, str(ROOT / "tools/update_moo_json.py"), "--file", str(index),
                                       "--repo", "owner/repo", "--tag", "v0.9.5-000", "--fpk", str(fpk)],
                                      text=True, capture_output=True)
            write_fpk("0.9.5-000")
            self.assertEqual(update().returncode, 0)
            original = index.read_bytes()
            self.assertEqual(update().returncode, 0)
            self.assertEqual(index.read_bytes(), original)
            write_fpk("0.9.5-000", "description=changed\n")
            self.assertNotEqual(update().returncode, 0)
            self.assertEqual(index.read_bytes(), original)
            write_fpk("0.9.4-999")
            self.assertNotEqual(update().returncode, 0)
            self.assertEqual(index.read_bytes(), original)


class BuildMetadata(unittest.TestCase):
    def test_foreign_owned_checkouts_use_command_scoped_trust(self):
        script = (ROOT / "scripts/build-audiocpp.sh").read_text()
        code = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        expected = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        with tempfile.TemporaryDirectory(prefix="metadata test '") as tmp:
            folder = Path(tmp)
            src, conda, stage, repo = [folder / name for name in ("upstream", "conda", "stage", "packager")]
            for checkout in (src, repo):
                subprocess.run(["git", "clone", "--shared", "--no-checkout", str(ROOT), str(checkout)],
                               check=True, capture_output=True)
            (src / "LICENSE").write_text("fixture license")
            (conda / "conda-meta").mkdir(parents=True)
            (stage / "licenses").mkdir(parents=True)
            env = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "GIT_CONFIG_COUNT": "1",
                   "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                   "CXX": "fixture-cxx", "AUDIOCPP_VERSION": "0.9.5-002"}
            check_output = subprocess.check_output
            def output(command, **kwargs):
                if command[0] == "git":
                    return check_output(command, **kwargs)
                return {"fixture-cxx": "gcc 13.4.0\n", str(conda / "bin/conda"): "@EXPLICIT\n",
                        "dpkg-query": "git\tfixture\n"}[command[0]]
            with patch.dict(os.environ, env):
                for checkout in (src, repo):
                    result = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                            text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("dubious ownership", result.stderr)
                with patch.object(sys, "argv", ["-", str(src), str(conda), str(stage), str(repo)]), \
                        patch.object(subprocess, "check_output", side_effect=output):
                    exec(compile(code, "build-metadata", "exec"), {})
                for checkout in (src, repo):
                    result = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                            text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("dubious ownership", result.stderr)
            info = json.loads((stage / "build-info.json").read_text())
            self.assertEqual(info["upstream_sha"], expected)
            self.assertEqual(info["packager_sha"], expected)
            self.assertEqual(info["version"], "0.9.5-002")
            self.assertEqual((stage / "licenses/audio.cpp/LICENSE").read_text(), "fixture license")


class UpstreamDrift(unittest.TestCase):
    BUILD = """#!/usr/bin/env bash
apt-get install -y --no-install-recommends \\
    cmake make glslc
cmake -S "$SRC_DIR" -B "$SRC_DIR/build" \\
    -DCMAKE_BUILD_TYPE=Release -DAUDIOCPP_VERSION="${AUDIOCPP_VERSION:-dev}" \\
    -DENGINE_ENABLE_CUDA=OFF -DENGINE_ENABLE_VULKAN=ON -DENGINE_ENABLE_OPENMP=ON \\
    -DAUDIOCPP_DEPLOYMENT_BUILD=ON
cmake --build "$SRC_DIR/build" --target audiocpp_server --target audiocpp_cli
cp "$SRC_DIR/build/bin/$binary" "$STAGE/bin/"
cp "$SRC_DIR/assets/framework/models/silero_vad/silero_vad_16k.safetensors" "$STAGE/"
cp -a "$SRC_DIR/webui/native/demo_voices/." "$STAGE/assets/demo_voices/"
"""
    CMAKE = """cmake_minimum_required(VERSION 3.14)
set(AUDIOCPP_VERSION "dev" CACHE STRING "audio.cpp version string")
option(ENGINE_ENABLE_CUDA "cuda" OFF)
option(ENGINE_ENABLE_VULKAN "vulkan" ON)
option(ENGINE_ENABLE_OPENMP "openmp" ON)
option(AUDIOCPP_DEPLOYMENT_BUILD "deployment" OFF)
add_executable(audiocpp_server app/server/main.cpp)
add_executable(audiocpp_cli app/cli/main.cpp)
"""
    WORKFLOW = """name: release
env:
  CMAKE_ARGS: "-DAUDIOCPP_DEPLOYMENT_BUILD=ON"
jobs:
  windows:
    steps:
      - run: cmake -S . -B build -DENGINE_ENABLE_CUDA=ON
  linux-vulkan-portable:
    name: Ubuntu x64 (Vulkan portable)
    steps:
      - run: sudo apt-get update && sudo apt-get install -y build-essential cmake make glslc
      - run: |
          cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \\
            -DENGINE_ENABLE_CUDA=OFF -DENGINE_ENABLE_VULKAN=ON \\
            -DENGINE_ENABLE_OPENMP=ON -DAUDIOCPP_VERSION=0.9.7
"""
    SPEC = {
        "status": "supported",
        "tasks": ["tts"],
        "modes": ["offline"],
        "options": {"request": [{"name": "instruct"}], "session": [{"name": "weight_type"}]},
        "packages": [{"default": True, "files": ["Family-GGUF/family-q8_0.gguf"],
                      "download": {"repo": "audio-cpp/audio.cpp-gguf"}}],
    }
    LOCK = {"family": {"filename": "family-q8_0.gguf",
                       "hf": "audio-cpp/audio.cpp-gguf/resolve/abc/Family-GGUF/family-q8_0.gguf"}}
    TEMPLATE = {"default_session_options": {"family.weight_type": "q8_0"},
                "models": [{"family": "family", "task": "tts", "mode": "offline",
                            "default_request_options": {"instruct": "x"}}]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="audiocpp-drift-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo, self.src = self.root / "repo", self.root / "upstream"
        for folder in ("scripts", "payload/bin", "payload/etc"):
            (self.repo / folder).mkdir(parents=True)
        for folder in (".github/workflows", "assets/framework/models/silero_vad",
                       "webui/native/demo_voices", "model_specs"):
            (self.src / folder).mkdir(parents=True)
        self.write("scripts/build-audiocpp.sh", self.BUILD)
        self.write("payload/etc/models.lock.json", json.dumps(self.LOCK))
        self.write("payload/etc/server.json.template", json.dumps(self.TEMPLATE))
        self.write("payload/bin/service.py", "VOICE = 'demo_1_man.wav'\n")
        self.write(".github/workflows/release.yml", self.WORKFLOW)
        self.write("CMakeLists.txt", self.CMAKE)
        self.write("model_specs/family.json", json.dumps(self.SPEC))
        self.write("assets/framework/models/silero_vad/silero_vad_16k.safetensors", "x")
        self.write("webui/native/demo_voices/demo_1_man.wav", "x")

    def write(self, name, text):
        (self.src if not name.startswith(("scripts", "payload")) else self.repo).joinpath(name).write_text(text)

    def rewrite(self, name, old, new):
        path = self.repo / name if name.startswith(("scripts", "payload")) else self.src / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def test_matching_tree_has_nothing_to_report(self):
        self.assertEqual(upstream_drift.report(self.src, self.repo), ["未发现差异。"])

    def test_reports_flag_upstream_no_longer_declares(self):
        self.rewrite("CMakeLists.txt", 'option(ENGINE_ENABLE_OPENMP "openmp" ON)\n', "")
        self.assertIn("[编译开关] 上游已不再声明 ENGINE_ENABLE_OPENMP", upstream_drift.report(self.src, self.repo))

    def test_reports_new_upstream_flag_and_known_difference(self):
        self.rewrite(".github/workflows/release.yml", "-DENGINE_ENABLE_OPENMP=ON",
                     "-DENGINE_ENABLE_OPENMP=ON -DENGINE_ENABLE_NEW=ON -DENGINE_ENABLE_CUDA_GRAPHS=ON")
        report = upstream_drift.report(self.src, self.repo)
        self.assertIn("[编译开关] 上游传了而本包未传 ENGINE_ENABLE_NEW=ON", report)
        self.assertTrue(any(line.startswith("[编译开关] 已知差异 ENGINE_ENABLE_CUDA_GRAPHS ") for line in report))

    def test_reports_different_value_but_not_the_version(self):
        self.rewrite(".github/workflows/release.yml", "-DENGINE_ENABLE_OPENMP=ON", "-DENGINE_ENABLE_OPENMP=OFF")
        self.assertIn("[编译开关] 取值不同 ENGINE_ENABLE_OPENMP：上游 OFF，本包 ON",
                      upstream_drift.report(self.src, self.repo))

    def test_reports_new_system_package_but_not_build_essentials(self):
        self.rewrite(".github/workflows/release.yml", "cmake make glslc", "cmake make glslc libnew-dev")
        self.assertEqual(upstream_drift.report(self.src, self.repo), ["[系统依赖] 上游安装了而本包未安装 libnew-dev"])

    def test_reports_missing_resources_and_targets(self):
        (self.src / "webui/native/demo_voices/demo_1_man.wav").unlink()
        self.write("assets/framework/models/silero_vad/silero_vad_16k.safetensors", "")
        self.rewrite("CMakeLists.txt", "add_executable(audiocpp_cli app/cli/main.cpp)\n", "")
        report = upstream_drift.report(self.src, self.repo)
        for expected in ("[资源] 上游缺少演示音频 webui/native/demo_voices/demo_1_man.wav",
                         "[资源] 上游缺少 assets/framework/models/silero_vad/silero_vad_16k.safetensors",
                         "[资源] 上游不再声明构建目标 audiocpp_cli"):
            self.assertIn(expected, report)

    def test_reports_model_lock_drift(self):
        spec = json.loads(json.dumps(self.SPEC))
        spec["packages"][0]["files"] = ["Family-GGUF/family-q8_0-v2.gguf"]
        spec["packages"][0]["download"]["repo"] = "someone/else"
        self.write("model_specs/family.json", json.dumps(spec))
        self.write("payload/etc/models.lock.json", json.dumps({"family": self.LOCK["family"], "gone": {}}))
        report = upstream_drift.report(self.src, self.repo)
        for expected in ("[模型锁定] 上游 family 的默认包里没有 family-q8_0.gguf",
                         "[模型锁定] family 的下载仓库不同：本包锁定 audio-cpp/audio.cpp-gguf，上游 ['someone/else']",
                         "[模型锁定] 上游已没有 model_specs/gone.json，默认模型 None 可能不再受支持"):
            self.assertIn(expected, report)

    def test_reports_template_drift(self):
        spec = json.loads(json.dumps(self.SPEC))
        spec["status"], spec["options"] = "experimental", {"request": [{"name": "instruct_v2"}]}
        self.write("model_specs/family.json", json.dumps(spec))
        report = upstream_drift.report(self.src, self.repo)
        for expected in ("[模型配置] family 的上游状态是 experimental",
                         "[模型配置] family 的 instruct 选项上游已没有",
                         "[模型配置] family 的 weight_type 选项上游已没有"):
            self.assertIn(expected, report)

    def test_reports_broken_model_spec_without_losing_other_findings(self):
        self.write("model_specs/family.json", "{not json")
        self.assertEqual(upstream_drift.report(self.src, self.repo), [
            "[模型锁定] 上游 model_specs/family.json 不是合法的 JSON，无法对比",
            "[模型配置] 模板里的 family 没有对应的上游模型清单",
        ])

    def test_reports_changed_upstream_workflow(self):
        self.rewrite(".github/workflows/release.yml", "-DENGINE_ENABLE_VULKAN=ON", "-DENGINE_ENABLE_METAL=ON")
        report = upstream_drift.report(self.src, self.repo)
        self.assertIn("[编译开关] 没找到上游的 Vulkan 发布任务（.github/workflows/release.yml），无法对比上游新增的开关和系统依赖", report)
        self.rewrite(".github/workflows/release.yml", "glslc\n", "glslc libnew-dev\n")
        self.assertNotIn("libnew-dev", upstream_drift.report(self.src, self.repo))

    def test_script_reports_and_exits_cleanly_on_broken_input(self):
        script, summary = ROOT / "tools/upstream_drift.py", self.root / "summary.md"
        for target in (self.root / "missing", self.root):
            result = subprocess.run([sys.executable, str(script), str(target)], capture_output=True, text=True,
                                    env=dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)), timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.strip())
        self.assertIn("### 上游变更体检", summary.read_text())


class Syntax(unittest.TestCase):
    def test_shell_and_json(self):
        for folder in ("app/cmd", "scripts", "payload/bin"):
            for path in (ROOT / folder).iterdir():
                if path.is_file() and path.read_bytes().startswith((b"#!/bin/bash", b"#!/usr/bin/env bash")):
                    subprocess.run(["bash", "-n", str(path)], check=True)
        for path in list((ROOT / "payload/etc").iterdir()) + [ROOT / "moo.json", ROOT / "app/config/privilege", ROOT / "app/config/resource"]:
            json.loads(path.read_text())

    def test_required_stage_assets_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            check_payload.check_stage(Path(tmp))

    def test_archive_traversal_is_rejected(self):
        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode="w") as archive:
                item = tarfile.TarInfo("../escape")
                archive.addfile(item, io.BytesIO())
            stream.seek(0)
            with tarfile.open(fileobj=stream) as archive, self.assertRaises(ValueError):
                check_payload.archive_members(archive)

    def test_changelog_summary_and_section(self):
        changelog = load("changelog", "tools/changelog.py")
        text = ("# 更新日志\n\n## 0.9.7-004\n\n旧版。\n\n## 0.9.7-005\n\n首段摘要。\n\n"
                "- 细节一\n- 细节二\n\n## 0.9.8-000\n\n下一版。\n")
        self.assertEqual(changelog.summary(text, "0.9.7-005"), "首段摘要。")
        self.assertEqual(changelog.section(text, "0.9.7-005"), "首段摘要。\n\n- 细节一\n- 细节二")
        self.assertEqual(changelog.summary(text, "0.9.7-00"), "")
        self.assertEqual(changelog.section((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), "0.9.7-005").split("\n")[0],
                         changelog.summary((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), "0.9.7-005"))


if __name__ == "__main__":
    unittest.main()
