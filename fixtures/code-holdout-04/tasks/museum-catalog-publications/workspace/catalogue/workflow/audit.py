def row_for(event, status):
    return {"id": event.id, "op": event.op, "code": event.code, "revision": event.revision, "status": status}
