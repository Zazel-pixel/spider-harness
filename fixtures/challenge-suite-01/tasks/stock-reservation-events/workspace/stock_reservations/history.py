def seen_event(history, event):
    return event.event_id in history


def remember(history, event):
    history[event.event_id] = event
