"""Regenerate the public catalogue from replayable inputs."""

import argparse
from pathlib import Path
import sys

from .api import Catalog
from .errors import CatalogError
from .io import load_events, load_seed
from .io.output import write_export


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        catalog = Catalog(load_seed(args.seed))
        with args.output.open("w", encoding="utf-8") as destination:
            catalog.apply(load_events(args.events))
            write_export(destination, catalog.snapshot())
    except (CatalogError, OSError) as error:
        print(f"catalog error: {error}", file=sys.stderr)
        return 2
    return 0
