#!/usr/bin/env python3
"""上游变更体检：把上游源码与本仓库的构建配方、资源引用和模型锁定逐项对比，只报告不修改。"""
import argparse
import json
import os
import re
import sys
import traceback
from pathlib import Path

# 上游 Vulkan 发布任务里有、本包有意不跟的开关及原因
KNOWN_DIFFERENCES = {
    "ENGINE_ENABLE_CUDA_GRAPHS": "只对 CUDA 后端生效，本包只用 Vulkan",
    "AUDIOCPP_BUILD_C_API": "本包只用 audiocpp_server 和 audiocpp_cli，不构建 C 接口库",
}
# 上游用 apt 装的这些包，本包由列出的 apt 包和 conda 工具链覆盖
APT_EQUIVALENTS = {"build-essential": {"make"}}
# 只比较是否传递、不比较取值的开关
NAME_ONLY_FLAGS = {"AUDIOCPP_VERSION"}
# 上游 model_specs 里出现过的 status 取值
KNOWN_STATUSES = {"community", "experimental", "supported", "testing", "wip"}
# 默认模型应当保持的支持状态
DEFAULT_MODEL_STATUSES = {"supported", "community"}
FLAG = re.compile(r"-D([A-Za-z0-9_]+)(?:=([^\s\"']*))?")


def read(path):
    return path.read_text(encoding="utf-8", errors="replace")


def shell_command(script, start):
    """取脚本里以 start 开头的那条命令，续行已拼接；找不到返回 None。"""
    lines = script.splitlines()
    for number, line in enumerate(lines):
        if not line.startswith(start):
            continue
        parts = []
        for part in lines[number:]:
            parts.append(part.rstrip("\\").rstrip())
            if not part.rstrip().endswith("\\"):
                break
        return " ".join(parts)
    return None


def flags(command):
    return {match.group(1): match.group(2) for match in FLAG.finditer(command or "")}


def cmake_text(upstream):
    files = []
    for pattern in ("CMakeLists.txt", "*.cmake"):
        for path in upstream.rglob(pattern):
            if not {"build", ".git"} & set(path.relative_to(upstream).parts):
                files.append(path)
    return "\n".join(read(path) for path in sorted(files))


def declared_options(text):
    names = set(re.findall(r"\boption\(\s*([A-Za-z0-9_]+)", text))
    names |= set(re.findall(r"\bset\(\s*([A-Za-z0-9_]+)\s[^\n]*\bCACHE\b", text))
    return names


def workflow_jobs(text):
    """把上游发布工作流按顶层任务切开，返回 {任务 id: 任务文本}。"""
    jobs, current = {}, None
    for line in text.splitlines():
        found = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if found:
            current = found.group(1)
            jobs[current] = []
        if current is not None:
            jobs[current].append(line)
    return {key: "\n".join(lines) for key, lines in jobs.items()}


def vulkan_jobs(text):
    """取面向 Linux 的 Vulkan 发布任务；工作流结构变了就返回 None。"""
    if not re.search(r"(?m)^jobs:\s*$", text):
        return None
    jobs = {key: body for key, body in workflow_jobs(text).items()
            if "ENGINE_ENABLE_VULKAN=ON" in body and "ENGINE_ENABLE_CUDA=OFF" in body}
    return jobs or None


def global_flags(text):
    args = re.search(r"(?m)^\s+CMAKE_ARGS:\s*[\"']?(.*?)[\"']?\s*$", text.split("\njobs:", 1)[0])
    return flags(args.group(1)) if args else {}


def apt_packages(text):
    names = set()
    for match in re.finditer(r"apt-get\s+(?:-\S+\s+)*install\s+([^\n|&;]*)", text.replace("\\\n", " ")):
        for token in match.group(1).split():
            if not token.startswith("-"):
                names.add(token.split("=")[0])
    return names


def flag_findings(build, upstream):
    ours = flags(shell_command(build, 'cmake -S "$SRC_DIR" -B'))
    if not ours:
        return ["[编译开关] 没找到构建脚本里的 cmake 命令，无法对比编译开关"]
    declared = declared_options(cmake_text(upstream))
    findings = [f"[编译开关] 上游已不再声明 {name}" for name in sorted(set(ours) - declared)
                if not name.startswith("CMAKE_")]

    release = read(upstream / ".github/workflows/release.yml") if (upstream / ".github/workflows/release.yml").is_file() else ""
    jobs = vulkan_jobs(release)
    if jobs is None:
        findings.append("[编译开关] 没找到上游的 Vulkan 发布任务（.github/workflows/release.yml），无法对比上游新增的开关和系统依赖")
        return findings, None
    theirs = global_flags(release)
    for body in jobs.values():
        for name, value in flags(body).items():
            theirs.setdefault(name, value)
    findings += [f"[编译开关] 上游传了而本包未传 {name}={theirs[name]}" for name in sorted(set(theirs) - set(ours))
                if not name.startswith("CMAKE_") and name not in KNOWN_DIFFERENCES]
    findings += [f"[编译开关] 已知差异 {name} 上游传了而本包未传（{reason}）"
                 for name, reason in sorted(KNOWN_DIFFERENCES.items()) if name in theirs and name not in ours]
    findings += [f"[编译开关] 取值不同 {name}：上游 {theirs[name]}，本包 {ours[name]}"
                 for name in sorted(set(theirs) & set(ours))
                 if name not in NAME_ONLY_FLAGS and not name.startswith("CMAKE_") and theirs[name] != ours[name]]
    return findings, jobs


def resource_findings(build, repo, upstream):
    findings = []
    cmake = cmake_text(upstream)
    build_command = shell_command(build, "cmake --build")
    for target in sorted(set(re.findall(r"--target\s+(\S+)", build_command or ""))):
        if not re.search(r"add_executable\(\s*%s\b" % re.escape(target), cmake):
            findings.append(f"[资源] 上游不再声明构建目标 {target}")
    for source in sorted(set(re.findall(r'\bcp\s+[^|;&\n]*?"\$SRC_DIR/([^"$]+)"', build))):
        path = upstream / source.rstrip("/.")
        if not path.exists() or (path.is_dir() and not any(path.iterdir())) or (path.is_file() and not path.stat().st_size):
            findings.append(f"[资源] 上游缺少 {source.rstrip('/.')}")
    payload = "\n".join(read(path) for path in sorted((repo / "payload").rglob("*"))
                        if path.is_file() and path.suffix in {".py", ".json", ".template"})
    voices = upstream / "webui/native/demo_voices"
    for name in sorted(set(re.findall(r"demo_[A-Za-z0-9_]+\.wav", payload))):
        if not (voices / name).is_file():
            findings.append(f"[资源] 上游缺少演示音频 webui/native/demo_voices/{name}")
    return findings


def spec_findings(spec, family, model, config):
    status = spec.get("status")
    prefix = f"[模型配置] {family}"
    if status not in KNOWN_STATUSES:
        yield f"{prefix} 的状态标记 {status!r} 不在本脚本已知的取值里"
    elif status not in DEFAULT_MODEL_STATUSES:
        yield f"{prefix} 的上游状态是 {status}"
    for key in ("task", "mode"):
        if model.get(key) not in spec.get(key + "s", []):
            yield f"{prefix} 的 {key} {model.get(key)!r} 不在上游支持的范围里"

    def option_names(group):
        options = spec.get("options", {}).get(group, [])
        return {option.get("name") for option in options if isinstance(option, dict)} if isinstance(options, list) else set()

    for key in sorted(model.get("default_request_options", {})):
        if key not in option_names("request"):
            yield f"{prefix} 的 {key} 选项上游已没有"
    for key in sorted(config.get("default_session_options", {})):
        owner, _, name = key.partition(".")
        if owner == family and name not in option_names("session"):
            yield f"{prefix} 的 {name} 选项上游已没有"


def model_findings(lock, template, upstream):
    findings = []
    specs = upstream / "model_specs"
    loaded = {}
    for family, entry in lock.items():
        path = specs / f"{family}.json"
        if not path.is_file():
            findings.append(f"[模型锁定] 上游已没有 model_specs/{family}.json，默认模型 {entry.get('filename')} 可能不再受支持")
            continue
        try:
            spec = json.loads(read(path))
        except ValueError:
            findings.append(f"[模型锁定] 上游 model_specs/{family}.json 不是合法的 JSON，无法对比")
            continue
        loaded[family] = spec
        packages = [package for package in spec.get("packages", []) if package.get("default")]
        files = {os.path.basename(file) for package in packages for file in package.get("files", [])}
        if entry.get("filename") not in files:
            findings.append(f"[模型锁定] 上游 {family} 的默认包里没有 {entry.get('filename')}")
        repos = {package.get("download", {}).get("repo") for package in packages if package.get("download")}
        locked = entry.get("hf", "").split("/resolve/")[0]
        if repos and locked not in repos:
            findings.append(f"[模型锁定] {family} 的下载仓库不同：本包锁定 {locked}，上游 {sorted(repos)}")
    config = json.loads(read(template))
    for model in config.get("models", []):
        family = model.get("family")
        if family not in loaded:
            findings.append(f"[模型配置] 模板里的 {family} 没有对应的上游模型清单")
            continue
        findings += list(spec_findings(loaded[family], family, model, config))
    return findings


def report(upstream, repo):
    build = read(repo / "scripts/build-audiocpp.sh")
    findings, jobs = flag_findings(build, upstream)
    if jobs is not None:
        ours = apt_packages(shell_command(build, "apt-get install"))
        theirs = set().union(*(apt_packages(body) for body in jobs.values()))
        missing = {name for name in theirs - ours
                   if name not in APT_EQUIVALENTS or not APT_EQUIVALENTS[name] <= ours}
        findings += [f"[系统依赖] 上游安装了而本包未安装 {name}" for name in sorted(missing)]
    findings += resource_findings(build, repo, upstream)
    findings += model_findings(json.loads(read(repo / "payload/etc/models.lock.json")),
                               repo / "payload/etc/server.json.template", upstream)
    return findings or ["未发现差异。"]


def main():
    parser = argparse.ArgumentParser(description="上游变更体检，只报告不修改")
    parser.add_argument("upstream", type=Path, help="上游 audio.cpp 源码目录")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent, help="本仓库目录")
    args = parser.parse_args()
    try:
        lines = report(args.upstream, args.repo)
    except Exception:
        lines = ["脚本自身出错，未能完成对比（不影响构建）：", traceback.format_exc().rstrip()]
    text = "\n".join(lines)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"\n### 上游变更体检\n\n```\n{text}\n```\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
