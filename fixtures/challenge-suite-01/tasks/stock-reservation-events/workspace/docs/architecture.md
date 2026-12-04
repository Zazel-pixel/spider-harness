# Service boundaries

`ReservationBook` owns the committed state. Input adapters turn text into rows; the engine handles parsed domain events. The batch layer owns the transaction boundary. Allocation and closure know stock rules, while history and revisions handle message ordering. The reporting layer projects stable dictionaries without exposing mutable storage.

Warehouse identifiers are internal routing labels. The service has no network or persistent database dependencies.
