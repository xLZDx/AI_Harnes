"""Project documentation navigation and browser copies for the program report."""
from __future__ import annotations

import html
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

MANIFEST = Path(".harness/report-documents.json")
MARKER = "<!-- harness-report document v1 -->"
CATEGORIES = {
    "master_plan": ("Мастер-план", ("PROJECT_PLAN.md", "MASTER_PLAN.md", "docs/MASTER_PLAN.md")),
    "tdd": ("Технический дизайн (TDD)", ("TDD.md", "docs/TDD.md", "docs/tdd/README.md")),
    "architecture": ("Архитектура", ("ARCHITECTURE.md", "docs/ARCHITECTURE.md", "docs/architecture/README.md")),
    "decisions": ("Журнал решений", ("core/DECISION_LOG.md", "DECISION_LOG.md", "docs/DECISION_LOG.md")),
    "retrospectives": ("Ретроспективы", ("core/RETROSPECTIVE.md", "RETROSPECTIVE.md", "docs/RETROSPECTIVE.md")),
    "support": ("Сопроводительные документы", ("README.md", "core/LESSONS_LOG.md")),
}


def git_environment(cwd):
    """Use the repository selected by -C, while preserving its effective index."""
    env = os.environ.copy()
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    index = env.get("GIT_INDEX_FILE")
    if index:
        # Git -C changes to this repository before resolving a relative index
        # path. Make that same effective path explicit for every subprocess.
        env["GIT_INDEX_FILE"] = os.path.abspath(os.path.join(cwd, index))
    return env


def href(source, page):
    return quote(Path(os.path.relpath(source, page.parent)).as_posix(), safe="/")


def local_path(root, value, *, staged=False):
    relative = Path(value)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError(f"expected a project-relative document path: {value}")
    path = root / relative
    if staged:
        return path
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"document outside project: {value}")
    return resolved


def catalog(root, manifest_text=None, *, staged=False, available=None):
    manifest = local_path(root, str(MANIFEST), staged=staged)
    config = (json.loads(manifest_text) if manifest_text is not None else
              json.loads(manifest.read_text(encoding="utf-8-sig")) if manifest.exists() else {})
    if not isinstance(config, dict) or set(config) - CATEGORIES.keys():
        raise ValueError("report document manifest must be an object with known categories")
    result = {}
    for key, (_, defaults) in CATEGORIES.items():
        values = config.get(key)
        if values is None:
            values = [item for item in defaults if (
                item.replace("\\", "/") in available if available is not None
                else local_path(root, item).is_file()
            )]
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise ValueError(f"report document category {key} must be an array of paths")
        result[key] = list(dict.fromkeys(local_path(root, value, staged=staged) for value in values))
    return result


def navigation(groups, copies, page, dashboard=None, available=None):
    rows = []
    for key, paths in groups.items():
        label, _ = CATEGORIES[key]
        items = []
        for source in paths:
            name = html.escape(source.name)
            exists = source in available if available is not None else source.is_file()
            if not exists and source not in copies:
                items.append(f"<li>{name} — источник отсутствует</li>")
                continue
            destination = copies.get(source, source)
            original = (f' · <a href="{href(source, page)}">исходник</a>'
                        if destination != source else "")
            items.append(f'<li><a href="{href(destination, page)}">{name}</a>{original}</li>')
        entries = "<ul>" + "".join(items) + "</ul>" if items else "<p>Источник не указан.</p>"
        rows.append(f"<div><strong>{label}</strong>{entries}</div>")
    back = f'<p><a href="{href(dashboard, page)}">Программный отчёт</a></p>' if dashboard else ""
    return ('<section class="panel" id="project-documents" aria-labelledby="project-documents-title">'
            '<h2 id="project-documents-title">Документация проекта</h2>' + back + "".join(rows) + "</section>")


def document_body(markdown, source, destination, copies, root, content):
    class LocalLinks(markdown.treeprocessors.Treeprocessor):
        def run(self, tree):
            for element in tree.iter():
                attribute = {"a": "href", "img": "src"}.get(element.tag)
                value = element.get(attribute) if attribute else None
                if not value:
                    continue
                try:
                    url = urlsplit(value)
                    if url.scheme and url.scheme.lower() not in {"https", "http", "mailto"}:
                        del element.attrib[attribute]
                    elif not url.netloc and not url.scheme and url.path:
                        target = (source.parent / unquote(url.path)).resolve()
                        if url.path.startswith("/") or not target.is_relative_to(root):
                            del element.attrib[attribute]
                        else:
                            element.set(attribute, urlunsplit(("", "", href(copies.get(target, target), destination),
                                                               url.query, url.fragment)))
                except (OSError, ValueError):
                    del element.attrib[attribute]

    renderer = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists", "toc"])
    renderer.preprocessors.deregister("html_block", strict=False)
    renderer.inlinePatterns.deregister("html", strict=False)
    renderer.treeprocessors.register(LocalLinks(renderer), "report-local-links", 0)
    return renderer.convert(content)


def prepare(root, report, write, *, stage=False):
    """Write navigable Markdown copies and return the report section and generated contents."""
    root, report = root.resolve(), report.resolve()
    if not report.is_relative_to(root):
        raise ValueError(f"report destination is outside project: {report}")
    snapshots = {}
    tree = None
    if stage:
        git = ["git", "-C", str(root)]
        env = git_environment(root)
        tree = subprocess.check_output([*git, "write-tree"], env=env, timeout=30).decode("ascii").strip()
        listing = subprocess.check_output([*git, "ls-tree", "-rz", tree], env=env, timeout=30)
        blobs = {}
        for record in listing.split(b"\0"):
            if not record:
                continue
            header, path = record.split(b"\t", 1)
            mode, kind, oid = header.split(b" ", 2)
            if kind == b"blob" and mode in (b"100644", b"100755"):
                blobs[path.decode("utf-8", "surrogateescape")] = oid.decode("ascii")
        manifest_oid = blobs.get(MANIFEST.as_posix())
        manifest_text = (subprocess.check_output([*git, "cat-file", "blob", manifest_oid], env=env, timeout=30)
                         .decode("utf-8-sig") if manifest_oid else None)
        groups = catalog(root, manifest_text if manifest_text is not None else "{}",
                         staged=True, available=set(blobs))
    else:
        groups = catalog(root)
    sources = dict.fromkeys(source for paths in groups.values() for source in paths
                            if source.suffix.lower() == ".md" and (stage or source.is_file()))
    if stage and sources:
        for source in sources:
            path = source.relative_to(root).as_posix()
            oid = blobs.get(path)
            if not oid:
                continue
            clean = subprocess.run([*git, "diff-files", "--quiet", "--", f":(literal){path}"], env=env,
                                   capture_output=True, timeout=30)
            if clean.returncode == 1:
                continue  # unstaged working-tree edits do not enter a pre-commit report copy
            if clean.returncode:
                raise OSError(f"git diff-files failed for {path}: {clean.stderr.decode('utf-8', 'replace').strip()}")
            raw = subprocess.check_output([*git, "cat-file", "blob", oid], env=env, timeout=30)
            snapshots[source] = raw.decode("utf-8-sig")
        sources = {source: None for source in sources if source in snapshots}
    else:
        snapshots = {source: source.read_text(encoding="utf-8-sig") for source in sources}
    if not sources:
        return (navigation(groups, {}, report, available=({root / Path(path) for path in blobs} if stage else None)),
                {}, tree)
    try:
        import markdown
    except ImportError:
        markdown = None

    # Keep copies next to their report, preserving source paths and avoiding source files.
    base = report.parent / (report.name + ".docs")
    copies = {}
    for source in sources:
        relative = source.relative_to(root)
        destination = base / relative.with_suffix(relative.suffix + ".html")
        if any(part.is_symlink() or getattr(part, "is_junction", lambda: False)()
               for part in (destination, *destination.parents)):
            raise ValueError(f"unsafe report document destination: {destination}")
        if destination.exists():
            with destination.open(encoding="utf-8") as existing:
                if MARKER not in existing.read(200):
                    raise ValueError(f"refusing to overwrite an unmanaged document: {destination}")
        copies[source] = destination

    generated = {}
    for source, destination in copies.items():
        if markdown is None:
            body = "<pre>" + html.escape(snapshots[source]) + "</pre>"
        else:
            body = document_body(markdown, source, destination, copies, root, snapshots[source])
        staged_sources = {root / Path(path) for path in blobs} if stage else None
        nav = navigation(groups, copies, destination, report, staged_sources)
        title = html.escape(source.stem)
        output = (f'<!doctype html>\n{MARKER}\n<html lang="ru"><head><meta charset="utf-8">'
              '<meta name="viewport" content="width=device-width,initial-scale=1">'
              '<style>body{font:1rem/1.55 system-ui;margin:2rem auto;padding:0 1rem;max-width:76rem}'
              'pre{overflow:auto}table{display:block;overflow:auto;border-collapse:collapse}'
              'td,th{border:1px solid;padding:.35rem}img{max-width:100%}</style>'
              f'<title>{title}</title></head><body><nav aria-label="Документация проекта">{nav}</nav>'
              f'<main><p><a href="{href(source, destination)}">Открыть исходник</a></p>{body}</main></body></html>\n')
        write(destination, output)
        generated[destination] = output
    staged_sources = {root / Path(path) for path in blobs} if stage else None
    return navigation(groups, copies, report, available=staged_sources), generated, tree

