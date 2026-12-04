from .calendar import room_windows
from .revisions import snapshot


def build_report(bookings, rooms, cutoff, minimum):
    if type(minimum) is not int or minimum < 1:
        raise ValueError("A positive minimum is required")
    current, conflicts = snapshot(bookings, cutoff)
    reserved = {room: [] for room in rooms}
    for booking in current:
        room = booking["room"]
        start, end = int(booking["start"]), int(booking["end"])
        if start >= end:
            raise ValueError("Invalid booking bounds")
        reserved[room].append((start, end))
    windows = []
    for room, bookings_for_room in reserved.items():
        opens, closes = rooms[room]
        for start, end in room_windows(opens, closes, bookings_for_room, minimum):
            windows.append((room, start, end))
    return windows, conflicts
