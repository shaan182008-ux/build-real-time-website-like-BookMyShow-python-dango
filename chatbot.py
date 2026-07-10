#!/usr/bin/env python3
"""
chatbot.py — Scalable Genre & Language Movie Filtering with Query Optimization
================================================================================

A self-contained demo/service that answers natural, chat-style filter
requests against a movie catalog of 5,000+ entries, entirely with
server-side (SQL) filtering, pagination, sorting, and dynamic facet
(filter) counts.

Run it:
    python3 chatbot.py                     # seeds DB (if needed) + interactive chatbot
    python3 chatbot.py --demo              # runs a scripted demo with EXPLAIN QUERY PLAN output
    python3 chatbot.py --reseed --count 8000

Interactive command examples (typed at the "you>" prompt):
    genre=Action,Comedy lang=English sort=rating:desc page=1 size=10
    genre=Drama mode=all lang=English,French sort=year:desc
    counts genre=Action lang=English      -> shows facet counts for current filters
    help
    quit

Design summary (see README.md for the full write-up):
  * Movies <-> Genres is many-to-many, modeled with a junction table
    (movie_genres) so a movie can carry several genres without denormalizing
    the movies table or doing string LIKE '%Action%' scans.
  * Every column used in a WHERE, JOIN, or ORDER BY has a supporting index:
      - movies(language)
      - movies(release_year), movies(rating), movies(title)  (sort columns)
      - movie_genres(genre_id, movie_id)  (covering index for genre filter + join)
      - movie_genres(movie_id)            (covering index for join back to movies)
      - genres(name) UNIQUE
  * All filter values are bound as SQL parameters (never string-interpolated)
    to avoid injection AND to let SQLite reuse cached query plans.
  * Pagination uses LIMIT/OFFSET for simplicity here, with a documented
    keyset-pagination upgrade path in the README for very deep pages at
    scale (offset pagination degrades past ~50k+ rows skipped).
  * Dynamic filter counts are computed with a single GROUP BY query per
    facet (not one query per genre), so the facet panel cost stays
    O(distinct genres) instead of O(genres) round trips.
"""

import argparse
import random
import sqlite3
import time
from contextlib import closing

DB_PATH = "movies.db"

GENRES = [
    "Action", "Comedy", "Drama", "Horror", "Sci-Fi", "Romance",
    "Thriller", "Documentary", "Animation", "Fantasy", "Mystery",
    "Crime", "Adventure", "Family", "Musical", "War", "Western", "Biography",
]

LANGUAGES = [
    "English", "Spanish", "French", "Hindi", "Japanese", "Korean",
    "German", "Italian", "Mandarin", "Portuguese",
]

SORT_COLUMNS = {
    "title": "m.title",
    "year": "m.release_year",
    "rating": "m.rating",
}

# --------------------------------------------------------------------------
# Schema + indexing
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS genres (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS movies (
    id           INTEGER PRIMARY KEY,
    title        TEXT NOT NULL,
    language     TEXT NOT NULL,
    release_year INTEGER NOT NULL,
    rating       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS movie_genres (
    movie_id INTEGER NOT NULL REFERENCES movies(id),
    genre_id INTEGER NOT NULL REFERENCES genres(id),
    PRIMARY KEY (movie_id, genre_id)
);

-- Sort/filter columns on movies
CREATE INDEX IF NOT EXISTS idx_movies_language     ON movies(language);
CREATE INDEX IF NOT EXISTS idx_movies_release_year ON movies(release_year);
CREATE INDEX IF NOT EXISTS idx_movies_rating        ON movies(rating);
CREATE INDEX IF NOT EXISTS idx_movies_title         ON movies(title);

-- Composite index: lets SQLite filter by language AND sort by rating/year
-- without a separate sort step for the most common combined query shape.
CREATE INDEX IF NOT EXISTS idx_movies_lang_rating   ON movies(language, rating);
CREATE INDEX IF NOT EXISTS idx_movies_lang_year     ON movies(language, release_year);

-- Covering indexes for the many-to-many genre filter. genre_id first because
-- we always filter FROM the genre side ("give me movies in these genres"),
-- and this index alone can satisfy that lookup without touching the table.
CREATE INDEX IF NOT EXISTS idx_mg_genre_movie ON movie_genres(genre_id, movie_id);
CREATE INDEX IF NOT EXISTS idx_mg_movie_genre ON movie_genres(movie_id, genre_id);
"""


def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def is_seeded(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS c FROM movies").fetchone()
    return row["c"] > 0


# --------------------------------------------------------------------------
# Synthetic data generation (5,000+ movies, multi-genre)
# --------------------------------------------------------------------------

ADJECTIVES = ["Lost", "Broken", "Silent", "Final", "Hidden", "Golden", "Dark",
              "Crimson", "Distant", "Last", "Endless", "Forgotten", "Wild",
              "Secret", "Frozen", "Burning", "Quiet", "Rising"]
NOUNS = ["Horizon", "Shadow", "Journey", "Kingdom", "Legacy", "Echo", "Storm",
         "City", "River", "Empire", "Dream", "Memory", "Signal", "Garden",
         "Voyage", "Flame", "Harbor", "Circuit"]


def seed_data(conn: sqlite3.Connection, count: int = 5200, seed: int = 42) -> None:
    rng = random.Random(seed)

    conn.execute("DELETE FROM movie_genres")
    conn.execute("DELETE FROM movies")
    conn.execute("DELETE FROM genres")
    conn.commit()

    genre_ids = {}
    with closing(conn.cursor()) as cur:
        for g in GENRES:
            cur.execute("INSERT INTO genres(name) VALUES (?)", (g,))
            genre_ids[g] = cur.lastrowid
        conn.commit()

        movie_rows = []
        for i in range(count):
            title = f"{rng.choice(ADJECTIVES)} {rng.choice(NOUNS)} {i}"
            language = rng.choice(LANGUAGES)
            year = rng.randint(1960, 2026)
            rating = round(rng.uniform(1.0, 10.0), 1)
            movie_rows.append((title, language, year, rating))

        cur.executemany(
            "INSERT INTO movies(title, language, release_year, rating) VALUES (?, ?, ?, ?)",
            movie_rows,
        )
        conn.commit()

        first_id = cur.execute("SELECT MIN(id) AS m FROM movies").fetchone()["m"]
        mg_rows = []
        for offset in range(count):
            movie_id = first_id + offset
            k = rng.randint(1, 3)  # each movie has 1-3 genres
            for g in rng.sample(GENRES, k):
                mg_rows.append((movie_id, genre_ids[g]))
        cur.executemany(
            "INSERT OR IGNORE INTO movie_genres(movie_id, genre_id) VALUES (?, ?)",
            mg_rows,
        )
        conn.commit()

    conn.execute("ANALYZE")  # refresh SQLite's query planner statistics
    conn.commit()


# --------------------------------------------------------------------------
# Filter service — this is the reusable "server-side" query layer
# --------------------------------------------------------------------------

class MovieCatalog:
    """Server-side filtering/pagination/sorting/facet-count service.

    All public methods build parameterized SQL (never string-formatted
    values) and rely on the indexes created in SCHEMA.
    """

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # -- internal helpers ---------------------------------------------

    @staticmethod
    def _sort_clause(sort_by: str, sort_order: str) -> str:
        col = SORT_COLUMNS.get(sort_by, SORT_COLUMNS["title"])
        order = "DESC" if str(sort_order).lower().startswith("d") else "ASC"
        # tie-break on primary key so pagination is stable across pages
        return f"ORDER BY {col} {order}, m.id ASC"

    def _genre_filtered_movie_ids_cte(self, genres, mode: str):
        """Returns (cte_sql, params) restricting to movies matching the
        selected genres. mode='any' -> movie has at least one selected
        genre (OR). mode='all' -> movie has every selected genre (AND).
        Uses the covering idx_mg_genre_movie index.
        """
        if not genres:
            return "", []

        placeholders = ",".join("?" for _ in genres)
        if mode == "all":
            cte = f"""
            genre_matched AS (
                SELECT movie_id
                FROM movie_genres mg
                JOIN genres g ON g.id = mg.genre_id
                WHERE g.name IN ({placeholders})
                GROUP BY movie_id
                HAVING COUNT(DISTINCT g.id) = ?
            )
            """
            params = list(genres) + [len(genres)]
        else:  # 'any'
            cte = f"""
            genre_matched AS (
                SELECT DISTINCT movie_id
                FROM movie_genres mg
                JOIN genres g ON g.id = mg.genre_id
                WHERE g.name IN ({placeholders})
            )
            """
            params = list(genres)
        return cte, params

    def _build_where(self, languages):
        clauses = []
        params = []
        if languages:
            placeholders = ",".join("?" for _ in languages)
            clauses.append(f"m.language IN ({placeholders})")
            params.extend(languages)
        return clauses, params

    # -- public API ------------------------------------------------------

    def list_movies(self, genres=None, languages=None, genre_mode="any",
                     sort_by="title", sort_order="asc", page=1, page_size=20):
        """Return (rows, total_count) for the given filter/sort/page combo.

        Server-side pagination: only `page_size` rows are ever pulled back
        from SQLite; the total_count is a second cheap COUNT(*) query that
        reuses the same indexes/plan shape.
        """
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))  # cap page size
        offset = (page - 1) * page_size

        cte_sql, cte_params = self._genre_filtered_movie_ids_cte(genres, genre_mode)
        where_clauses, where_params = self._build_where(languages)

        with_clause = f"WITH {cte_sql}" if cte_sql else ""
        join_clause = "JOIN genre_matched gm ON gm.movie_id = m.id" if cte_sql else ""
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        count_sql = f"""
            {with_clause}
            SELECT COUNT(*) AS c
            FROM movies m
            {join_clause}
            {where_sql}
        """
        total = self.conn.execute(count_sql, cte_params + where_params).fetchone()["c"]

        data_sql = f"""
            {with_clause}
            SELECT DISTINCT m.id, m.title, m.language, m.release_year, m.rating
            FROM movies m
            {join_clause}
            {where_sql}
            {self._sort_clause(sort_by, sort_order)}
            LIMIT ? OFFSET ?
        """
        rows = self.conn.execute(
            data_sql, cte_params + where_params + [page_size, offset]
        ).fetchall()

        return rows, total

    def filter_counts(self, genres=None, languages=None, genre_mode="any"):
        """Dynamic facet counts: for the CURRENTLY applied filters, return
        how many movies would match each genre and each language if that
        facet's own filter were relaxed (standard "faceted search" UX,
        like Amazon/Netflix filter sidebars).

        Cost: 2 GROUP BY queries total, regardless of how many genres or
        languages exist — NOT one query per facet value.
        """
        # Genre counts: apply the LANGUAGE filter (if any) but not the
        # genre filter itself, so users can see "+3 more" style counts.
        where_clauses, where_params = self._build_where(languages)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        genre_count_sql = f"""
            SELECT g.name AS genre, COUNT(DISTINCT mg.movie_id) AS count
            FROM movie_genres mg
            JOIN genres g ON g.id = mg.genre_id
            JOIN movies m ON m.id = mg.movie_id
            {where_sql}
            GROUP BY g.name
            ORDER BY count DESC
        """
        genre_counts = {
            r["genre"]: r["count"]
            for r in self.conn.execute(genre_count_sql, where_params).fetchall()
        }

        # Language counts: apply the GENRE filter (if any) but not language.
        cte_sql, cte_params = self._genre_filtered_movie_ids_cte(genres, genre_mode)
        with_clause = f"WITH {cte_sql}" if cte_sql else ""
        join_clause = "JOIN genre_matched gm ON gm.movie_id = m.id" if cte_sql else ""
        lang_count_sql = f"""
            {with_clause}
            SELECT m.language AS language, COUNT(*) AS count
            FROM movies m
            {join_clause}
            GROUP BY m.language
            ORDER BY count DESC
        """
        language_counts = {
            r["language"]: r["count"]
            for r in self.conn.execute(lang_count_sql, cte_params).fetchall()
        }

        return {"genres": genre_counts, "languages": language_counts}

    def explain(self, genres=None, languages=None, genre_mode="any",
                sort_by="title", sort_order="asc", page=1, page_size=20):
        """Return SQLite's EXPLAIN QUERY PLAN for the list_movies query, to
        verify indexes are actually used (no SCAN on the full movies table).
        """
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 100))
        offset = (page - 1) * page_size

        cte_sql, cte_params = self._genre_filtered_movie_ids_cte(genres, genre_mode)
        where_clauses, where_params = self._build_where(languages)
        with_clause = f"WITH {cte_sql}" if cte_sql else ""
        join_clause = "JOIN genre_matched gm ON gm.movie_id = m.id" if cte_sql else ""
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        data_sql = f"""
            {with_clause}
            SELECT DISTINCT m.id, m.title, m.language, m.release_year, m.rating
            FROM movies m
            {join_clause}
            {where_sql}
            {self._sort_clause(sort_by, sort_order)}
            LIMIT ? OFFSET ?
        """
        params = cte_params + where_params + [page_size, offset]
        plan = self.conn.execute("EXPLAIN QUERY PLAN " + data_sql, params).fetchall()
        return data_sql, [dict(r) for r in plan]


# --------------------------------------------------------------------------
# Tiny command parser + chatbot loop
# --------------------------------------------------------------------------

HELP_TEXT = """
Commands:
  genre=Action,Comedy   comma-separated genre names to filter on
  mode=any|all          'any' = movie has at least one selected genre (default)
                         'all' = movie has every selected genre
  lang=English,French   comma-separated languages to filter on
  sort=rating:desc      sort by title|year|rating, then :asc or :desc
  page=2 size=10        pagination controls (size capped at 100)
  counts ...            show dynamic filter/facet counts instead of a movie list
  explain ...           show the EXPLAIN QUERY PLAN for a filter combo
  help                  show this message
  quit / exit           leave the chatbot

Example:
  you> genre=Action,Sci-Fi lang=English sort=rating:desc page=1 size=5
"""


def parse_command(text: str) -> dict:
    tokens = text.strip().split()
    parsed = {
        "action": "list",
        "genres": [],
        "languages": [],
        "mode": "any",
        "sort_by": "title",
        "sort_order": "asc",
        "page": 1,
        "size": 10,
    }
    if not tokens:
        return parsed

    if tokens[0].lower() in ("counts", "explain"):
        parsed["action"] = tokens[0].lower()
        tokens = tokens[1:]

    for tok in tokens:
        if "=" not in tok:
            continue
        key, val = tok.split("=", 1)
        key = key.lower()
        if key == "genre":
            parsed["genres"] = [g.strip() for g in val.split(",") if g.strip()]
        elif key == "lang":
            parsed["languages"] = [l.strip() for l in val.split(",") if l.strip()]
        elif key == "mode":
            parsed["mode"] = "all" if val.lower().startswith("a") else "any"
        elif key == "sort":
            if ":" in val:
                sb, so = val.split(":", 1)
            else:
                sb, so = val, "asc"
            parsed["sort_by"] = sb
            parsed["sort_order"] = so
        elif key == "page":
            parsed["page"] = int(val)
        elif key == "size":
            parsed["size"] = int(val)
    return parsed


def print_movies(rows, total, page, page_size):
    print(f"\n{total} movie(s) matched. Showing page {page} "
          f"({len(rows)} of {page_size} slots):")
    for r in rows:
        print(f"  #{r['id']:>5}  {r['title']:<28} "
              f"{r['language']:<10} {r['release_year']}  ★{r['rating']}")
    if not rows:
        print("  (no results on this page)")


def print_counts(counts):
    print("\nGenre counts (with current language filter applied):")
    for name, c in counts["genres"].items():
        print(f"  {name:<14} {c}")
    print("\nLanguage counts (with current genre filter applied):")
    for name, c in counts["languages"].items():
        print(f"  {name:<12} {c}")


def run_chatbot(catalog: MovieCatalog):
    print("Movie Filter Chatbot — type 'help' for commands, 'quit' to exit.")
    print(HELP_TEXT)
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nbye!")
            break
        if not text:
            continue
        if text.lower() in ("quit", "exit"):
            print("bye!")
            break
        if text.lower() == "help":
            print(HELP_TEXT)
            continue

        cmd = parse_command(text)
        t0 = time.perf_counter()
        if cmd["action"] == "counts":
            counts = catalog.filter_counts(cmd["genres"], cmd["languages"], cmd["mode"])
            print_counts(counts)
        elif cmd["action"] == "explain":
            sql, plan = catalog.explain(
                cmd["genres"], cmd["languages"], cmd["mode"],
                cmd["sort_by"], cmd["sort_order"], cmd["page"], cmd["size"],
            )
            print("\nQuery plan:")
            for step in plan:
                print(f"  {step['detail']}")
        else:
            rows, total = catalog.list_movies(
                cmd["genres"], cmd["languages"], cmd["mode"],
                cmd["sort_by"], cmd["sort_order"], cmd["page"], cmd["size"],
            )
            print_movies(rows, total, cmd["page"], cmd["size"])
        dt = (time.perf_counter() - t0) * 1000
        print(f"[{dt:.2f} ms]")


# --------------------------------------------------------------------------
# Demo mode: proves the query plans avoid full table scans at 5k+ rows
# --------------------------------------------------------------------------

def run_demo(catalog: MovieCatalog):
    scenarios = [
        {"genres": ["Action"], "languages": ["English"],
         "sort_by": "rating", "sort_order": "desc", "page": 1, "size": 5},
        {"genres": ["Comedy", "Drama"], "languages": [], "mode": "any",
         "sort_by": "year", "sort_order": "desc", "page": 3, "size": 10},
        {"genres": ["Sci-Fi", "Thriller"], "languages": ["English", "Japanese"],
         "mode": "all", "sort_by": "rating", "sort_order": "asc", "page": 1, "size": 5},
    ]
    for i, sc in enumerate(scenarios, 1):
        print(f"\n=== Scenario {i}: {sc} ===")
        rows, total = catalog.list_movies(
            sc.get("genres"), sc.get("languages"), sc.get("mode", "any"),
            sc.get("sort_by", "title"), sc.get("sort_order", "asc"),
            sc.get("page", 1), sc.get("size", 20),
        )
        print_movies(rows, total, sc.get("page", 1), sc.get("size", 20))

        counts = catalog.filter_counts(sc.get("genres"), sc.get("languages"), sc.get("mode", "any"))
        print_counts(counts)

        sql, plan = catalog.explain(
            sc.get("genres"), sc.get("languages"), sc.get("mode", "any"),
            sc.get("sort_by", "title"), sc.get("sort_order", "asc"),
            sc.get("page", 1), sc.get("size", 20),
        )
        print("\nEXPLAIN QUERY PLAN:")
        for step in plan:
            print(f"  {step['detail']}")
        scan_full_table = any(
            "SCAN m" in step["detail"] and "USING" not in step["detail"]
            for step in plan
        )
        print(f"  -> full unindexed table scan on movies? {scan_full_table}")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DB_PATH, help="SQLite DB path")
    parser.add_argument("--reseed", action="store_true",
                         help="Force regenerating the sample catalog")
    parser.add_argument("--count", type=int, default=5200,
                         help="Number of movies to generate when seeding")
    parser.add_argument("--demo", action="store_true",
                         help="Run a scripted demo instead of the interactive chatbot")
    args = parser.parse_args()

    conn = get_connection(args.db)
    init_schema(conn)

    if args.reseed or not is_seeded(conn):
        print(f"Seeding {args.count} movies ...")
        seed_data(conn, count=args.count)
        print("Done.")

    catalog = MovieCatalog(conn)

    if args.demo:
        run_demo(catalog)
    else:
        run_chatbot(catalog)

    conn.close()


if __name__ == "__main__":
    main()
