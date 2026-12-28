# Captain wake

This `shift wake` ran step 1 of the Captain's *Every wake*. After compaction, load
`phx shift prompt context`, then `phx shift prompt captain`. Finish step 1 with the returned
charter, reinforcement, `issue_scout` and `status`, then continue at step 2 (*Fill capacity first*).
After filling capacity, resolve `required_flag_actions` in step 4 using the latest status
if anything changed; don't leave unowned flags for another wake.
