"""Check eager local imports and dependency direction at Console boundaries."""
from __future__ import annotations

import ast
import importlib.util
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAYERS = {
    "console.storage": ("console.app", "console.ui"),
    "console.app.tasks": ("console.ui",),
    "console.ui.components": ("console.ui.pages", "console.ui.dialogs"),
    "console.ui.dialogs": ("console.ui.pages",),
    "console.ui.themes": ("console.ui.pages", "console.ui.components", "console.ui.dialogs"),
}


def module_path(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def eager_imports(syntax: ast.AST, package: str) -> Iterator[str]:
    if isinstance(syntax, ast.Import):
        yield from (alias.name for alias in syntax.names)
    elif isinstance(syntax, ast.ImportFrom):
        parent = syntax.module or ""
        if syntax.level:
            parent = importlib.util.resolve_name("." * syntax.level + parent, package)
        yield parent
        for alias in syntax.names:
            yield f"{parent}.{alias.name}"
    elif not isinstance(syntax, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        for child in ast.iter_child_nodes(syntax):
            yield from eager_imports(child, package)


def under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def graph() -> dict[str, set[str]]:
    sources = {module_path(file): file for file in
               [*ROOT.glob("*.py"), *(ROOT / "console").rglob("*.py")]}
    imports = {}
    for name, path in sources.items():
        syntax = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        imports[name] = set(eager_imports(syntax, package)).intersection(sources)
    return imports


def detect_cycles(imports: dict[str, set[str]]) -> list[str]:
    active = []
    completed = set()
    cycles = []

    def visit(module: str) -> None:
        if module in active:
            cycles.append(" -> ".join([*active[active.index(module):], module]))
            return
        if module in completed:
            return
        active.append(module)
        for target in sorted(imports[module]):
            visit(target)
        active.pop()
        completed.add(module)

    for module in sorted(imports):
        visit(module)
    return cycles


def main() -> int:
    imports = graph()
    failures = [f"Import cycle: {cycle}" for cycle in detect_cycles(imports)]
    for source, dependencies in imports.items():
        if source != "main" and "main" in dependencies:
            failures.append(f"{source} imports the entry point main")
        for layer, forbidden in LAYERS.items():
            if under(source, layer):
                for target in sorted(dependencies):
                    if any(under(target, prefix) for prefix in forbidden):
                        failures.append(f"{source} crosses the dependency boundary via {target}")
    if failures:
        print("\n".join(failures))
        return 1
    print(f"Eager imports checked across {len(imports)} Console modules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
