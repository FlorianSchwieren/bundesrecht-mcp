# bundesrecht-mcp

MCP server for German federal law from gesetze-im-internet.de. The source, identifiers and known problems are in `src/bundesrecht_mcp/SOURCE.md`.

- `ingest.py` downloads `gii-toc.xml` and one `xml.zip` per law; `parse.py` reads the gii-norm XML; `process.py` builds `index.sqlite` and Markdown; `server.py` wires up the shared law tools.
- `src/bundesrecht_mcp/_core/` is the server's base: polite downloads, dated snapshots, `as_of` builds, citations, the tool interface and its conformance checks; `tests/core/` tests it. Keep it general: nothing source-specific goes there.
- Raise `PROCESSOR_VERSION` in `process.py` when processed output changes.
- Tests: `pytest`. Format: `yapf -i -r src tests`.

## Rules

- Respect robots.txt (RFC 9309). A block is never worked around: not with other user agents, mirrors or headless browsers; bot challenges count as a block. Ask the operator for an approved route instead.
- At most one request per second per host, more if Crawl-delay asks; retries honour Retry-After.
- The User-Agent is `bundesrecht-mcp/<version>`. Never put personal data into requests.
- Every step has its own command: `ingest` downloads into `raw/<date>/`, `process` builds `processed/<date>/` and is repeatable, `serve` is read-only; `update` runs both and switches `CURRENT` only if everything succeeded.
- Untrusted input: XML with `defusedxml`, HTML with lxml's HTML parser (`no_network=True`), output paths through `Snapshot.get_output_path`, links validated before download.
- Tests use no network: fakes for HTTP sessions, small synthetic fixtures in `tests/testdata/`.
- Python 3.10 or newer, Google Python style, formatted with `yapf`. Docs in plain, short English; German for terms the source uses.
- Commits carry no AI attribution lines.
