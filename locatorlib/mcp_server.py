"""Local stdio MCP server for locatorlib.

Exposes single-library lookups to AI coding agents. There is no cross-library
query and no tool that mutates configuration. Every hit is a locator only:
verify against the original page before quoting.
"""
import subprocess
from typing import Annotated

from . import core
from . import engine as v2
from . import topics
from mcp.server.fastmcp import FastMCP
from pydantic import Field

mcp = FastMCP('locatorlib')


@mcp.tool()
def libs() -> list[str]:
    """List the registered, mutually isolated libraries. Hits are locators only; verify against the original."""
    return list(core.load_registry()['libs'])


@mcp.tool()
def status(lib: str) -> dict:
    """Show whether one library's derived data (outline, vectors, glossary) is current or stale."""
    return v2.library_status(v2.Library(lib))


@mcp.tool()
def book_ref(lib: str, table: str, query: str = '', json: bool = True) -> dict | str:
    """Query a hand-built reference table of one library. Every entry carries chunk_id, pages and check state."""
    from . import reftables
    result = reftables.query_ref(lib, table, query)
    return result if json else reftables.format_ref(result)


@mcp.tool()
def book_search(lib: str, query: str, per_source: int = 3, source: str | None = None,
                expand: bool = True, no_variant: bool = False,
                json: bool = True, *, show_sensitive: bool = False) -> dict | str:
    """Search one library, grouped by source, including sources with zero hits. Hits are locators only."""
    result = v2.gsearch(v2.Library(lib), query, per_source, source, expand, no_variant,
                        literal=not expand, show_sensitive=show_sensitive)
    return result if json else v2.format_groups(result)


@mcp.tool()
def book_vsearch(lib: str, query: str, mode: str = 'hybrid', model: str = 'e5',
                 limit: int = 8, show_sensitive: bool = False, primary_only: bool = False,
                 json: bool = True) -> dict | str:
    """Offline vector or hybrid (RRF K=60) search in one library. Requires the optional vector extra."""
    result = v2.vsearch(v2.Library(lib), query, mode=mode, model=model, limit=limit,
                        show_sensitive=show_sensitive, primary_only=primary_only)
    return result if json else v2.format_vsearch(result)


@mcp.tool()
def book_chunk(lib: str, chunk_id: str) -> str:
    """Read one chunk's metadata and full indexed text. Hits are locators only; verify against the original."""
    return v2.chunk_text(v2.Library(lib), chunk_id)


@mcp.tool()
def book_verify(lib: str, chunk_id: str) -> dict:
    """Return where a chunk lives in the original (file, printed page, PDF page, command to open it)."""
    return core.verify_chunk(lib, core.load_registry(), chunk_id)


@mcp.tool()
def book_page(lib: str, source: str, print_page: int | None = None, pdf_page: int | None = None) -> str:
    """Read one page of a registered PDF (or PDF text export) by printed page or physical PDF page (exactly one)."""
    library = v2.Library(lib)
    book = library.source(source)
    if (pdf_page is None) == (print_page is None):
        raise ValueError('Specify exactly one of print_page or pdf_page')
    if pdf_page is not None and pdf_page < 1:
        raise ValueError('PDF pages start at 1')
    if book.get('format') == 'pdf_text_export':
        text = core.extract_realtime_page(lib, library.registry, source, print_page, pdf_page)
        return f"{source} | PDF page {pdf_page} | text export\n{text.strip() or 'No extractable text on this page.'}\n{v2.NOTICE}"
    ref = book.get('must_verify_with') or book['path']
    target = library.books.get(ref) if isinstance(ref, str) else None
    if target is None:
        target = next((s for s in library.sources if s['path'] == ref), None)
    rel = target['path'] if target else ref
    if not isinstance(rel, str) or not rel.lower().endswith('.pdf'):
        raise ValueError(f'No registered PDF for source: {source}')
    path = core.check_path_in_root(library.root, rel)
    if print_page is not None:
        rule = (target or {}).get('page_rule') or book.get('page_rule') or {}
        mapping = core.load_csv_page_map(library.root, rule['path']) if rule.get('type') == 'csv' else None
        pdf_page = core.compute_pdf_page_from_print(print_page, rule, mapping)
        if pdf_page is None:
            with library.connect() as conn:
                found = conn.execute('SELECT DISTINCT page_pdf FROM chunks WHERE source_id=? AND page_print=? AND page_pdf IS NOT NULL',
                                     (source, print_page)).fetchall()
            if len(found) != 1:
                raise ValueError('No unique PDF page for this printed page; pass pdf_page instead')
            pdf_page = found[0][0]
    if pdf_page < 1:
        raise ValueError('This printed page does not map to a valid PDF page')
    tool = core.find_binary('pdftotext')
    if not tool:
        raise RuntimeError('pdftotext is not installed')
    proc = subprocess.run([tool, '-f', str(pdf_page), '-l', str(pdf_page), str(path), '-'],
                          timeout=60, capture_output=True)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors='replace'))
    text = proc.stdout.decode(errors='replace').strip()
    return f"{path} | PDF {pdf_page}\n{text or 'No text layer; open the page image.'}\n{v2.NOTICE}"


@mcp.tool()
def book_toc(lib: str, source: str | None = None) -> dict:
    """Read one library's built outline (or its not-built state)."""
    return v2.read_toc(v2.Library(lib), source)


@mcp.tool()
def topic_list(lib: str) -> str:
    """List topic pages for one library and their check status. Topic pages are derivative, not sources."""
    return topics.topic_output(v2.Library(lib), 'list')


@mcp.tool()
def topic_read(lib: str, page: str, entry: str | None = None) -> str:
    """Read a topic page or one numbered entry. Topic pages are derivative, not sources."""
    return topics.topic_output(v2.Library(lib), 'read', page, entry)


@mcp.tool()
def topic_search(lib: str, query: Annotated[str, Field(min_length=1)]) -> str:
    """Search topic pages of one library (simplified/traditional variants included)."""
    return topics.topic_output(v2.Library(lib), 'search', term=query)


@mcp.tool()
def topic_lint(lib: str, page: str | None = None) -> dict:
    """Run the mechanical checks on topic pages and save the result."""
    return topics.topic_lint(v2.Library(lib), page)


def main():
    mcp.run()


if __name__ == '__main__':
    main()
