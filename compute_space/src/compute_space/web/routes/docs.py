"""The manual, rendered on request from ``docs/src/*.md`` with markdown-it-py and Pygments, in the same page shell
as the rest of the compute space. No build step: ``git pull`` is enough to ship doc changes, and the page an
operator sees on ``/docs/`` is exactly what is in the commit compute_space is running.

Path-traversal safety: ``_resolve_doc_path`` requires the resolved absolute path to live under ``docs/src/`` and
refuses anything else. This is the only security-sensitive surface in the route.
"""

from __future__ import annotations

import posixpath
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from litestar import MediaType
from litestar import Response
from litestar import Router
from litestar import get
from litestar.exceptions import NotFoundException
from litestar.exceptions import ServiceUnavailableException
from litestar.params import FromPath
from litestar.response import Template
from markdown_it import MarkdownIt
from markupsafe import escape as html_escape
from mdit_py_plugins.anchors import anchors_plugin
from mdit_py_plugins.tasklists import tasklists_plugin
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from compute_space.config import get_config
from compute_space.core.git_ops import SOURCE_URL
from compute_space.core.logging import logger

# ─── Filesystem layout ──────────────────────────────────────────────


def _docs_src_dir() -> Path:
    """Where the markdown sources live.

    Resolves via ``get_config().openhost_repo_path`` so tests can
    inject a fixture directory by overriding the config.
    """
    return get_config().openhost_repo_path / "docs" / "src"


_DEFAULT_INDEX = "introduction"
_SUMMARY_FILENAME = "SUMMARY.md"

_ALL_MARKDOWN_PATH = "/docs/all.md"


# ─── Markdown engine ────────────────────────────────────────────────


def _build_md() -> MarkdownIt:
    """Construct the shared markdown renderer.

    Configured with:
      * ``commonmark`` baseline + GFM-style tables/strikethrough/
        autolinks (via the ``gfm-like`` preset).
      * ``anchors_plugin`` to auto-link ``<h2>``/``<h3>`` headings
        for deep links from the sidebar / external linkers.
      * ``tasklists_plugin`` so ``- [x]`` markdown checklists
        render as proper checkboxes.
      * ``html=False`` so embedded raw HTML in the markdown
        sources is treated as plain text rather than executed
        (defence-in-depth; nothing in our docs uses raw HTML).
      * A custom code-fence renderer that runs the contents
        through Pygments for syntax highlighting.

    The renderer is stateless and thread-safe — a single shared
    instance per process suffices.
    """
    # ``linkify=False``: bare URLs in the prose are NOT auto-linked.
    # The alternative requires the optional ``linkify-it-py`` dep,
    # and our manual already wraps its handful of URLs in proper
    # ``[text](url)`` syntax — auto-linking would just bring in a
    # new transitive dep for negligible UX gain.
    md = MarkdownIt("gfm-like", {"html": False, "linkify": False, "typographer": True})
    md.use(anchors_plugin, max_level=4, permalink=False)
    md.use(tasklists_plugin, enabled=True)
    md.add_render_rule("fence", _render_fence_with_pygments)
    md.add_render_rule("table_open", _render_table_open)
    md.add_render_rule("table_close", _render_table_close)
    md.add_render_rule("hr", _render_hr)
    md.add_render_rule("blockquote_open", _render_blockquote_open)
    return md


def _render_fence_with_pygments(
    self: object,  # noqa: ARG001 — markdown-it's render-rule signature passes the renderer as the first arg; we don't need it.
    tokens: list[object],
    idx: int,
    options: dict[str, object],  # noqa: ARG001
    env: object,  # noqa: ARG001
) -> str:
    """Render a ```fenced``` code block through Pygments.

    The info string after ``` becomes the lexer name (e.g. ``toml``,
    ``python``, ``bash``).  Unknown lexers fall back to no
    highlighting — we emit a plain ``<pre><code>...</code></pre>``
    that mdBook-style theme CSS can colour as a generic block.

    The render-rule signature is fixed by markdown-it-py's plugin
    protocol; we ignore the ``self``, ``options``, and ``env``
    args (the only inputs we need are the token list + index).
    """
    token = tokens[idx]
    code = getattr(token, "content", "")
    info = (getattr(token, "info", "") or "").strip().split(None, 1)
    lang = info[0] if info else ""
    if lang:
        try:
            lexer = get_lexer_by_name(lang, stripall=False)
        except ClassNotFound:
            lexer = None
    else:
        lexer = None
    if lexer is None:
        # No language tag (or unrecognised) — emit a plain block.
        # ``html_escape`` (markupsafe) prevents the code contents
        # from being interpreted as HTML markup.
        return f"<pre><code>{html_escape(code)}</code></pre>\n"
    formatter = HtmlFormatter(nowrap=False, cssclass="codehilite")
    # ``pygments.highlight`` is typed ``Any`` upstream; explicit
    # cast keeps mypy strict-no-any-return happy.
    rendered: str = highlight(code, lexer, formatter)
    return rendered


# The rules below take markdown-it-py's render-rule arguments (renderer, tokens, idx, options, env) and need none
# of them: each emits fixed markup that puts the element in a class the stylesheets already know.


def _render_table_open(*_: object) -> str:
    """Wide tables (the manifest spec has several) scroll inside the panel instead of forcing the page wide."""
    return '<div class="table-scroll">\n<table>\n'


def _render_table_close(*_: object) -> str:
    return "</table>\n</div>\n"


def _render_hr(*_: object) -> str:
    return '<hr class="rule">\n'


def _render_blockquote_open(*_: object) -> str:
    return '<blockquote class="notice">\n'


# Token colours for highlighted code: one set for the light styles, one for the dark ones. Only the token rules;
# the block itself (background, border, padding) is styled by docs.css with the page's own tokens.
PYGMENTS_CSS = "\n".join(
    [
        *HtmlFormatter(style="default").get_token_style_defs(".codehilite"),
        *HtmlFormatter(style="native").get_token_style_defs(
            ['[data-style="dark"] .codehilite', '[data-style="simple-dark"] .codehilite']
        ),
    ]
)


_MD = _build_md()


# ─── Sidebar / SUMMARY.md parsing ───────────────────────────────────


@dataclass(frozen=True)
class _SidebarLink:
    """One entry in the rendered sidebar."""

    title: str
    slug: str  # filename without .md, e.g. "manifest_spec"


@dataclass(frozen=True)
class _SidebarSection:
    """A header + the links beneath it."""

    title: str  # may be empty (for the unsectioned intro entry)
    links: tuple[_SidebarLink, ...]


_SUMMARY_LINE_RE = re.compile(r"^\s*[-*]\s+\[(?P<title>[^\]]+)\]\((?P<href>[^)]+)\)\s*$")
_SUMMARY_INTRO_RE = re.compile(r"^\s*\[(?P<title>[^\]]+)\]\((?P<href>[^)]+)\)\s*$")
_SUMMARY_HEADER_RE = re.compile(r"^#\s+(?P<title>.+?)\s*$")


def _parse_summary(summary_text: str) -> tuple[_SidebarSection, ...]:
    """Parse ``SUMMARY.md`` into a list of sections.

    Recognised line shapes:
      ``# Title``             → starts a new section
      ``[Foo](./foo.md)``     → unsectioned intro link
      ``- [Foo](./foo.md)``   → link inside the current section

    Everything else (blank lines, comments, etc.) is ignored.
    Slugs are derived by stripping the leading ``./`` and trailing
    ``.md`` from the link target.  Links pointing at anything other
    than a sibling ``.md`` file are dropped — we don't try to
    follow external URLs from the sidebar.
    """
    sections: list[_SidebarSection] = []
    intro_links: list[_SidebarLink] = []
    current_title: str | None = None
    current_links: list[_SidebarLink] = []

    def _flush() -> None:
        if current_title is None and not current_links:
            return
        if current_title is None:
            return  # intro entries handled below
        sections.append(_SidebarSection(title=current_title, links=tuple(current_links)))

    for raw_line in summary_text.splitlines():
        line = raw_line.rstrip()
        if (
            not line.strip()
            or line.lstrip().startswith("#")
            and line.lstrip().lstrip("#").strip().lower() == "summary"
        ):
            continue
        m_header = _SUMMARY_HEADER_RE.match(line)
        if m_header:
            _flush()
            current_title = m_header.group("title")
            current_links = []
            continue
        m_link = _SUMMARY_LINE_RE.match(line)
        if m_link:
            slug = _slug_from_href(m_link.group("href"))
            if slug:
                current_links.append(_SidebarLink(title=m_link.group("title"), slug=slug))
            continue
        m_intro = _SUMMARY_INTRO_RE.match(line)
        if m_intro and current_title is None:
            slug = _slug_from_href(m_intro.group("href"))
            if slug:
                intro_links.append(_SidebarLink(title=m_intro.group("title"), slug=slug))
            continue

    _flush()
    # Intro section (unsectioned links at the top) prepends to the list.
    if intro_links:
        sections.insert(0, _SidebarSection(title="", links=tuple(intro_links)))
    return tuple(sections)


def _slug_from_href(href: str, base_dir: str = "") -> str | None:
    """Convert a doc href like ``./manifest_spec.md`` or ``../setup/static_ip.md`` into a slug
    like ``manifest_spec`` or ``setup/static_ip``.  ``base_dir`` is the directory of the page the
    href was written in, so relative links from a nested page resolve correctly.  Returns None
    for anything that isn't a ``.md`` file under ``docs/src/`` (external URLs, absolute paths,
    or a path that climbs out of the source tree)."""
    href = href.strip()
    if "://" in href or href.startswith("/"):
        return None
    if not href.endswith(".md"):
        return None
    slug = posixpath.normpath(posixpath.join(base_dir, href[:-3]))
    if slug.startswith("..") or slug.startswith("/"):
        return None
    return slug


# ─── Mtime-keyed render cache ───────────────────────────────────────


_render_cache_lock = threading.Lock()
_render_cache: dict[str, tuple[float, str]] = {}


def _cached_render(slug: str, path: Path) -> str:
    """Render ``path`` to HTML, caching by file mtime so we don't
    re-render unchanged files on every request.

    The cache is process-local and bounded by the number of doc
    files (~tens).  We use mtime rather than a content hash because
    the docs source is on local disk under our control — mtime is
    free, accurate, and survives file replacements via rename.
    """
    mtime = path.stat().st_mtime
    with _render_cache_lock:
        cached = _render_cache.get(slug)
        if cached and cached[0] == mtime:
            return cached[1]
    html = _MD.render(path.read_text(encoding="utf-8"))
    html = _rewrite_internal_links(html, posixpath.dirname(slug))
    with _render_cache_lock:
        _render_cache[slug] = (mtime, html)
    return html


def _rewrite_internal_links(html: str, base_dir: str = "") -> str:
    """Rewrite ``href="./foo.md"`` (and ``foo.md``, ``../setup/foo.md``) in rendered
    HTML to point at our route paths (``/docs/foo``) instead.

    Without this rewrite the sibling-page links inside the
    rendered markdown would 404 — markdown-it doesn't know about
    our URL scheme, so a link in ``introduction.md`` written as
    ``[manifest spec](./manifest_spec.md)`` would emit
    ``href="./manifest_spec.md"`` verbatim.

    ``base_dir`` is the directory of the page being rendered, so a relative link written from a
    nested page resolves the same way it does on disk.  External links, absolute paths and
    in-page fragments (``#section``) are left alone.
    """

    def _repl(match: re.Match[str]) -> str:
        href = match.group(1)
        anchor = ""
        if "#" in href:
            href, _, anchor = href.partition("#")
            anchor = "#" + anchor
        slug = _slug_from_href(href, base_dir)
        if slug is None:
            return match.group(0)
        return f'href="/docs/{slug}{anchor}"'

    return re.sub(r'href="([^"]+)"', _repl, html)


# ─── Path resolution + safety ───────────────────────────────────────


_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*$")


def _resolve_doc_path(slug: str) -> Path:
    """Resolve a sidebar slug to an absolute filesystem path,
    refusing anything that doesn't live under ``docs/src/``.

    The slug regex (``[A-Za-z0-9_-]+``) is already strict enough
    to reject anything pathological, but we still resolve the
    final path and assert it's under the docs dir as
    defence in depth.
    """
    if not _SLUG_RE.match(slug):
        raise NotFoundException()
    src = _docs_src_dir()
    candidate = (src / f"{slug}.md").resolve()
    try:
        candidate.relative_to(src.resolve())
    except ValueError as e:
        raise NotFoundException() from e
    if not candidate.is_file():
        raise NotFoundException()
    return candidate


def _flatten_links(sections: tuple[_SidebarSection, ...]) -> list[_SidebarLink]:
    """Flatten the sidebar into a single ordered list — used for
    prev/next navigation at the bottom of each page."""
    out: list[_SidebarLink] = []
    for section in sections:
        out.extend(section.links)
    return out


def _find_neighbors(slug: str, ordered: list[_SidebarLink]) -> tuple[_SidebarLink | None, _SidebarLink | None]:
    """Locate ``slug`` in ``ordered`` and return its (prev, next)
    siblings.  Both may be ``None`` (first or last page)."""
    for i, link in enumerate(ordered):
        if link.slug == slug:
            prev_l = ordered[i - 1] if i > 0 else None
            next_l = ordered[i + 1] if i < len(ordered) - 1 else None
            return prev_l, next_l
    return None, None


def _read_summary() -> tuple[_SidebarSection, ...]:
    """Read + parse ``SUMMARY.md`` if present.  Falls back to a
    single ungrouped list of every ``.md`` file in ``docs/src/``
    when the SUMMARY file is missing (e.g. tests that drop fixture
    markdown in directly)."""
    src = _docs_src_dir()
    summary_path = src / _SUMMARY_FILENAME
    if summary_path.is_file():
        return _parse_summary(summary_path.read_text(encoding="utf-8"))
    # Fallback: list every .md alphabetically.
    links = []
    for p in sorted(src.glob("*.md")):
        slug = p.stem
        if slug == _SUMMARY_FILENAME.removesuffix(".md"):
            continue
        # Use the first-line "# Title" if present, otherwise the slug.
        first_line = p.read_text(encoding="utf-8").splitlines()[0:1]
        title = (
            first_line[0].lstrip("# ").strip()
            if first_line and first_line[0].startswith("# ")
            else slug.replace("_", " ").title()
        )
        links.append(_SidebarLink(title=title, slug=slug))
    return (_SidebarSection(title="", links=tuple(links)),)


# ─── Markdown export ────────────────────────────────────────────────

_COPY_ICON = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><use href="#i-copy"></use></svg>'
_MANUAL_TIP = "Copy <b>entire</b> manual"
_PAGE_TIP = "Copy page as Markdown"
_H1_END_RE = re.compile(r"</h1>")

_ALL_MARKDOWN_LEAD = (
    "# Cloud in a Bottle Manual\n"
    "\n"
    "Every page of `docs/src/`, in `SUMMARY.md` reading order, as one document.  Pages are separated\n"
    "by `---` and tagged with their source path; a relative link like `./routing.md` points at\n"
    "another page in this file."
)


def _copy_button(href: str, tip_html: str, aria_label: str) -> str:
    """A copy control.  ``tip_html`` is markup, so it must only ever be a constant from above —
    never a page title or anything else read off disk."""
    return (
        f'<a class="copy-md" href="{html_escape(href)}" aria-label="{html_escape(aria_label)}">'
        f'{_COPY_ICON}<span class="tip" aria-hidden="true">{tip_html}</span></a>'
    )


def _with_page_copy_button(content_html: str, slug: str, page_title: str) -> str:
    """Put the copy control in the page's ``<h1>``, or float it above the prose when the page
    has none (``routing.md`` opens at ``##``)."""
    button = _copy_button(f"/docs/{slug}.md", _PAGE_TIP, f"Copy {page_title} as Markdown")
    html, replaced = _H1_END_RE.subn(f"{button}</h1>", content_html, count=1)
    return html if replaced else f'<div class="page-actions">{button}</div>{content_html}'


def _concatenated_markdown() -> str:
    """Every page joined into one document, in ``SUMMARY.md`` order.  Sources go out verbatim, so
    the export can't drift from what the page routes serve."""
    lead = f"{_ALL_MARKDOWN_LEAD}\n\nSource: {SOURCE_URL}" if SOURCE_URL else _ALL_MARKDOWN_LEAD
    pages: list[str] = [lead]
    for link in _flatten_links(_read_summary()):
        try:
            path = _resolve_doc_path(link.slug)
        except NotFoundException:
            logger.warning("{} lists {}.md, but no such file exists; omitting it", _SUMMARY_FILENAME, link.slug)
            continue
        pages.append(f"<!-- docs/src/{link.slug}.md -->\n\n{path.read_text(encoding='utf-8').strip()}")
    return "\n\n---\n\n".join(pages) + "\n"


def _page_title(slug: str, path: Path) -> str:
    """Use the page's first ``# H1`` as the title, falling back to
    the slug with underscores converted to spaces."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return slug.rsplit("/", 1)[-1].replace("_", " ").title()


# ─── Routes ─────────────────────────────────────────────────────────


@get("/docs", sync_to_thread=False, raises=[NotFoundException, ServiceUnavailableException])
def docs_index() -> Template:
    """The docs landing page, served from ``introduction.md``.

    Litestar normalises trailing slashes during routing, so this single
    handler serves both ``/docs`` and ``/docs/``.

    Raises a 503 with an actionable message if the markdown source
    directory is missing.
    """
    return _render_doc(_DEFAULT_INDEX, is_index=True)


@get(_ALL_MARKDOWN_PATH, sync_to_thread=False, raises=[ServiceUnavailableException])
def docs_all_markdown() -> Response[str]:
    """The whole manual as one markdown document."""
    _require_docs_src()
    return Response(content=_concatenated_markdown(), media_type=MediaType.TEXT)


@get(
    "/docs/{slug:path}",
    sync_to_thread=False,
    raises=[NotFoundException, ServiceUnavailableException],
)
def docs_slug(slug: FromPath[str]) -> Response[Any]:
    """``/docs/routing`` renders the page; ``/docs/routing.md`` returns its source.

    A ``path`` parameter (not ``str``) so pages in subdirectories — ``/docs/setup/static_ip`` —
    resolve; Litestar hands it to us with a leading slash.  The ``.md`` suffix is stripped here
    rather than routed separately because Litestar matches path parameters per whole segment: a
    ``/docs/{slug:str}.md`` handler registers without complaint but never matches.  The slug
    regex still runs after stripping, so ``foo.md.bak`` and ``../secrets.md`` stay 404s.
    """
    slug = slug.lstrip("/")
    if slug.endswith(".md"):
        return _raw_doc(slug.removesuffix(".md"))
    return _render_doc(slug)


def _require_docs_src() -> None:
    """Ensure the docs source directory exists.

    Raises:
        ServiceUnavailableException: If the docs source directory is missing.
    """
    src = _docs_src_dir()
    if not src.is_dir():
        raise ServiceUnavailableException(
            detail=(
                "The Cloud in a Bottle docs source directory is missing on this installation. "
                f"Expected: {src}.  This usually means the Cloud in a Bottle code checkout is "
                "incomplete; reinstalling the Cloud in a Bottle service should fix it."
            )
        )


def _raw_doc(slug: str) -> Response[str]:
    """Return one page's markdown source verbatim.

    Raises:
        NotFoundException: If ``slug`` does not identify a markdown page.
        ServiceUnavailableException: If the docs source directory is missing.
    """
    _require_docs_src()
    path = _resolve_doc_path(slug)
    return Response(content=path.read_text(encoding="utf-8"), media_type=MediaType.TEXT)


def _render_doc(slug: str, *, is_index: bool = False) -> Template:
    """Render one documentation page as HTML. ``is_index`` marks the manual's landing page, which a phone shows as
    the contents alone.

    Raises:
        NotFoundException: If ``slug`` does not identify a markdown page.
        ServiceUnavailableException: If the docs source directory is missing.
    """
    _require_docs_src()
    path = _resolve_doc_path(slug)
    sections = _read_summary()
    content_html = _cached_render(slug, path)
    ordered = _flatten_links(sections)
    prev_l, next_l = _find_neighbors(slug, ordered)
    page_title = _page_title(slug, path)
    content_html = _with_page_copy_button(content_html, slug, page_title)
    return Template(
        template_name="docs.html",
        context={
            "sections": sections,
            "current_slug": slug,
            "is_index": is_index,
            "content_html": content_html,
            "page_title": page_title,
            "prev_link": prev_l,
            "next_link": next_l,
            "pygments_css": PYGMENTS_CSS,
            "manual_copy_button": _copy_button(_ALL_MARKDOWN_PATH, _MANUAL_TIP, "Copy the entire manual as Markdown"),
        },
    )


docs_routes = Router(path="/", route_handlers=[docs_index, docs_all_markdown, docs_slug])
