"""Check the crew usage of the proposed plan and report site peaks."""

from ..errors import ScheduleError


def site_peaks(placements, sites):
    peaks = dict.fromkeys(sites, 0)
    for placement in placements:
        site = sites[placement.site]
        if placement.crew > site.capacity:
            raise ScheduleError("capacity", f"{placement.job} requires too many crew at {site.key}")
        peaks[site.key] = max(peaks[site.key], placement.crew)
    return peaks
