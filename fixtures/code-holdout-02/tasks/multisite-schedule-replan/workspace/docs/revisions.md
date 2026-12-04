# Knowledge and revisions

The feed can arrive out of order. Transport arrival order must not decide the plan. The greatest numeric revision visible at the cutoff supersedes every lower revision, including when its status is cancelled.

A repeat contains the same complete event. Two distinct greatest events are ambiguous even if one has a later knowledge timestamp. Treat both as competing interpretations of a single version. The operator corrects the feed before attempting another publication.
