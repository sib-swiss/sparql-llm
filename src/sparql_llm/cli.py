"""`sparql-llm` command line interface: build the index, serve the API, or run the MCP server.

sparql-llm index                        # rebuild the index, replace the current one if healthy, without downtime
sparql-llm info [-i data/lancedb]       # show what an index contains
sparql-llm serve [--workers 6]          # serve the API, after building the index when missing
sparql-llm [mcp] [--http]               # run the MCP server, default command for MCP clients (`uvx sparql-llm`)
"""

import argparse
import contextlib
import logging
import sys
from pathlib import Path

import uvicorn

from sparql_llm.config import settings
from sparql_llm.indexing.index_resources import MIN_SIZE_RATIO, ensure_index, reindex
from sparql_llm.mcp_server import get_mcp_app, get_transport_security
from sparql_llm.utils import EndpointsMetadataManager
from sparql_llm.vectordb import count_docs, db, index_model, metadata_file

COMMANDS = {"index", "info", "serve", "mcp"}


def index(args: argparse.Namespace) -> None:
    try:
        reindex(args.min_ratio)
    except RuntimeError as e:
        sys.exit(str(e))


def info(args: argparse.Namespace) -> None:
    # Checked first, connecting to a missing index creates its folder
    exists = Path(args.index).is_dir()
    if args.count:
        print(count_docs(args.index) if exists else 0)
        return
    if not exists:
        sys.exit(f"No index in {args.index}")
    print(f"📂 Index: {Path(args.index).resolve()}")
    print(f"🧠 Embedding model: {index_model(args.index)}")
    print(f"📄 Documents: {count_docs(args.index)}")
    conn = db(args.index)
    for table_name in conn.list_tables().tables:
        table = conn.open_table(table_name)
        print(f"\n🗃️ Table `{table_name}`: {table.count_rows()} rows")
        if table_name == settings.docs_table and table.count_rows():
            counts = table.to_pandas().groupby(["endpoint_url", "doc_type"]).size()
            print(counts.to_string())
    if metadata_file(args.index).is_file():
        metadata = EndpointsMetadataManager(settings.endpoints, metadata_file(args.index))
        print(f"\n🏷️ Endpoints metadata: {len(metadata.void_dict)} endpoints, {len(metadata.prefixes_map)} prefixes")


def serve(args: argparse.Namespace) -> None:
    # Built once in this process, before uvicorn starts the workers
    ensure_index()
    log_config = args.log_config if Path(args.log_config).is_file() else uvicorn.config.LOGGING_CONFIG
    uvicorn.run(
        "sparql_llm.agent.main:app",
        host=args.host,
        port=args.port,
        workers=args.workers,
        reload=args.reload,
        log_config=log_config,
    )


def mcp(args: argparse.Namespace) -> None:
    # STDIO transport uses stdout for the protocol, the indexing output goes to stderr
    with contextlib.redirect_stdout(sys.stderr):
        ensure_index()
    server = get_mcp_app(enable_uniprot_tools=settings.enable_uniprot_tools)
    if args.http:
        server.run(
            transport="streamable-http",
            port=args.port,
            stateless_http=True,
            json_response=True,
            transport_security=get_transport_security(),
        )
    else:
        server.run()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="sparql-llm",
        description=f"Chat and MCP server to query the SPARQL endpoints of the {settings.app_org}",
        epilog="Without command, runs the MCP server (`mcp`)",
    )
    commands = parser.add_subparsers(title="commands", required=True)

    cmd = commands.add_parser(
        "index",
        help="Rebuild the index of the SPARQL endpoints alongside the current one, and replace it if healthy. A running "
        "API uses the new index without restart",
    )
    cmd.add_argument(
        "--min-ratio",
        type=float,
        default=MIN_SIZE_RATIO,
        help="Minimum ratio of the documents of the current index the new index must have (default: %(default)s)",
    )
    cmd.set_defaults(func=index)

    cmd = commands.add_parser("info", help="Show the embedding model, tables and documents of an index")
    cmd.add_argument("-i", "--index", default=settings.lancedb_path, help="Folder of the index (default: %(default)s)")
    cmd.add_argument("--count", action="store_true", help="Only print the number of documents, 0 when missing")
    cmd.set_defaults(func=info)

    cmd = commands.add_parser("serve", help="Serve the API (chat UI, /chat and /mcp), building the index when missing")
    cmd.add_argument("--host", default="127.0.0.1", help="Host to bind (default: %(default)s)")
    cmd.add_argument("--port", type=int, default=8000, help="Port to bind (default: %(default)s)")
    cmd.add_argument("--workers", type=int, default=1, help="Number of worker processes (default: %(default)s)")
    cmd.add_argument("--reload", action="store_true", help="Reload on code changes, for development")
    cmd.add_argument(
        "--log-config", default="logging.yml", help="Logging config file, if it exists (default: %(default)s)"
    )
    cmd.set_defaults(func=serve)

    cmd = commands.add_parser("mcp", help="Run the MCP server, with STDIO transport by default")
    cmd.add_argument("--http", action="store_true", help="Use Streamable HTTP transport")
    cmd.add_argument("--port", type=int, default=8888, help="Port of the HTTP transport (default: %(default)s)")
    cmd.set_defaults(func=mcp)

    argv = sys.argv[1:] if argv is None else argv
    # No command: MCP server, e.g. `uvx sparql-llm` in MCP clients config, or `sparql-llm --http`
    if not argv or (argv[0] not in COMMANDS and argv[0] not in {"-h", "--help"}):
        argv = ["mcp", *argv]
    args = parser.parse_args(argv)
    # Show the indexing logs on stderr, the `sparql_llm` logger has no handler
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args.func(args)
