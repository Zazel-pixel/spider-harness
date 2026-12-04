# Museum collection catalogue

Editors submit and approve descriptive records before updating the public catalogue. An export is regenerated from the seed catalogue and a complete JSONL event file.

```bash
python3 -m catalogue --seed examples/objects.json --events examples/publication.jsonl --output /tmp/catalogue.json
python3 -m unittest discover -s tests
```

[Workflow rules](docs/workflow.md) · [Exchange format](docs/exchange.md) · [Integration map](docs/integration.md)
