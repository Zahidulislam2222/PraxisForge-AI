"""Phase 10 G1: prove the lab profile cannot reach production values or resources.

Input: the resolved Compose model, made by the caller (no program is run from here):
    PRAXIS_LAB_CORE_IMAGE=<image> docker compose -f deploy/lab/compose.yaml config --format json > lab.json
    python deploy/lab/check_isolation.py lab.json [private env file ...]

Checks, each reported as pass/fail (never a value):
- no environment value of any lab service equals a value in the given private env files (production
  release env, evaluation env) that is not also in the public example: compared by hash, nothing printed;
- every network is the lab's own (none external, none named like production or another stack), and
  the internal lab network has no route out;
- every bind mount is read-only and one of the lab's known repository paths (code, data, migrations,
  the database init script, the static site and the web configuration), so nothing private (memory/,
  CREDENTIALS.md, keys, the Docker socket, the repository root) is reachable; every external volume is
  mounted read-only; at least one private env file must be given (otherwise nothing is compared);
- the lab's own volume is not external and has its own Compose name; the only other volume is the
  shared model volume, by name, external and read-only;
- every published port binds to loopback only; no service is privileged, adds capabilities or
  devices, sets any security option, mounts another container's volumes (volumes_from), or joins
  another namespace (host, another container or service);
- no compose secrets or configs (they would mount host files outside the volume list).
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The only host paths the lab may bind (read-only), relative to the repository root.
ALLOWED_BINDS = frozenset(
    (
        "backend/praxis",
        "backend/data",
        "backend/migrations",
        "deploy/core/init-database.sh",
        "out",
        "deploy/lab/nginx.conf",
        "deploy/headers.conf",
    )
)
# The lab's own volume, by its key and the exact name Compose gives it (never external).
OWN_VOLUMES = {"lab-database": "praxisforge-lab_lab-database"}
# The only shared volume, by its resolved name; it must be external and mounted read-only.
SHARED_READ_ONLY_VOLUMES = frozenset(("praxis-ret-eval-models",))
# Service keys that would share a host or another container's namespace when set.
NAMESPACE_KEYS = ("network_mode", "pid", "ipc", "uts", "userns_mode", "cgroup")
# Values in the public example are public by definition (private env files reuse many of them).
PUBLIC_EXAMPLE = ROOT / "backend/.env.public.example"
# Values too generic to identify anything (booleans, small numbers, common paths) are not compared.
MIN_LENGTH = 12
# Private env keys whose values are secrets or identify the owner's accounts (the "private keys" G1
# names). Model tags, internal service URLs and file paths are shared with production on purpose.
SENSITIVE = re.compile(r"PASSWORD|SECRET|TOKEN|_KEY$|_KEYS$|KEY_ID$|DATABASE_URL|RECIPIENTS|CLIENT_ID|ADMIN_EMAIL|BOT_USERNAME|ACCOUNT")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def private_digests(paths: list[Path], only_sensitive: bool = True) -> set[str]:
    found = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                value = value.strip().strip('"').strip("'")
                if len(value) >= MIN_LENGTH and (not only_sensitive or SENSITIVE.search(key.strip())):
                    found.add(digest(value))
    return found


def bind_allowed(source: str) -> bool:
    try:
        relative = Path(source).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return False
    return relative in ALLOWED_BINDS


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: check_isolation.py <compose model json> <private env file> [...]: nothing to compare without one", file=sys.stderr)
        return 2
    model = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    secrets = private_digests([Path(arg) for arg in sys.argv[2:]]) - private_digests([PUBLIC_EXAMPLE], only_sensitive=False)
    results: dict[str, bool] = {}
    leaked = []
    for name, service in model["services"].items():
        for key, value in (service.get("environment") or {}).items():
            if value is not None and len(str(value)) >= MIN_LENGTH and digest(str(value)) in secrets:
                leaked.append(f"{name}.{key}")
    results["no private value in any lab environment"] = not leaked and bool(secrets)
    networks = model.get("networks", {})
    results["only the lab's own networks"] = all(
        not spec.get("external") and spec.get("name", "").startswith("praxisforge-lab_") for spec in networks.values()
    )
    results["the lab network has no route out"] = bool(networks.get("lab", {}).get("internal"))
    declared = model.get("volumes", {})
    mounts_ok = True
    for service in model["services"].values():
        for volume in service.get("volumes", []):
            if volume.get("type") == "bind" and not (volume.get("read_only") and bind_allowed(volume["source"])):
                mounts_ok = False
            elif volume.get("type") == "volume":
                source = volume.get("source", "")
                spec = declared.get(source, {})
                # The lab's own volume under its own name, or the one shared external volume mounted
                # read-only. A name alone proves nothing: a key can point at any volume via `name`.
                own = source in OWN_VOLUMES and not spec.get("external") and spec.get("name") == OWN_VOLUMES[source]
                shared = bool(spec.get("external")) and spec.get("name", source) in SHARED_READ_ONLY_VOLUMES and volume.get("read_only")
                if not (own or shared):
                    mounts_ok = False
            elif volume.get("type") not in ("bind", "volume"):
                mounts_ok = False
    results["only known read-only binds; shared volumes read-only"] = mounts_ok
    results["ports on loopback only"] = all(
        port.get("host_ip") == "127.0.0.1" for service in model["services"].values() for port in service.get("ports", [])
    )
    results["no privileged service and no shared namespace"] = all(
        not service.get("privileged")
        # Unset, or "none" for network_mode: "host", "container:<id>" and "service:<name>" all join
        # another namespace (a production container's network, for example).
        and all(service.get(key) in (None, "none" if key == "network_mode" else None) for key in NAMESPACE_KEYS)
        and not service.get("cap_add")
        and not service.get("devices")
        # Any security option is refused: "seccomp:unconfined", "apparmor:unconfined" and
        # "label=disable" all weaken separation, and the lab needs none.
        and not service.get("security_opt")
        # volumes_from mounts every volume of another container (production's, writable by default).
        and not service.get("volumes_from")
        for service in model["services"].values()
    )
    # Compose secrets and configs mount host files outside the volume list: the lab uses neither.
    results["no compose secrets or configs"] = not model.get("secrets") and not model.get("configs") and all(
        not service.get("secrets") and not service.get("configs") for service in model["services"].values()
    )
    report = {"checks": results, "leakedKeys": leaked, "privateValuesCompared": len(secrets), "ok": all(results.values())}
    print(json.dumps(report, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
