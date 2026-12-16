# CodeQL security scanning

The standalone `emergencescience/histrategy` repository runs CodeQL on pull
requests targeting `main`, pushes to `main`, every Monday at 03:23 UTC, and
manual workflow dispatches. The public repository is eligible without a paid
GitHub Code Security subscription.

The workflow scans Python (including `histrategy-engine/`) and the retained
browser JavaScript under `histrategy/web/`, using the default security queries.
Neither language requires a build. No application services, LLM credentials,
database credentials, or package installation are needed. The separate
`histrategy-web` repository and the parent emergence repository are not scanned
by this workflow.

After pushing this workflow, inspect Actions → CodeQL for both language jobs
and Security → Code scanning for findings. Scheduled/manual runs become
available after the workflow reaches the default branch. If GitHub default
setup is already enabled, switch it to advanced setup before using this
workflow; the two modes should not run together.

Review alerts before making this check a merge requirement. CodeQL complements
dependency updates and permission tests; it does not validate room ownership,
game rules, proxy trust boundaries, or LLM prompt safety.
