"""Orchestrate the real planning entry point independently of the CLI."""

from .capacity import site_peaks
from .closures import check_calendar
from .localtime import place
from .revisions import active_events


def reconcile(sites, events, cutoff):
    jobs = []
    for event in active_events(events, cutoff):
        site = sites[event.site]
        placement = place(event, site)
        check_calendar(placement, site)
        jobs.append(placement)
    return jobs, site_peaks(jobs, sites)
