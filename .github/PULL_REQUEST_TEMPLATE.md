<!--
Keep the five lines below at the top.
Fill in exactly one of Issue, Upkeep, and Reverts, and leave the other two as they are.
  Issue:   the issue this builds or shapes, such as #12. Its owner must hold the claim.
           Shape PRs use sharded files: spec/clauses/<ID>.md, tests/manifest.d/<ID>.json,
           tests/cases/<ID>/*.json, and optional compile-time-only tests/stubs_test.go (G3).
  Upkeep:  a reason. Only the Emergency Stop Holder or Deputy opens upkeep pull requests.
  Reverts: the pull request this undoes (opened automatically by Arbiter or by Stop Holder).
Agent and Model name what wrote the change. Write "none" if a person wrote it.
For a typed amendment (code_interface | test_defect | scope), also comment `/amend <type>`
on the linked issue (max 2 amendments per issue).
-->
Issue: #
Upkeep:
Reverts: #
Agent:
Model:

## What changed

## Fresh cases and verification

<!--
Note: Arbiter builds prose-stripped review bundles (`strip_prose=True`), removing PR body prose,
commit messages, and agent-instruction files before drawn reviewers score the diff.
Reviewers submit `/confirm <sha>` (with rationale + executable fresh case) or `/object <reason>`.
If a reviewer posts a failing fresh case, push a fix and commit the regression case under
`tests/fresh/` to self-resolve the objection without waiting for a human ruling.
Only post `/dispute <reason>` if you contest the objection.
-->
