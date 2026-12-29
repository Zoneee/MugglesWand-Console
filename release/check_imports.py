"""Check eager local imports and dependency direction at Console boundaries."""
from __future__ import annotations

import ast
import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RETIRED_IMPORTS = frozenset("""
    app_paths binding_drafts capture capture_v2 capture_v3 center_bindings center_device
    center_library center_panels center_training center_upgrade compiler_paths control_center
    dataset_v2 dataset_v3 deployment deployment_v4 device_client discovery_dialog effects
    gesture_reference gui_v3 gui_v4 main model_install model_package model_runtime
    network_diagnostics network_panel pio_offline portable_site pov_library pov_preview
    preprocessing preprocessing_v3 process_job runtime_log runtime_panel setup_env sound
    storage_io theme_preview trace_v3 trace_view train_offline training_recipe training_runtime
    trial upgrade_flow wand_discovery workflow
    console.capture.capture console.capture.capture_v2 console.capture.capture_v3
    console.capture.preprocessing console.capture.preprocessing_v3
    console.firmware.deployment_v4 console.storage.dataset_v2 console.storage.dataset_v3
    console.ui.components.trace_v3 console.ui.pages.capture console.ui.pages.workspace
""".split())
MODULE_REFERENCE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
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


def retired_imports(syntax: ast.AST, package: str) -> Iterator[tuple[int, str]]:
    references = set()
    for node in ast.walk(syntax):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            references.update((node.lineno, name) for name in eager_imports(node, package))
        elif isinstance(node, ast.Call):
            function = node.func
            name = getattr(function, "id", getattr(function, "attr", ""))
            position = 1 if name == "python_module" else 0
            if name not in {"patch", "import_module", "__import__", "run_module", "python_module"}:
                continue
            if len(node.args) > position:
                argument = node.args[position]
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    if MODULE_REFERENCE.fullmatch(argument.value):
                        references.add((node.lineno, argument.value))
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and re.search(r"(?m)^\s*(?:import|from) ", node.value)):
            # Python snippets passed through -c also belong to this repo.
            try:
                nested = ast.parse(node.value)
            except SyntaxError:
                continue
            references.update((node.lineno, name) for _, name in retired_imports(nested, package))
    for line, name in sorted(references):
        if any(under(name, retired) for retired in RETIRED_IMPORTS):
            yield line, name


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
    failures.extend(f"Root Python file is retired: {path.name}"
                    for path in sorted(ROOT.glob("*.py")) if path.name != "main.py")
    for folder in ("console", "tests", "release", "tools"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            name = module_path(path)
            package = name if path.name == "__init__.py" else name.rpartition(".")[0]
            syntax = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            failures.extend(f"{path.relative_to(ROOT)}:{line}: retired import {target}"
                            for line, target in retired_imports(syntax, package))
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
