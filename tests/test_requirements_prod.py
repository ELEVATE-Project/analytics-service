"""
The Docker image installs requirements-prod.txt only (Dockerfile). Every third-party module the code that goes into the
image imports must be installable from it: a module that is only in requirements.txt (the developer file) starts fine on a
workstation and crashes the container at import time ("No module named 'httpx'").
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Import name -> the requirement (distribution) that provides it, where the two differ.
DISTRIBUTION = {
    "dotenv": "python-dotenv",
    "sklearn": "scikit-learn",
    "multipart": "python-multipart",
    "azure": "azure-storage-blob",           # azure.storage.blob; azure.identity is azure-identity, checked below
    "google": "google-cloud-storage",
}
# Imported directly but installed as a dependency of a listed requirement (never listed itself).
TRANSITIVE = {
    "pydantic": "fastapi / pydantic-settings",
    "transformers": "sentence-transformers / setfit",
    "botocore": "boto3",
    "starlette": "fastapi",
    "PIL": "sentence-transformers / deface (Pillow)",
    "dateutil": "pandas (python-dateutil)",
}
FIRST_PARTY = {"app", "tools", "main", "tests"}


def _requirements() -> set:
    names = set()
    for line in (ROOT / "requirements-prod.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            names.add(re.split(r"[<>=!~\[ ]", line)[0].lower().replace("_", "-"))
    return names


def _image_sources():
    """What the Dockerfile copies into the image: app/, main.py, the listed tools and migrate-scripts/."""
    files = list((ROOT / "app").rglob("*.py")) + [ROOT / "main.py"] + list((ROOT / "migrate-scripts").glob("*.py"))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for tools_line in re.findall(r"^COPY (tools/\S.*) tools/\s*$", dockerfile, re.MULTILINE):
        files += [ROOT / name for name in tools_line.split() if name.endswith(".py")]
    return sorted(set(files))


def _imported_modules(path: Path) -> set:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


def test_every_third_party_import_of_the_image_is_in_requirements_prod():
    requirements = _requirements()
    missing = {}
    for path in _image_sources():
        for module in _imported_modules(path):
            if module in sys.stdlib_module_names or module in FIRST_PARTY or module in TRANSITIVE:
                continue
            distribution = DISTRIBUTION.get(module, module).lower().replace("_", "-")
            if module == "azure" and "azure-identity" in requirements and ".identity" in path.read_text(encoding="utf-8"):
                continue
            if distribution not in requirements:
                missing.setdefault(distribution, []).append(str(path.relative_to(ROOT)))
    assert missing == {}, (
        "imported by code that goes into the Docker image but not in requirements-prod.txt: "
        + "; ".join(f"{name} ({files[0]}{' ...' if len(files) > 1 else ''})" for name, files in sorted(missing.items())))


def test_httpx_is_in_requirements_prod_with_the_same_floor_as_requirements_txt():
    floors = {}
    for name in ("requirements.txt", "requirements-prod.txt"):
        match = re.search(r"^httpx([^\s#]*)", (ROOT / name).read_text(encoding="utf-8"), re.MULTILINE)
        floors[name] = match.group(1) if match else None
    assert floors["requirements-prod.txt"] is not None, "httpx is missing from requirements-prod.txt"
    assert floors["requirements-prod.txt"] == floors["requirements.txt"]
