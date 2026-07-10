# Scalable Genre & Language Filtering with Query Optimization

A demo movie-filtering service (`chatbot.py`) that shows how to do
**multi-select genre/language filtering, server-side pagination, sorting,
and dynamic facet counts** in a way that stays fast on catalogs of
5,000+ movies — and explains *why* each decision was made.

It uses SQLite (via Python's built-in `sqlite3`) so the whole thing runs
with zero external dependencies, but every idea here — schema shape,
indexing, parameterized queries, `EXPLAIN QUERY PLAN` — transfers directly
to Postgres/MySQL in a real backend.

## Running it

```bash
python3 chatbot.py                 # seeds ~5,200 movies (first run only), then interactive chatbot
python3 chatbot.py --demo          # scripted demo: filters + counts + query plans, no input needed
python3 chatbot.py --reseed --count 8000   # regenerate a bigger sample catalog
```

Interactive example:

```
you> genre=Action,Sci-Fi lang=English sort=rating:desc page=1 size=5
you> counts genre=Action lang=English
you> explain genre=Action lang=English sort=rating:desc
```

See `HELP_TEXT` in `chatbot.py` (also printed by the `help` command) for
the full command syntax.

---

## 1. Data model

```
genres(id, name UNIQUE)
movies(id, title, language, release_year, rating)
movie_genres(movie_id, genre_id)   -- many-to-many junction table
```

**Why a junction table instead of a `genre` column on `movies`?**
A movie legitimately has multiple genres (e.g. "Action, Sci-Fi"). Storing
that as a comma-separated string forces `LIKE '%Action%'` queries, which
can't use an index and degrade to a full table scan as the catalog grows.
A junction table lets genre filtering become an indexed `JOIN`/`IN` lookup
instead of substring matching.

`language` stays a plain column on `movies` because in this domain a movie
has exactly one primary language — no need for the many-to-many overhead
there. (If dubbed/multi-language editions were in scope, the same
junction-table pattern would apply to language too — see Trade-offs below.)

## 2. Indexing strategy

| Index | Purpose |
|---|---|
| `movies(language)` | direct filter on language |
| `movies(release_year)`, `movies(rating)`, `movies(title)` | support `ORDER BY` on each sortable column without a temp sort of the whole result |
| `movies(language, rating)` / `movies(language, year)` | composite indexes for the very common "filter by language + sort by rating/year" combined query, so the engine can filter and retrieve in sorted order in one pass |
| `movie_genres(genre_id, movie_id)` | **covering index** for "which movies have this genre" — genre_id first because filters always start from selected genre names |
| `movie_genres(movie_id, genre_id)` | covering index for joining back from a movie to its genres (e.g. when computing facet counts) |
| `genres(name)` (UNIQUE) | fast genre-name → id lookup, used by every genre filter |

**Why this matters at 5,000+ rows:** without `idx_mg_genre_movie`, a
genre filter is a full scan of `movie_genres` (which is *larger* than
`movies` itself, since it's one row per movie-genre pair — expect
10,000–15,000+ rows even at 5,000 movies). The composite/covering indexes
mean SQLite (or Postgres/MySQL) can answer "which movie IDs have genre X"
directly from the index B-tree, without ever touching the underlying
table rows (`SEARCH ... USING COVERING INDEX` in `EXPLAIN QUERY PLAN`).

Verified in this project — `chatbot.py explain ...` / `--demo` prints the
real query plan for each scenario, and none of them show a bare `SCAN m`
(full table scan) on `movies`. Example, for
`genre=Sci-Fi lang=English sort=rating:desc`:

```
CO-ROUTINE genre_matched
SEARCH g USING COVERING INDEX sqlite_autoindex_genres_1 (name=?)
SEARCH mg USING COVERING INDEX idx_mg_genre_movie (genre_id=?)
SCAN gm
SEARCH m USING INTEGER PRIMARY KEY (rowid=?)
USE TEMP B-TREE FOR ORDER BY
```

Every `m` (movies) access is a `SEARCH ... USING INTEGER PRIMARY KEY`
(indexed row lookup by id), never an unindexed scan.

## 3. Multi-select filtering semantics

Two independent knobs:

- **Across filter types** (genre vs. language): always `AND` — a movie
  must match the language filter *and* the genre filter.
- **Within a filter type** (multiple selected genres): configurable via
  `mode`:
  - `any` (default) — movie has **at least one** of the selected genres
    (`OR` semantics — "Action or Comedy"). Implemented as
    `SELECT DISTINCT movie_id ... WHERE genre_id IN (...)`.
  - `all` — movie has **every** selected genre (`AND` semantics —
    "Action and Comedy"). Implemented as
    `GROUP BY movie_id HAVING COUNT(DISTINCT genre_id) = <number selected>`.

Both are expressed as a `WITH genre_matched AS (...)` CTE that is joined
into the main query, so the same index (`idx_mg_genre_movie`) serves both
modes — only the aggregation on top changes.

## 4. Pagination and sorting

- All queries append a **stable sort**: the user's chosen column, then
  `m.id` as a tie-breaker. Without this, rows with equal rating/year could
  shuffle between pages as data changes.
- `LIMIT`/`OFFSET` is used for pagination, with `page_size` capped at 100
  server-side (never trust an unbounded client-supplied page size).
- **Total count** is computed with a second query so the client can render
  "1,204 results, page 3 of 121" — this reuses the *same* filter clauses/CTE,
  so it benefits from the same indexes.

### Trade-off: OFFSET pagination vs. keyset pagination
`LIMIT/OFFSET` is simple and lets users jump to an arbitrary page number,
which product/UX usually wants for a filter grid. Its downside: at very
large offsets (e.g. page 5,000 of a 500,000-row catalog), the database
still has to walk past all the skipped rows before it can apply the limit,
so latency grows with the page number.

At the 5,000–50,000 row scale this demo targets, that cost is negligible
(sub-millisecond in testing here). If the catalog were to grow into the
millions and deep pages were common, the fix is **keyset (cursor)
pagination**: instead of `OFFSET`, carry the last row's sort key
(`(rating, id)` for example) and query `WHERE (rating, id) < (last_rating,
last_id) ORDER BY rating DESC, id DESC LIMIT n`. That's O(page size)
regardless of how deep you are, at the cost of losing "jump to page N"
navigation (you can only go next/previous from a cursor). This project
uses OFFSET for UX simplicity and documents the upgrade path here rather
than over-engineering for a scale the target catalog size doesn't need.

## 5. Dynamic filter (facet) counts

The filter sidebar needs "Action (581), Comedy (588), ..." style counts
that reflect the *other* currently-applied filters (standard faceted
search UX, e.g. Amazon/Netflix filter panels).

**Naive approach (avoided):** loop over every genre and issue one
`COUNT(*)` query per genre (and per language). That's `O(number of
distinct genres + languages)` round trips per page load — for 18 genres
and 10 languages that's 28 queries just for facets, before the movie list
itself.

**Approach used here:** exactly **2 queries total**, regardless of how
many genre/language values exist:

```sql
-- genre counts, respecting the current LANGUAGE filter
SELECT g.name, COUNT(DISTINCT mg.movie_id)
FROM movie_genres mg JOIN genres g ON g.id = mg.genre_id
JOIN movies m ON m.id = mg.movie_id
WHERE m.language IN (...)          -- only if a language filter is active
GROUP BY g.name;

-- language counts, respecting the current GENRE filter
WITH genre_matched AS (...)
SELECT m.language, COUNT(*)
FROM movies m JOIN genre_matched gm ON gm.movie_id = m.id
GROUP BY m.language;
```

Each facet's own filter is intentionally **excluded** from its own count
query (so selecting "Action" doesn't zero out every other genre's count —
you still want to show "Comedy (312)" as an available *next* choice), but
**included** in the other facet's count query. This is the standard
faceted-search pattern.

## 6. Preventing full-table scans — summary of guardrails

1. Every `WHERE`, `JOIN`, and `ORDER BY` column has a supporting (often
   composite/covering) index — see section 2.
2. All filter values are passed as **bound parameters**, never
   string-concatenated into SQL. Besides preventing SQL injection, this
   lets the database's query planner cache and reuse execution plans
   instead of re-planning from scratch for every distinct filter
   combination.
3. `page_size` is server-side capped (100) so a client can't force the
   database to materialize an unbounded result set.
4. `ANALYZE` is run after seeding so SQLite's planner has accurate
   selectivity statistics — without this, the planner can guess wrong and
   fall back to a table scan even when a good index exists. (Postgres:
   `ANALYZE` / autovacuum; MySQL: `ANALYZE TABLE`.)
5. Facet counts are computed with aggregate `GROUP BY` queries (2 total),
   not one query per possible filter value.

## 7. Flexibility vs. scalability trade-offs (recap)

| Decision | Flexibility gained | Scalability cost | Verdict |
|---|---|---|---|
| Many-to-many `movie_genres` table | Movies can have any number of genres; easy to add/rename genres | One extra `JOIN` per genre-filtered query vs. a flat column | Worth it — the alternative (string matching) doesn't scale at all |
| `OFFSET` pagination | Arbitrary "jump to page N" navigation | O(offset) cost on very deep pages at very large scale | Fine at 5k–50k rows; documented keyset-pagination upgrade path for larger scale |
| `mode=any` vs `mode=all` for multi-genre | Users can choose broad ("any") or narrow ("all") multi-genre search | `all` mode requires a `GROUP BY ... HAVING COUNT(...)` instead of a plain `IN`, slightly more work per query | Both reuse the same index, so the extra cost is small and the UX flexibility is worth it |
| 2-query facet counts (vs. per-value queries) | Same UX (per-genre/per-language counts) | Requires a small amount of extra query-building logic vs. naive looping | Clear win — turns O(N) round trips into O(1) |
| Composite indexes (`language, rating`) tailored to common filter+sort combos | Fast for the *expected* common queries | Extra write cost per insert/update, extra storage; indexes not tailored to *every* possible column combo stay unindexed | Reasonable — index the query patterns you actually expect (filter by language, sort by rating/year), not every permutation |
