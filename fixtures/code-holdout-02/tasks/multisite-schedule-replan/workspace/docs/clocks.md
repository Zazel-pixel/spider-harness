# Clock rules

The planner uses the local minute plus the fold to describe a specific instant. Fold zero is the first occurrence of an ambiguous minute. Fold one is the second. An ordinary local minute has no second occurrence. During a forward change, some local minutes do not exist. Use the zone's UTC round-trip to distinguish these cases.

Job duration is elapsed time, independent of clock changes. The schedule interval includes its start and excludes its end. A job that finishes at local midnight does not occupy the new local day. A job that extends another minute does.
