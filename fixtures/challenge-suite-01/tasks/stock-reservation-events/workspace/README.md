# Stock reservation event ledger

The fulfilment desk receives short batches of holds and close events from warehouse coordinators. This repository provides their in-memory replay and a CLI for reviewing daily imports.

- [Reservation contract](docs/reservation-contract.md)
- [File formats](docs/formats.md)
- [Example batches](examples/README.md)
- [Service boundaries](docs/architecture.md)

Run `python3 -m stock_reservations examples/opening.csv examples/basic.jsonl` or `python3 -m unittest discover -s tests`.
