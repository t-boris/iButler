"""Project manifest loader for Butler-managed projects."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None

WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
PROJECTS_DIR = WORKSPACE / "projects"
SCHEMA_FILE = PROJECTS_DIR / "schema.json"


@dataclass
class ValidationIssue:
    severity: str
    field: str
    message: str


def _require_yaml():
    if yaml is None:
        raise RuntimeError("pyyaml is not installed. Run: pip3 install pyyaml")


def _load_schema() -> dict:
    if not SCHEMA_FILE.exists():
        return {"required": [], "properties": {}}
    return json.loads(SCHEMA_FILE.read_text())


def load_all() -> dict[str, dict]:
    """Load every projects/*.yaml. Returns {id: manifest}."""
    _require_yaml()
    if not PROJECTS_DIR.exists():
        return {}

    out = {}
    for f in sorted(PROJECTS_DIR.glob("*.yaml")):
        if f.name == "schema.yaml":
            continue
        with open(f) as fh:
            m = yaml.safe_load(fh)
        if not m or "id" not in m:
            continue
        out[m["id"]] = m
    return out


def load(project_id: str) -> dict:
    """Load a single manifest by id."""
    _require_yaml()
    if not PROJECTS_DIR.exists():
        raise FileNotFoundError(f"no projects directory: {PROJECTS_DIR}")

    f = PROJECTS_DIR / f"{project_id}.yaml"
    if f.exists():
        return yaml.safe_load(f.read_text())

    for cand in PROJECTS_DIR.glob("*.yaml"):
        m = yaml.safe_load(cand.read_text())
        if m and m.get("id") == project_id:
            return m
    raise FileNotFoundError(f"no manifest for project: {project_id}")


def validate(manifest: dict) -> list[ValidationIssue]:
    """Small validator for fields Butler actually uses."""
    schema = _load_schema()
    issues: list[ValidationIssue] = []
    required = schema.get("required", [])
    for f in required:
        if f not in manifest:
            issues.append(ValidationIssue("error", f, "required field missing"))

    props = schema.get("properties", {})

    def check(field: str, value: Any, spec: dict, parent: str = "") -> None:
        path = f"{parent}.{field}" if parent else field
        if "enum" in spec and value is not None and value not in spec["enum"]:
            issues.append(ValidationIssue("error", path, f"value '{value}' not in enum {spec['enum']}"))
        if "pattern" in spec and isinstance(value, str):
            if not re.fullmatch(spec["pattern"], value):
                issues.append(ValidationIssue("error", path, f"value '{value}' fails pattern {spec['pattern']}"))
        if spec.get("type") == "array" and "items" in spec:
            for i, item in enumerate(value or []):
                if "enum" in spec["items"] and item not in spec["items"]["enum"]:
                    issues.append(ValidationIssue(
                        "error",
                        f"{path}[{i}]",
                        f"value '{item}' not in enum {spec['items']['enum']}",
                    ))
        if spec.get("type") == "object" and "properties" in spec:
            for k, sub in spec["properties"].items():
                if isinstance(value, dict) and k in value:
                    check(k, value[k], sub, parent=path)

    for k, sub in props.items():
        if k in manifest:
            check(k, manifest[k], sub)
    return issues


def validate_all() -> dict[str, list[ValidationIssue]]:
    return {pid: validate(m) for pid, m in load_all().items()}


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        items = load_all()
        if not items:
            print("(no project manifests configured)")
            return 0
        for pid, m in items.items():
            print(f"{pid}\t{m.get('category','?')}\t{m.get('status','?')}\t{m.get('name','')}")
        return 0
    if cmd == "show":
        print(json.dumps(load(argv[1]), indent=2, default=str))
        return 0
    if cmd == "validate":
        any_err = False
        for pid, issues in validate_all().items():
            errors = [i for i in issues if i.severity == "error"]
            warnings = [i for i in issues if i.severity == "warning"]
            status = "OK" if not errors else "FAIL"
            print(f"[{status}] {pid}  ({len(errors)} err, {len(warnings)} warn)")
            for i in errors + warnings:
                print(f"  {i.severity}: {i.field}: {i.message}")
            any_err = any_err or bool(errors)
        return 1 if any_err else 0
    sys.stderr.write(f"unknown command: {cmd}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
