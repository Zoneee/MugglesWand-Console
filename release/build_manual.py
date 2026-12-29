"""Render the Console user guide from its Markdown source with no network or dependencies."""
from __future__ import annotations

import argparse
import re
from html import escape
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "docs/user-guide.md"
GUIDE = Path("docs/user-guide.html")
ASSET_DIRECTORY = "user-guide-assets"

INLINE = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\((https://[^\s)]+)\)")
IMAGE = re.compile(r"!\[([^\]]+)\]\((" + ASSET_DIRECTORY + r"/[a-z0-9-]+\.png)\)")
STYLE = """
:root { color-scheme: light; font-family: "Microsoft YaHei", "Noto Sans CJK SC", system-ui, sans-serif; }
body { margin: auto; max-width: 72ch; padding: 2rem 1.25rem 4rem; color: #18304a; line-height: 1.7; }
nav { background: #eef4fb; padding: .75rem 1.25rem; border-radius: .5rem; }
h2 { border-bottom: 1px solid #dbe4ee; margin-top: 2.25rem; }
a { color: #154faa; }
code { background: #eef2f7; padding: .15em .3em; overflow-wrap: anywhere; }
figure { margin: 1rem 0; }
img { display: block; max-width: 100%; height: auto; border: 1px solid #dbe4ee; }
figcaption { font-size: .9rem; }
"""


def inline(markdown: str) -> str:
    parts = []
    offset = 0
    for match in INLINE.finditer(markdown):
        parts.append(escape(markdown[offset:match.start()]))
        code, strong, label, url = match.groups()
        if code:
            parts.append(f"<code>{escape(code)}</code>")
        elif strong:
            parts.append(f"<strong>{escape(strong)}</strong>")
        else:
            parts.append(f'<a href="{escape(url)}">{escape(label)}</a>')
        offset = match.end()
    parts.append(escape(markdown[offset:]))
    return "".join(parts)


def render(source: Path) -> tuple[str, tuple[str, ...]]:
    blocks = source.read_text(encoding="utf-8").strip().split("\n\n")
    title_block, *blocks = blocks
    if not title_block.startswith("# ") or "\n" in title_block:
        raise ValueError("The guide must start with one Markdown title")
    title = title_block[2:]
    section_links = []
    sections = []
    images = []
    for block in blocks:
        lines = block.strip().splitlines()
        if not lines:
            continue
        if len(lines) == 1 and block.startswith("## "):
            label = inline(block[3:])
            anchor = f"section-{len(section_links) + 1}"
            section_links.append(f'<li><a href="#{anchor}">{label}</a></li>')
            sections.append(f'<h2 id="{anchor}">{label}</h2>')
        elif all(line.startswith("- ") for line in lines):
            sections.append("<ul>" + "".join(f"<li>{inline(line[2:])}</li>" for line in lines) + "</ul>")
        elif len(lines) == 1 and (match := IMAGE.fullmatch(block)):
            caption, name = match.groups()
            if not (source.parent / name).is_file():
                raise ValueError(f"Guide image is missing: {name}")
            images.append(name)
            sections.append(f'<figure><img src="{name}" alt="{escape(caption)}">'
                            f'<figcaption>{escape(caption)}</figcaption></figure>')
        elif any(line.startswith(("!", "#", "-", "```")) for line in lines):
            raise ValueError(f"Unsupported guide block: {block}")
        else:
            sections.append(f"<p>{inline(' '.join(lines))}</p>")
    nav = '<nav aria-label="目录"><ul>' + "\n".join(section_links) + "</ul></nav>"
    body = "\n".join(sections)
    document = f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>{STYLE}</style></head>
<body><h1>{escape(title)}</h1>
{nav}
<main>
{body}
</main>
</body></html>
"""
    return document, tuple(dict.fromkeys(images))


def build(destination: Path, source: Path = SOURCE, *, copy_images: bool = False) -> tuple[str, ...]:
    document, images = render(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if copy_images:
        for image in images:
            target = destination.parent / image
            contents = (source.parent / image).read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents)
    destination.write_text(document, encoding="utf-8", newline="\n")
    return images


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=SOURCE.with_suffix(".html"))
    args = parser.parse_args()
    build(args.output, copy_images=args.output.parent.resolve() != SOURCE.parent.resolve())
