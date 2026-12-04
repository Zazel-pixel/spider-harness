# Availability export rules

The inputs are a bookings CSV and a room-hours JSON document. The CLI is
`python -m availability bookings.csv rooms.json export.csv --cutoff DAY --minimum MINUTES`.
The exported columns are `room,start,end`. The Python API is
`availability.build_report(bookings, rooms, cutoff, minimum)`, which returns a
pair of lists. The first is a list of `(room, start, end)` tuples and the second
is a sorted list of conflicting booking IDs.

- Select revisions known on or before the integer cutoff, then keep the highest
  integer revision of each booking ID. Collapse identical observations. If two
  distinct observations remain at the highest revision, report the ID as a
  conflict and reserve no time for it. Lower and future revisions are irrelevant.
- A selected `cancelled` booking reserves nothing. For selected `active`
  bookings, the room must exist and start must be strictly less than end. Any
  other selected status is invalid. Ignore room and time fields on cancelled or
  conflicting bookings.
- Each room has one half-open daily time window with integer endpoints. Clip
  every valid booking to that window. Join overlaps and touching intervals.
  Return the complementary windows of duration at least the minimum, including
  vacant rooms. Sort rooms lexically and times numerically within each room.
- The CLI returns zero and prints JSON with keys `conflicts` and `windows` on
  success. The windows field is the number of CSV data rows. On invalid input,
  exit nonzero and leave any existing export byte for byte intact. Keep the
  input files unchanged on success and failure.
