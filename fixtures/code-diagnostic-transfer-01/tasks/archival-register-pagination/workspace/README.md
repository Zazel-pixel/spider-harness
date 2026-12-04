# Archive Registry

An offline Python 3 and SQLite catalogue for staff exporting historical archives. A page is suitable for the next export request when its cursor is present.

```python
from archive_registry import Registry

with Registry("catalogue.sqlite") as registry:
    registry.add("arc-200","north","scan","2026-03-20T14:00:00Z","Intake sheet")
    page = registry.page(collection="north", limit=20)
```

The [feed contract](docs/feed-contract.md) specifies ordering, filters, and cursor behavior. Run the tests with `python3 -B -m unittest discover -s tests`.
