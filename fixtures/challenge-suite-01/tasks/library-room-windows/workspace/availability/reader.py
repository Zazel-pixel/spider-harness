import csv
import json


def read_bookings(path):
    with open(path, newline="", encoding="utf-8") as source:
        return list(csv.DictReader(source))


def read_rooms(path):
    with open(path, encoding="utf-8") as source:
        rooms = json.load(source)
    return {room: (int(bounds["opens"]), int(bounds["closes"])) for room, bounds in rooms.items()}
