"""docs/architecture.md names every module of src/desman/ (AGENTS.md sends agents there)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_module_is_on_the_map() -> None:
    text = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    package = ROOT / "src" / "desman"
    missing = [
        path.relative_to(package).as_posix()
        for path in sorted(package.rglob("*.py"))
        if path.name != "__init__.py"
        and "locales" not in path.relative_to(package).parts
        and path.name not in text
    ]
    assert not missing, f"add these modules to docs/architecture.md: {missing}"
