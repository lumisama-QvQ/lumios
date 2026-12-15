#!/usr/bin/env python3
"""对比新旧镜像清单，调用 DeepSeek 生成更新摘要并输出 GitHub Release 正文。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = "deepseek-chat"
MAX_RELEASE_BODY_CHARS = 115_000
MAX_PROMPT_PACKAGES = 250

# lumios 关注的重点软件包及展示名称
CORE_PACKAGES: list[tuple[str, str]] = [
    ("kernel-core", "Kernel"),
    ("kmod-nvidia", "NVIDIA kmod"),
    ("nvidia-kmod-common", "NVIDIA Common"),
    ("xorg-x11-drv-nvidia", "NVIDIA Driver"),
    ("mutter", "Mutter (patched)"),
    ("gnome-shell", "GNOME Shell"),
    ("gdm", "GDM"),
    ("gtk4", "GTK4"),
    ("libadwaita", "Libadwaita"),
    ("mesa-dri-drivers", "Mesa DRI"),
    ("mesa-vulkan-drivers", "Mesa Vulkan"),
    ("systemd", "systemd"),
    ("bootc", "bootc"),
    ("ostree", "ostree"),
    ("podman", "Podman"),
    ("NetworkManager", "NetworkManager"),
    ("pipewire", "PipeWire"),
    ("firefox", "Firefox"),
    ("clash-verge-rev", "Clash Verge Rev"),
    ("1password", "1Password"),
    ("morewaita-icon-theme", "MoreWaita"),
    ("gnome-tweaks", "GNOME Tweaks"),
    ("ibus-rime", "IBus Rime"),
    ("fish", "Fish"),
    ("micro", "Micro"),
    ("kexec-tools", "kexec-tools"),
]


def load_json(path: str | None) -> dict[str, Any] | None:
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def short_digest(digest: str) -> str:
    if not digest:
        return "-"
    if digest.startswith("sha256:"):
        return digest[:19]
    return digest[:12]


def format_pkg_display(key: str, meta: dict[str, Any], all_names: set[str]) -> str:
    name = meta.get("name") or key
    arch = meta.get("arch") or ""
    if arch and arch not in ("x86_64", "noarch") and name in all_names:
        return f"{name}.{arch}"
    return name


def find_core_pkg(rpms: dict[str, Any], target_name: str) -> tuple[str, str] | None:
    """按包名查找核心包版本，优先 x86_64/noarch，并兼容 kmod-nvidia-* 前缀。"""
    for suffix in (".x86_64", ".noarch", ""):
        key = f"{target_name}{suffix}"
        if key in rpms:
            return target_name, rpms[key]["evr"]
    # 兼容版本化或带内核后缀的包（如 kmod-nvidia-6.x）
    matches = [
        (k, v)
        for k, v in rpms.items()
        if v.get("name") == target_name or v.get("name", "").startswith(f"{target_name}-")
    ]
    if matches:
        matches.sort(key=lambda item: item[0])
        _, v = matches[0]
        return v.get("name", target_name), v.get("evr", "")
    return None


def compute_rpm_diff(
    prev_rpms: dict[str, Any], curr_rpms: dict[str, Any]
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    prev_keys = set(prev_rpms.keys())
    curr_keys = set(curr_rpms.keys())

    # 识别存在多架构的包名，用于更清晰地展示
    name_arches: dict[str, set[str]] = {}
    for meta in list(prev_rpms.values()) + list(curr_rpms.values()):
        n = meta.get("name", "")
        a = meta.get("arch", "")
        if n:
            name_arches.setdefault(n, set()).add(a)
    multiarch_names = {n for n, arches in name_arches.items() if len(arches) > 1}

    def disp(key: str, meta: dict[str, Any]) -> str:
        name = meta.get("name") or key
        arch = meta.get("arch") or ""
        if name in multiarch_names and arch:
            return f"{name}.{arch}"
        return name

    upgraded: list[dict[str, str]] = []
    for key in sorted(prev_keys & curr_keys):
        old_evr = prev_rpms[key].get("evr", "")
        new_evr = curr_rpms[key].get("evr", "")
        if old_evr != new_evr:
            upgraded.append(
                {
                    "name": disp(key, curr_rpms[key]),
                    "pkg_name": curr_rpms[key].get("name", key),
                    "old": old_evr,
                    "new": new_evr,
                }
            )

    added: list[dict[str, str]] = []
    for key in sorted(curr_keys - prev_keys):
        added.append(
            {
                "name": disp(key, curr_rpms[key]),
                "pkg_name": curr_rpms[key].get("name", key),
                "new": curr_rpms[key].get("evr", ""),
            }
        )

    removed: list[dict[str, str]] = []
    for key in sorted(prev_keys - curr_keys):
        removed.append(
            {
                "name": disp(key, prev_rpms[key]),
                "pkg_name": prev_rpms[key].get("name", key),
                "old": prev_rpms[key].get("evr", ""),
            }
        )

    return upgraded, added, removed


def ext_version_label(ext: dict[str, Any]) -> str:
    vname = (ext.get("version_name") or "").strip()
    ver = (ext.get("version") or "").strip()
    if vname and ver and vname != ver:
        return f"{vname} (v{ver})"
    if vname:
        return vname
    if ver:
        return f"v{ver}"
    return "unknown"


def compute_ext_diff(
    prev_exts: dict[str, Any], curr_exts: dict[str, Any]
) -> dict[str, list[dict[str, str]]]:
    prev_keys = set(prev_exts.keys())
    curr_keys = set(curr_exts.keys())
    changed, added, removed = [], [], []

    for uuid in sorted(prev_keys & curr_keys):
        old_v = ext_version_label(prev_exts[uuid])
        new_v = ext_version_label(curr_exts[uuid])
        if old_v != new_v:
            changed.append(
                {
                    "uuid": uuid,
                    "name": curr_exts[uuid].get("name") or uuid,
                    "old": old_v,
                    "new": new_v,
                }
            )

    for uuid in sorted(curr_keys - prev_keys):
        added.append(
            {
                "uuid": uuid,
                "name": curr_exts[uuid].get("name") or uuid,
                "new": ext_version_label(curr_exts[uuid]),
            }
        )

    for uuid in sorted(prev_keys - curr_keys):
        removed.append(
            {
                "uuid": uuid,
                "name": prev_exts[uuid].get("name") or uuid,
                "old": ext_version_label(prev_exts[uuid]),
            }
        )

    return {"changed": changed, "added": added, "removed": removed}


def collect_git_commits(prev_tag: str | None) -> list[str]:
    if not prev_tag:
        return []
    check = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/tags/{prev_tag}"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        # 若本地未拉全 tag，尝试直接用 tag 名解析
        check = subprocess.run(
            ["git", "rev-parse", "--verify", prev_tag],
            capture_output=True,
            text=True,
        )
        if check.returncode != 0:
            return []

    res = subprocess.run(
        ["git", "log", "--no-merges", "--pretty=format:%h %s (%an)", f"{prev_tag}..HEAD"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def prioritize_packages(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """优先保留非 *-devel/lib* 主包给 LLM，保证海量重建时关键升级不被截断。"""
    core_set = {name for name, _ in CORE_PACKAGES}

    def rank(item: dict[str, str]) -> tuple[int, str]:
        pkg = item["pkg_name"]
        if pkg in core_set:
            return (0, pkg)
        if pkg.endswith(("-devel", "-debuginfo", "-debugsource")):
            return (3, pkg)
        if pkg.startswith("lib") or pkg.endswith("-libs"):
            return (2, pkg)
        return (1, pkg)

    return sorted(items, key=rank)


def build_deepseek_prompt(
    release_tag: str,
    prev_tag: str | None,
    curr: dict[str, Any],
    prev: dict[str, Any] | None,
    core_rows: list[dict[str, str]],
    upgraded: list[dict[str, str]],
    added: list[dict[str, str]],
    removed: list[dict[str, str]],
    ext_diff: dict[str, list[dict[str, str]]],
    commits: list[str],
) -> str:
    payload: dict[str, Any] = {
        "release_tag": release_tag,
        "prev_tag": prev_tag or "无（首次基线）",
        "is_baseline": prev is None,
        "base_image": curr.get("base_image", ""),
        "base_digest_changed": bool(
            prev and prev.get("base_digest") and curr.get("base_digest") and prev.get("base_digest") != curr.get("base_digest")
        ),
        "os": curr.get("os_release", {}).get("PRETTY_NAME", ""),
        "core_components": core_rows,
        "counts": {
            "upgraded_rpms": len(upgraded),
            "added_rpms": len(added),
            "removed_rpms": len(removed),
            "ext_changed": len(ext_diff["changed"]),
            "repo_commits": len(commits),
        },
        "repo_commits": commits[:30],
        "extensions_diff": ext_diff,
    }

    if prev is not None:
        prio_up = prioritize_packages(upgraded)[:MAX_PROMPT_PACKAGES]
        payload["upgraded_rpms_sample"] = [
            f"{p['name']}: {p['old']} -> {p['new']}" for p in prio_up
        ]
        if len(upgraded) > len(prio_up):
            payload["upgraded_rpms_omitted"] = len(upgraded) - len(prio_up)
        payload["added_rpms_sample"] = [
            f"{p['name']} ({p['new']})" for p in prioritize_packages(added)[:60]
        ]
        payload["removed_rpms_sample"] = [
            f"{p['name']} ({p['old']})" for p in prioritize_packages(removed)[:60]
        ]

    return json.dumps(payload, ensure_ascii=False, indent=2)


def call_deepseek(api_key: str, prompt_json: str) -> str | None:
    system_prompt = (
        "你是 Linux 定制镜像（基于 Fedora Silverblue / BlueBuild 的 lumios）的发布说明撰写助手。"
        "请根据提供的 JSON 构建对比数据，用简洁、客观、直接的中文总结本次更新。\n"
        "输出要求：\n"
        "1. 第一段用 1-2 句话直接给出核心结论（如是否包含内核/NVIDIA/GNOME/关键桌面软件升级，或是基线版本）。\n"
        "2. 用简短分组列表总结上游更新要点（例如：内核与驱动、GNOME 与合成器、系统底层与图形栈、应用与扩展），"
        "并在涉及仓库改动时单列“本仓库改动”。\n"
        "3. 严格以输入 JSON 为准，只引用输入中明确出现的包名、版本号和 commit，严禁推测或编造未在输入中出现的上游修复内容或版本号。\n"
        "4. 没有变化的类别直接省略，不要凑字数，不写空洞的总结语。"
    )

    body = json.dumps(
        {
            "model": DEEPSEEK_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"以下是本次云构建的对比数据：\n```json\n{prompt_json}\n```"},
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
            "stream": False,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"].strip()
        return content or None
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
        print(f"[generate-release] WARNING: DeepSeek API failed, using fallback summary: {exc}", file=sys.stderr)
        return None


def build_fallback_summary(
    prev: dict[str, Any] | None,
    core_rows: list[dict[str, str]],
    upgraded: list[dict[str, str]],
    added: list[dict[str, str]],
    removed: list[dict[str, str]],
    ext_diff: dict[str, list[dict[str, str]]],
    commits: list[str],
) -> str:
    if prev is None:
        return (
            f"本次为首个基线 Release，包含 `{len(core_rows)}` 项核心组件记录，"
            "后续每日/每次构建将基于本版本自动对比软件包升级与上游变更。"
        )

    changed_core = [r for r in core_rows if r["changed"]]
    lines = [
        f"相比上一版本，本次构建共有 **{len(upgraded)}** 个软件包升级、"
        f"**{len(added)}** 个新增、**{len(removed)}** 个移除"
        + (f"，GNOME 扩展变更 **{len(ext_diff['changed']) + len(ext_diff['added']) + len(ext_diff['removed'])}** 项" if any(ext_diff.values()) else "")
        + (f"，仓库新增 **{len(commits)}** 个提交。" if commits else "。")
    ]
    if changed_core:
        lines.append("")
        lines.append("重点升级：" + "、".join(f"`{r['label']}` ({r['old']} → {r['new']})" for r in changed_core))
    return "\n".join(lines)


def render_markdown(
    release_tag: str,
    prev_tag: str | None,
    curr: dict[str, Any],
    prev: dict[str, Any] | None,
    summary_text: str,
    summary_source: str,
    core_rows: list[dict[str, str]],
    upgraded: list[dict[str, str]],
    added: list[dict[str, str]],
    removed: list[dict[str, str]],
    ext_diff: dict[str, list[dict[str, str]]],
    commits: list[str],
    truncate_details: bool,
) -> str:
    image_ref = curr.get("image", "")
    base_image = curr.get("base_image", "")
    os_name = curr.get("os_release", {}).get("PRETTY_NAME") or "Fedora Silverblue"
    kernels = ", ".join(curr.get("kernels") or []) or "-"

    parts: list[str] = []
    parts.append(f"## 更新摘要{summary_source}\n\n{summary_text}")

    # 核心组件版本表
    parts.append("\n## 核心组件版本\n")
    if prev is None:
        parts.append("| 组件 | 软件包 | 当前版本 |")
        parts.append("| --- | --- | --- |")
        for row in core_rows:
            parts.append(f"| {row['label']} | `{row['pkg']}` | `{row['new']}` |")
    else:
        changed_core = [r for r in core_rows if r["changed"]]
        unchanged_core = [r for r in core_rows if not r["changed"]]
        if changed_core:
            parts.append("| 组件 | 软件包 | 上一版本 | 当前版本 |")
            parts.append("| --- | --- | --- | --- |")
            for row in changed_core:
                parts.append(f"| {row['label']} | `{row['pkg']}` | `{row['old']}` | `{row['new']}` |")
        else:
            parts.append("核心关注组件相比上一版本无版本变化。")

        if unchanged_core:
            parts.append("\n<details>")
            parts.append("<summary>未变化的核心组件当前版本</summary>\n")
            parts.append("| 组件 | 软件包 | 当前版本 |")
            parts.append("| --- | --- | --- |")
            for row in unchanged_core:
                parts.append(f"| {row['label']} | `{row['pkg']}` | `{row['new']}` |")
            parts.append("\n</details>")

    # 本仓库变更
    if commits:
        parts.append("\n## 本仓库变更\n")
        for c in commits:
            parts.append(f"- {c}")

    # GNOME 扩展变化
    if any(ext_diff.values()):
        parts.append("\n## GNOME 扩展变更\n")
        for item in ext_diff["changed"]:
            parts.append(f"- **升级** `{item['name']}` (`{item['uuid']}`): `{item['old']}` → `{item['new']}`")
        for item in ext_diff["added"]:
            parts.append(f"- **新增** `{item['name']}` (`{item['uuid']}`): `{item['new']}`")
        for item in ext_diff["removed"]:
            parts.append(f"- **移除** `{item['name']}` (`{item['uuid']}`): `{item['old']}`")

    # 镜像元数据
    parts.append("\n## 镜像信息\n")
    parts.append(f"- **镜像**: `{image_ref}` (`{short_digest(curr.get('digest', ''))}`)")
    if base_image:
        base_info = f"`{base_image}` (`{short_digest(curr.get('base_digest', ''))}`)"
        if prev and prev.get("base_digest") and curr.get("base_digest") and prev["base_digest"] != curr["base_digest"]:
            base_info += f"（上一版 `{short_digest(prev['base_digest'])}`）"
        parts.append(f"- **上游基座**: {base_info}")
    parts.append(f"- **系统**: {os_name} | **Kernel**: `{kernels}`")
    if prev_tag:
        parts.append(f"- **对比基准**: `{prev_tag}` → `{release_tag}`")

    # 完整 RPM 变更明细
    if prev is not None and (upgraded or added or removed):
        parts.append("\n## 软件包变更明细\n")
        parts.append(
            f"共 **升级 {len(upgraded)}** 个 / **新增 {len(added)}** 个 / **移除 {len(removed)}** 个 RPM 软件包。"
        )

        def append_rpm_section(title: str, rows: list[str], limit: int | None) -> None:
            if not rows:
                return
            shown = rows[:limit] if limit is not None else rows
            parts.append(f"\n<details>\n<summary>{title} ({len(rows)})</summary>\n")
            parts.append("```text")
            parts.extend(shown)
            if len(rows) > len(shown):
                parts.append(f"... 其余 {len(rows) - len(shown)} 项已省略，完整清单见附件 diff-report.md")
            parts.append("```\n</details>")

        up_lines = [f"{p['name']}: {p['old']} -> {p['new']}" for p in upgraded]
        add_lines = [f"+ {p['name']} {p['new']}" for p in added]
        rem_lines = [f"- {p['name']} {p['old']}" for p in removed]

        limit = 300 if truncate_details else None
        append_rpm_section("升级的软件包", up_lines, limit)
        append_rpm_section("新增的软件包", add_lines, limit)
        append_rpm_section("移除的软件包", rem_lines, limit)

    return "\n".join(parts).strip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--curr", required=True, help="Path to current manifest.json")
    parser.add_argument("--prev", default="", help="Path to previous manifest.json")
    parser.add_argument("--prev-tag", default="", help="Previous GitHub release tag")
    parser.add_argument("--release-tag", required=True, help="Target release tag")
    parser.add_argument("--out-body", required=True, help="Output release body markdown path")
    parser.add_argument("--out-diff", required=True, help="Output full diff report markdown path")
    parser.add_argument("--github-output", default="", help="Optional GITHUB_OUTPUT file path")
    args = parser.parse_args()

    curr = load_json(args.curr)
    if not curr:
        print(f"ERROR: current manifest not found: {args.curr}", file=sys.stderr)
        return 1
    prev = load_json(args.prev) if args.prev else None
    prev_tag = args.prev_tag.strip() or None

    curr_rpms = curr.get("rpms") or {}
    prev_rpms = (prev.get("rpms") or {}) if prev else {}

    if prev is not None:
        upgraded, added, removed = compute_rpm_diff(prev_rpms, curr_rpms)
        ext_diff = compute_ext_diff(prev.get("extensions") or {}, curr.get("extensions") or {})
    else:
        upgraded, added, removed = [], [], []
        ext_diff = {"changed": [], "added": [], "removed": []}

    commits = collect_git_commits(prev_tag)

    base_changed = bool(
        prev
        and prev.get("base_digest")
        and curr.get("base_digest")
        and prev["base_digest"] != curr["base_digest"]
    )
    has_changes = bool(
        prev is None
        or upgraded
        or added
        or removed
        or any(ext_diff.values())
        or commits
        or base_changed
    )

    # 核心组件对比行
    core_rows: list[dict[str, str | bool]] = []
    for pkg_key, label in CORE_PACKAGES:
        curr_found = find_core_pkg(curr_rpms, pkg_key)
        prev_found = find_core_pkg(prev_rpms, pkg_key) if prev else None
        if not curr_found and not prev_found:
            continue
        pkg_name = (curr_found or prev_found)[0]
        new_ver = curr_found[1] if curr_found else "(已移除)"
        old_ver = prev_found[1] if prev_found else "(新增)"
        changed = bool(prev is not None and old_ver != new_ver)
        core_rows.append(
            {
                "label": label,
                "pkg": pkg_name,
                "old": old_ver,
                "new": new_ver,
                "changed": changed,
            }
        )

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    ai_summary: str | None = None
    if api_key and has_changes:
        prompt_json = build_deepseek_prompt(
            args.release_tag,
            prev_tag,
            curr,
            prev,
            core_rows,  # type: ignore[arg-type]
            upgraded,
            added,
            removed,
            ext_diff,
            commits,
        )
        ai_summary = call_deepseek(api_key, prompt_json)

    if ai_summary:
        summary_text = ai_summary
        summary_source = "（DeepSeek）"
    else:
        summary_text = build_fallback_summary(
            prev,
            core_rows,  # type: ignore[arg-type]
            upgraded,
            added,
            removed,
            ext_diff,
            commits,
        )
        summary_source = ""

    full_diff = render_markdown(
        args.release_tag,
        prev_tag,
        curr,
        prev,
        summary_text,
        summary_source,
        core_rows,  # type: ignore[arg-type]
        upgraded,
        added,
        removed,
        ext_diff,
        commits,
        truncate_details=False,
    )

    body = full_diff
    if len(body) > MAX_RELEASE_BODY_CHARS:
        body = render_markdown(
            args.release_tag,
            prev_tag,
            curr,
            prev,
            summary_text,
            summary_source,
            core_rows,  # type: ignore[arg-type]
            upgraded,
            added,
            removed,
            ext_diff,
            commits,
            truncate_details=True,
        )
        if len(body) > MAX_RELEASE_BODY_CHARS:
            body = body[: MAX_RELEASE_BODY_CHARS - 80] + "\n\n...（内容过长已截断，完整变更见附件 `diff-report.md`）\n"

    with open(args.out_diff, "w", encoding="utf-8") as f:
        f.write(full_diff)
    with open(args.out_body, "w", encoding="utf-8") as f:
        f.write(body)

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            f.write(f"has_changes={'true' if has_changes else 'false'}\n")
            f.write(f"upgraded_count={len(upgraded)}\n")
            f.write(f"added_count={len(added)}\n")
            f.write(f"removed_count={len(removed)}\n")

    print(
        f"[generate-release] has_changes={has_changes}, "
        f"upgraded={len(upgraded)}, added={len(added)}, removed={len(removed)}, "
        f"deepseek={'yes' if ai_summary else 'no'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
