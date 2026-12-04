"""Stable JSON report used by shift leaders to reconcile changes."""

import json

from ..cutoff import format_utc


def render_delta(previous, placements, cutoff, peaks):
    now = {placement.job: placement for placement in placements}
    old_ids, new_ids = set(previous), set(now)
    common = old_ids & new_ids
    changed = {job for job in common if previous[job] != now[job]}
    payload = {
        "cutoff": format_utc(cutoff),
        "added": sorted(new_ids - old_ids),
        "removed": sorted(old_ids - new_ids),
        "updated": sorted(changed),
        "unchanged": sorted(common - changed),
        "site_peak": {site: peaks[site] for site in sorted(peaks)},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
