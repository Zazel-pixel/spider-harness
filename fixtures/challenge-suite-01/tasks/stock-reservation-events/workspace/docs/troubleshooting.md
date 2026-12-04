# Troubleshooting feeds

`capacity` can indicate a competing hold at the chosen warehouse. `revision_conflict` requires reconciliation between dispatchers before issuing a new revision. `event_collision` means two payloads claimed the same transmission ID. `closed` requires a fresh reservation rather than reopening an old one.

After a rejected batch, correct the feed and submit it again. A rejection during a batch must not consume any of its event IDs.
