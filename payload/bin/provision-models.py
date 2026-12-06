#!/usr/bin/env python3
import fcntl
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import urllib.parse


BASES = {
    "modelscope": ("AUDIOCPP_MS_BASE_URL", "https://www.modelscope.cn/models"),
    "hf": ("AUDIOCPP_HF_BASE_URL", "https://huggingface.co"),
    "hf-mirror": ("AUDIOCPP_HF_MIRROR_BASE_URL", "https://hf-mirror.com"),
}
REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")
FILE_RE = re.compile(r"[\w./+\-]+")


def valid_spec(spec):
    size, digest = spec.get("size"), spec.get("sha256")
    return (isinstance(size, int) and not isinstance(size, bool) and size > 0
            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None)


def parse_download(origin):
    if not isinstance(origin, dict):
        raise ValueError("download 必须是对象")
    repo, file = origin.get("repo"), origin.get("file")
    if not (isinstance(repo, str) and REPO_RE.fullmatch(repo) and isinstance(file, str)
            and FILE_RE.fullmatch(file) and not file.startswith("/")
            and all(part not in (".", "..") for part in file.split("/"))):
        raise ValueError(f"download 需要有效的 repo（组织/仓库）和 file（仓库内路径）：{origin!r}")
    pinned = None
    if "sha256" in origin or "size" in origin:
        pinned = {"size": origin.get("size"), "sha256": str(origin.get("sha256", "")).lower()}
        if not valid_spec(pinned):
            raise ValueError(f"download 的 sha256 和 size 必须同时提供且有效：{file}")
    revision = origin.get("revision")
    if revision is not None and (not isinstance(revision, str) or not re.fullmatch(r"[\w.-]+", revision)):
        raise ValueError("download 的 revision 必须是分支名或提交哈希")
    return {"repo": repo, "file": file, "revision": revision, "pinned": pinned}


def remembered_spec(path, repo, file):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or (data.get("repo"), data.get("file")) != (repo, file):
            return None
        return {"size": data.get("size"), "sha256": data.get("sha256")} if valid_spec(data) else None
    except (OSError, ValueError):
        return None


def fetch_json(url):
    result = subprocess.run(["curl", "--fail", "--location", "--silent", "--show-error",
                             "--connect-timeout", "20", "--max-time", "60", url],
                            text=True, capture_output=True)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def remote_spec(source, base, repo, revision, file):
    """向源站查询文件的官方大小和 SHA256；查不到或不是 LFS 文件时返回 None。"""
    quoted = urllib.parse.quote(repo, safe="/")
    directory = "/".join(file.split("/")[:-1])
    try:
        if source == "modelscope":
            if not base.endswith("/models"):
                return None
            data = fetch_json(f"{base[:-len('/models')]}/api/v1/models/{quoted}/repo/files"
                              f"?Revision={revision}&Root={urllib.parse.quote(directory)}")
            entry = next(item for item in data["Data"]["Files"] if item.get("Path") == file)
            entry = {"Size": entry.get("Size"), "Sha256": entry.get("Sha256")}
        else:
            tree = f"{base}/api/models/{quoted}/tree/{revision}"
            data = fetch_json(tree + (f"/{urllib.parse.quote(directory)}" if directory else ""))
            entry = next(item for item in data if item.get("path") == file)
            entry = {"Size": entry.get("size"), "Sha256": (entry.get("lfs") or {}).get("oid")}
    except (AttributeError, KeyError, TypeError, StopIteration):
        return None
    if isinstance(entry["Sha256"], str):
        entry["Sha256"] = entry["Sha256"].lower()
    spec = {"size": entry["Size"], "sha256": entry["Sha256"]}
    return spec if valid_spec(spec) else None


ORDERS = {
    "modelscope": ["modelscope", "hf", "hf-mirror"],
    "hf": ["hf", "hf-mirror", "modelscope"],
    "hf-mirror": ["hf-mirror", "hf", "modelscope"],
}


def atomic_text(path, text):
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def verified(path, spec):
    if not path.is_file() or path.stat().st_size != spec["size"]:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if stream.read(4) != b"GGUF":
            return False
        stream.seek(0)
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == spec["sha256"]


def download(url, dest, spec, logger):
    # URL + content hash isolate resumable bytes from other mirrors and revisions.
    identity = hashlib.sha256((url + spec["sha256"]).encode()).hexdigest()[:20]
    partial = dest.with_name(dest.name + "." + identity + ".part")
    if verified(partial, spec):
        os.replace(partial, dest)
        return True
    if partial.exists() and partial.stat().st_size >= spec["size"]:
        partial.unlink()
    command = ["curl", "--fail", "--location", "--show-error", "--silent",
               "--connect-timeout", "20", "--max-time", "14400",
               "--speed-limit", "1024", "--speed-time", "120",
               "--retry", "3", "--retry-delay", "5", "--continue-at", "-",
               "--max-filesize", str(spec["size"]), "--output", str(partial), url]
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        output, _ = child.communicate()
    except BaseException:
        child.terminate()
        child.wait()
        raise
    if output:
        logger.info("curl: %s", output.decode(errors="replace").strip())
    if child.returncode == 0 and verified(partial, spec):
        os.replace(partial, dest)
        return True
    # A server ignoring Range needs a fresh retry, not the same failing offset forever.
    if partial.exists() and (child.returncode in (0, 33, 36) or partial.stat().st_size >= spec["size"]):
        partial.unlink()
    logger.error("下载或 SHA256/大小/GGUF 校验失败：%s", dest.name)
    return False


def provision(config, bin_dir, log_dir):
    log_dir.mkdir(parents=True, exist_ok=True)
    lock = (config.parent / ".model-download.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        print("已有模型下载任务运行中；本次未启动。", file=sys.stderr)
        return 75
    with lock:
        status = log_dir / "model-download.status"
        logger = logging.getLogger("models")
        logger.setLevel(logging.INFO)
        handler = RotatingFileHandler(log_dir / "model-download.log", maxBytes=5 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        atomic_text(status, "running\n")
        try:
            source = os.environ.get("AUDIOCPP_MODEL_SOURCE", "modelscope").lower()
            if source not in ORDERS:
                raise ValueError("AUDIOCPP_MODEL_SOURCE 必须是 modelscope、hf 或 hf-mirror")
            data = json.loads(config.read_text(encoding="utf-8"))
            specs = json.loads((bin_dir.parent / "etc/models.lock.json").read_text(encoding="utf-8"))
            if not isinstance(data.get("models"), list) or not data["models"]:
                raise ValueError("配置必须包含非空 models 数组")
            failed = False
            bases = {}

            def base_url(src):
                if src not in bases:
                    key, default = BASES[src]
                    base = os.environ.get(key, default).rstrip("/")
                    if not base.startswith(("https://", "http://")):
                        raise ValueError(f"{key} 必须使用 HTTP(S)")
                    bases[src] = base
                return bases[src]

            for model in data["models"]:
                raw = model.get("path")
                if not isinstance(raw, str) or not raw:
                    raise ValueError("每个模型必须包含非空 path")
                dest = Path(raw)
                if not dest.is_absolute():
                    dest = config.parent / dest
                family = model.get("family")
                locked, location = specs.get(family), None
                if locked and dest.name == locked["filename"]:
                    spec = locked
                else:
                    # 只有写了 download 来源的模型才归下载器管理，且必须是单个 GGUF 文件
                    if model.get("download") is None:
                        if locked:
                            logger.warning("%s 是默认模型族，但文件名不是锁定的 %s，也没有 download 来源，不自动下载：%s",
                                           family, locked["filename"], dest)
                        else:
                            logger.warning("没有 download 来源，不由下载器管理，请自行准备：%s", dest)
                        continue
                    location = parse_download(model["download"])
                    repo, file = location["repo"], location["file"]
                    spec = location["pinned"]
                    if not spec:
                        # 已下载的文件按首次下载时记下的哈希校验，离线也能确认，不必每次问源站
                        sidecar = dest.with_name(dest.name + ".source.json")
                        known = remembered_spec(sidecar, repo, file)
                        if known and verified(dest, known):
                            logger.info("按首次下载记录的 SHA256 校验通过，跳过：%s", dest)
                            continue
                        for src in ORDERS[source]:
                            base = base_url(src)
                            default = "master" if src == "modelscope" else "main"
                            spec = remote_spec(src, base, repo, location["revision"] or default, file)
                            if spec:
                                logger.info("源站 %s 给出 %s 的大小和 SHA256", src, file)
                                break
                        else:
                            spec = None
                        if not spec:
                            logger.error("各源站都查不到 %s 的大小和 SHA256，拒绝无校验下载；可在 download 里写 sha256 和 size", file)
                            failed = True
                            continue
                    suffix = lambda default: f"{repo}/resolve/{location['revision'] or default}/{file}"
                    spec = {**spec, "modelscope": suffix("master"), "hf": suffix("main")}
                if verified(dest, spec):
                    logger.info("SHA256 校验通过，跳过：%s", dest)
                    continue
                if dest.exists():
                    logger.warning("现有模型校验失败，保留原文件直到替换成功：%s", dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.with_name(dest.name + ".download.lock").open("a") as model_lock:
                    fcntl.flock(model_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    for src in ORDERS[source]:
                        suffix = spec["modelscope" if src == "modelscope" else "hf"]
                        logger.info("尝试 %s → %s", src, dest)
                        if download(base_url(src) + "/" + suffix, dest, spec, logger):
                            logger.info("校验及保存完成：%s", dest)
                            if location and not location["pinned"]:
                                atomic_text(sidecar, json.dumps({"repo": repo, "file": file, "size": spec["size"],
                                                                 "sha256": spec["sha256"]}) + "\n")
                            break
                    else:
                        failed = True
            atomic_text(status, "failed\n" if failed else "done\n")
            return 1 if failed else 0
        except (Exception, KeyboardInterrupt) as exc:
            logger.error("下载失败：%s", exc)
            atomic_text(status, "failed\n")
            return 1
        finally:
            logger.removeHandler(handler)
            handler.close()


def interrupted(signum, frame):
    raise KeyboardInterrupt(f"收到信号 {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if len(sys.argv) not in (3, 4):
            raise ValueError("用法：provision-models.sh <server.json> <bin_dir> [log_dir]")
        config = Path(sys.argv[1]).resolve(strict=True)
        bin_dir = Path(sys.argv[2]).resolve(strict=True)
        logs = Path(sys.argv[3]) if len(sys.argv) == 4 else config.parent / "logs"
        sys.exit(provision(config, bin_dir, logs))
    except (OSError, ValueError) as exc:
        print(f"provision: {exc}", file=sys.stderr)
        sys.exit(1)
