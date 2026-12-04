# Warehouse playbook

Keep the reservation ID when moving an existing hold between warehouses. Advance the revision on each intentional change and use a fresh event ID. A retry of the same transmission keeps the event ID and all event fields.

When closing a reservation, send the terminal action without repeating the item fields. Use `fulfill` only when goods were taken from stock. Use `release` when goods stay on hand.
