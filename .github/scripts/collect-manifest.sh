#!/usr/bin/env bash
# 从 OCI 镜像中采集版本、RPM 软件包与 GNOME 扩展清单，输出为 JSON。
set -euo pipefail

usage() {
  echo "Usage: $0 [--cleanup] <image_ref> <output_json> [base_image_ref]" >&2
  exit 1
}

CLEANUP=0
if [[ "${1:-}" == "--cleanup" ]]; then
  CLEANUP=1
  shift
fi

[[ $# -ge 2 && $# -le 3 ]] || usage
IMAGE_REF="$1"
OUTPUT_JSON="$2"
BASE_IMAGE_REF="${3:-}"

RUNTIME=""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  RUNTIME="docker"
elif command -v podman >/dev/null 2>&1; then
  RUNTIME="podman"
else
  echo "ERROR: neither docker nor podman is available" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
  if [[ "${CLEANUP}" == "1" ]]; then
    "${RUNTIME}" rmi -f "${IMAGE_REF}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "[collect-manifest] Inspecting ${IMAGE_REF} via ${RUNTIME}"

if command -v skopeo >/dev/null 2>&1; then
  skopeo inspect "docker://${IMAGE_REF}" > "${TMP_DIR}/image_inspect.json" 2>/dev/null || echo "{}" > "${TMP_DIR}/image_inspect.json"
  if [[ -n "${BASE_IMAGE_REF}" ]]; then
    skopeo inspect "docker://${BASE_IMAGE_REF}" > "${TMP_DIR}/base_inspect.json" 2>/dev/null || echo "{}" > "${TMP_DIR}/base_inspect.json"
  else
    echo "{}" > "${TMP_DIR}/base_inspect.json"
  fi
else
  echo "{}" > "${TMP_DIR}/image_inspect.json"
  echo "{}" > "${TMP_DIR}/base_inspect.json"
fi

"${RUNTIME}" pull -q "${IMAGE_REF}" >/dev/null

# fallback: 若无 skopeo，尝试从本地 inspect 获取 digest/labels
"${RUNTIME}" image inspect "${IMAGE_REF}" > "${TMP_DIR}/local_inspect.json" 2>/dev/null || echo "[]" > "${TMP_DIR}/local_inspect.json"

"${RUNTIME}" run --rm --entrypoint /bin/sh "${IMAGE_REF}" -c '
  echo "===OS_RELEASE==="
  cat /usr/lib/os-release 2>/dev/null || cat /etc/os-release 2>/dev/null || true
  echo "===KERNELS==="
  ls -1 /usr/lib/modules 2>/dev/null || true
  echo "===RPMS==="
  rpm -qa --qf "%{NAME}\t%{EVR}\t%{ARCH}\t%{SOURCERPM}\n" 2>/dev/null | LC_ALL=C sort || true
  echo "===EXTENSIONS==="
  for f in /usr/share/gnome-shell/extensions/*/metadata.json; do
    [ -f "$f" ] || continue
    dir="${f%/metadata.json}"
    uuid="${dir##*/}"
    b64="$(base64 -w0 "$f" 2>/dev/null || base64 "$f" | tr -d "\n")"
    printf "%s\t%s\n" "$uuid" "$b64"
  done
' > "${TMP_DIR}/probe.txt"

python3 - "${IMAGE_REF}" "${BASE_IMAGE_REF}" "${TMP_DIR}" "${OUTPUT_JSON}" <<'PY'
import base64
import json
import os
import sys

image_ref, base_image_ref, tmp_dir, output_json = sys.argv[1:5]

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

image_inspect = load_json(os.path.join(tmp_dir, "image_inspect.json"), {})
base_inspect = load_json(os.path.join(tmp_dir, "base_inspect.json"), {})
local_inspect = load_json(os.path.join(tmp_dir, "local_inspect.json"), [])

digest = image_inspect.get("Digest", "")
created = image_inspect.get("Created", "")
labels = image_inspect.get("Labels") or {}

if isinstance(local_inspect, list) and local_inspect:
    item = local_inspect[0]
    if not digest:
        repo_digests = item.get("RepoDigests") or []
        if repo_digests and "@" in repo_digests[0]:
            digest = repo_digests[0].split("@", 1)[1]
        else:
            digest = item.get("Id", "")
    if not created:
        created = item.get("Created", "")
    if not labels:
        labels = (item.get("Config") or {}).get("Labels") or {}

base_digest = labels.get("org.opencontainers.image.base.digest") or base_inspect.get("Digest", "")
base_created = base_inspect.get("Created", "")

sections = {"OS_RELEASE": [], "KERNELS": [], "RPMS": [], "EXTENSIONS": []}
current = None
with open(os.path.join(tmp_dir, "probe.txt"), "r", encoding="utf-8", errors="replace") as f:
    for raw_line in f:
        line = raw_line.rstrip("\r\n")
        if line.startswith("===") and line.endswith("==="):
            name = line.strip("=")
            if name in sections:
                current = name
                continue
        if current is not None:
            sections[current].append(line)

os_release = {}
for line in sections["OS_RELEASE"]:
    if "=" not in line or line.startswith("#"):
        continue
    k, v = line.split("=", 1)
    os_release[k] = v.strip().strip('"')

kernels = [line.strip() for line in sections["KERNELS"] if line.strip()]

rpms = {}
for line in sections["RPMS"]:
    parts = line.split("\t")
    if len(parts) < 3:
        continue
    name, evr, arch = parts[0], parts[1], parts[2]
    sourcerpm = parts[3] if len(parts) > 3 else ""
    key = f"{name}.{arch}" if arch else name
    rpms[key] = {
        "name": name,
        "evr": evr,
        "arch": arch,
        "sourcerpm": sourcerpm,
    }

extensions = {}
for line in sections["EXTENSIONS"]:
    if "\t" not in line:
        continue
    uuid, b64 = line.split("\t", 1)
    try:
        meta = json.loads(base64.b64decode(b64).decode("utf-8"))
    except Exception:
        meta = {}
    extensions[uuid] = {
        "name": meta.get("name", uuid),
        "version": str(meta.get("version", "")) if meta.get("version") is not None else "",
        "version_name": str(meta.get("version-name", "")) if meta.get("version-name") is not None else "",
    }

manifest = {
    "schema_version": 1,
    "image": image_ref,
    "digest": digest,
    "created": created,
    "base_image": base_image_ref or labels.get("org.opencontainers.image.base.name", ""),
    "base_digest": base_digest,
    "base_created": base_created,
    "labels": {
        k: labels[k]
        for k in (
            "org.opencontainers.image.version",
            "org.opencontainers.image.revision",
            "org.opencontainers.image.created",
            "ostree.linux",
        )
        if k in labels
    },
    "os_release": {
        k: os_release[k]
        for k in ("NAME", "VERSION", "VERSION_ID", "PRETTY_NAME", "OSTREE_VERSION")
        if k in os_release
    },
    "kernels": kernels,
    "rpms": rpms,
    "extensions": extensions,
}

out_dir = os.path.dirname(os.path.abspath(output_json))
if out_dir:
    os.makedirs(out_dir, exist_ok=True)
with open(output_json, "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
print(f"[collect-manifest] Wrote {output_json} ({len(rpms)} RPMs, {len(extensions)} extensions)")
PY
