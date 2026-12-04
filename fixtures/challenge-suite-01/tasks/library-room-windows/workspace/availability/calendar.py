def room_windows(opens, closes, reservations, minimum):
    free = []
    boundary = opens
    for start, end in sorted(reservations):
        if start > boundary and start - boundary >= minimum:
            free.append((boundary, start))
        boundary = end
    if closes - boundary >= minimum:
        free.append((boundary, closes))
    return free
