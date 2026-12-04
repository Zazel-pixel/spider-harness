# Report publication

The output CSV is sorted by job identifier. It contains job, revision, site, UTC start, UTC end and crew. The JSON change report holds the cutoff, sorted added, updated, removed and unchanged job identifiers, and site peaks. A revision change counts as an update even if the occupied interval stays identical.

The plan and delta destinations must be distinct paths in existing directories. They may not resolve to an input. An existing output destination must be a regular file. Anything that prevents publication is category io. If validation or publication fails, preserve the original bytes at both outputs, or their absence, after the command returns. This contract does not promise a shared filesystem snapshot while the two paths are being replaced.

Success exits zero. Failure exits two and prints the category in brackets on standard error. Logs from the operator wrap the command externally.
