"""Choose one event for each job at the requested knowledge cutoff."""


def active_events(events, cutoff):
    selected = {}
    for event in events:
        if event.known_at >= cutoff:
            continue
        previous = selected.get(event.job)
        if previous is None or event.revision >= previous.revision:
            selected[event.job] = event
    return [event for _, event in sorted(selected.items()) if event.status == "booked"]
