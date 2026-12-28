# functional-testing: fast tests with a database

Load on demand: when a test file that uses a database takes longer than about three minutes, or before you write a new
one that needs a real schema.

1. **Measure first.** Record the time of every check and of the set-up before you change anything. Speed up what the
   numbers name, not what looks slow.
2. **Keep a ready schema.** Build the schema once and store it (a template database, a dump or a database file), then
   give each test file its own copy. Do not run all migrations at every start. The key of the stored copy is a digest of
   every migration, seed and schema setting and of the database version; when one of them changes, build it again.
3. **Prove that the fast database equals the real one.** A separate test builds the schema by the real migrations and
   compares tables, columns, types, defaults, constraints, indexes, triggers, functions, access policies and grants, and
   seed rows with the stored copy. Without this test the stored copy is not evidence.
4. **Run independent work at the same time.** Give every file, and every independent part of a long file, its own
   database, schema or port. Start only as many as the machine carries; on a loaded machine two or three.
5. **Do not repeat a slow run blindly.** A file that took longer than three minutes is split by time (step 1) before it
   is run again.

Never remove, merge, skip or weaken a check to save time, and never put a mock in the place of the database where the
database behaviour is what is tested. Compare the number of checks and the assertions before and after the change.

At least one run per sprint applies the real migrations from an empty database.

Seen in one project of this workspace (operator report, 2026-12-28): the longest file fell from 27 minutes to 3 minutes
43 seconds with all 156 checks passing, and 6 of 6 checks showed that the fast database equals the real one.
