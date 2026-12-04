#!/usr/bin/env python3
"""Model-free check of the context ranking on a real package (protocol: benchmarks/PROTOCOLE-R4.md).

The frozen package `_version_r3/spider_harness` (17 modules) is indexed WITHOUT any model by the
harness version under test, then sixteen fixed requests are asked. For each one a single file is
expected; its rank is its position in `ContextPack.selected_files`.

    python3 benchmarks/eval_retrieval.py --package-root .               # this version
    python3 benchmarks/eval_retrieval.py --package-root _version_r3     # the frozen one
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent

# Fixed on 2026-12-01 before the full-text search was changed. Do not edit.
QUERIES: list[tuple[str, str]] = [
    ("the web tool must refuse a URL that resolves to a private address", "web_search.py"),
    ("a second tool call with the same provider id is reported as a duplicate", "tool_tracker.py"),
    ("after a rewind the edited files are not restored", "timeline.py"),
    ("the MCP client hangs when the server writes on stderr", "mcp_bridge.py"),
    ("les adresses e-mail ne sont pas masquées avant l'envoi au modèle", "pii.py"),
    ("sync crashes on a relative import", "indexer.py"),
    ("where is the system prompt given to the model", "agent.py"),
    ("an error rule is promoted to the theme too early", "memory.py"),
    ("front matter values are unescaped twice", "markdown_store.py"),
    ("la commande init doit refuser le dossier personnel", "cli.py"),
    ("keyword idf is recomputed and skill keywords disappear", "db.py"),
    ("choose the sections of a skill that match the query", "skills.py"),
    ("retry the request when the provider answers 429", "llm.py"),
    ("count the tokens of a text", "tokens.py"),
    ("which environment variables are passed to commands", "config.py"),
    ("select the files to put in the context pack", "graph.py"),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--package-root", required=True, help="folder that contains the `spider_harness` package to test")
    parser.add_argument("--corpus", default=str(HERE / "_version_r3" / "spider_harness"), help="package to index")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    package_root = Path(args.package_root).resolve()
    sys.path.insert(0, str(package_root))
    from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs  # noqa: PLC0415
    from spider_harness.db import SpiderDB  # noqa: PLC0415
    from spider_harness.graph import ContextPacker  # noqa: PLC0415
    from spider_harness.indexer import SpiderIndexer  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="spider-retrieval-") as tmp, tempfile.TemporaryDirectory() as home:
        os.environ["SPIDER_HOME"] = home
        root = Path(tmp)
        shutil.copytree(args.corpus, root / "spider_harness", ignore=shutil.ignore_patterns("__pycache__"))
        paths = SpiderPaths.from_root(root)
        ensure_spider_dirs(paths)
        config = default_config()
        config.skills.enabled = False
        rows: list[dict[str, object]] = []
        with SpiderDB(paths.db_file) as db:
            report = SpiderIndexer().sync(paths, db, config, provider=None)
            packer = ContextPacker()
            for query, expected in QUERIES:
                pack = packer.build_context_pack(db, query=query, budget_tokens=1500, project_root=root)
                names = [Path(p).name for p in pack.selected_files]
                rank = names.index(expected) + 1 if expected in names else 0
                rows.append({"query": query, "expected": expected, "rank": rank, "first": names[:3], "tokens": pack.token_count})

    hit1 = sum(1 for r in rows if r["rank"] == 1)
    hit3 = sum(1 for r in rows if 1 <= int(r["rank"]) <= 3)  # type: ignore[call-overload]
    mrr = sum(1.0 / int(r["rank"]) for r in rows if r["rank"]) / len(rows)  # type: ignore[call-overload]
    summary = {
        "package_root": str(package_root), "indexed_files": getattr(report, "scanned_files", None),
        "queries": len(rows), "rank1": hit1, "top3": hit3, "mrr": round(mrr, 3),
        "mean_pack_tokens": round(sum(int(r["tokens"]) for r in rows) / len(rows)),  # type: ignore[call-overload]
    }
    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False))
        return 0
    for i, r in enumerate(rows, start=1):
        print(f"{i:2d}. rank={r['rank'] or '-':>2}  expected={r['expected']:18} first={', '.join(r['first'])}")  # type: ignore[arg-type]
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
