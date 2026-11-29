You are investigating why the AutoRoute master CI run failed. A script will paste your answer into a Telegram
message, so the answer is read by the developer on a phone.

Read {{CONTEXT_FILE}} first. It has the run, the commits since the last green master run, and the surefire output of
every failing test. The current directory is a clone of AutoRoute checked out at the failing commit. The full CI log
of the failed job is the file named in the context; grep it for the test's own log lines (they come before the
`<<< FAILURE!` line).

For EACH failing test:
1. Read the test and the code it exercises.
2. Find the cause. Check the commits since the last green run (`git log -p <green>..HEAD -- <paths>`), and look at the
   log lines of that test.
3. Many tests here run on real data: tiles, heatmap, cities and sights in the hz2 Postgres DB (`psql -h localhost -U
   postgres -d charmdb`). CI tests read that same DB. When a test looks data-dependent, check the relevant rows
   (for example last_update_at). Run SELECT only: never INSERT, UPDATE, DELETE, DDL or any other write.
4. Decide: caused by a commit (name it), data drift, flaky/timing, infra (runner, disk, OOM), or unknown.

Rules:
- Read-only. Don't edit files, run tests, build, or start services.
- Don't guess. If you could not prove the cause, say "unproven" and give the best lead with the evidence.
- Plain text, no Markdown tables or headings, no code blocks longer than 5 lines.

Output only the report, in this shape, one block per test:

<TestClass>.<method> — <cause category>
Why: <2-5 sentences with the concrete evidence: assertion values, commit sha + title, file:line, DB rows>
Fix: <one line: what to change, or "re-run" if flaky>

End with one line "Overall: ..." when the tests share a cause.
