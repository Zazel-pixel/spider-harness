"""Warehouse stock effect of an accepted receipt."""


def stock_effect(receipt, order):
    if receipt.status == "cancelled":
        return None
    return (receipt.warehouse, order.sku, "restock"), receipt.units
