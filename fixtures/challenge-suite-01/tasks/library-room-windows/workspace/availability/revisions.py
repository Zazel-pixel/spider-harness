def snapshot(bookings, cutoff):
    current = {}
    for booking in bookings:
        identifier = booking["id"]
        prior = current.get(identifier)
        if prior is None or booking["revision"] >= prior["revision"]:
            current[identifier] = booking
    return [booking for booking in current.values() if int(booking["observed"]) <= cutoff], []
