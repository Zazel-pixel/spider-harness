from .identifiers import identifier


def location(warehouse, sku):
    return identifier(warehouse, "warehouse"), identifier(sku, "sku")
