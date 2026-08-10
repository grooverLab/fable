"""Shared primitives for fable/api/* feature modules.

serve.py owns the route table and imports feature modules from here (never
the reverse — fable/api/* must not import fable.serve, or the dependency
would cycle). Anything more than one extracted feature needs in common
belongs in this module, not copied into each one.

`_rows` moved here from fable/serve.py verbatim (same name, same body) —
at extraction time it was used by ten call sites: api_thread and
api_timeline (fable/api/recall.py) plus api_cards, api_cards_health,
api_costs, api_dashboard, api_generations, api_logs, api_projects and
api_threads, all still in serve.py. serve.py imports it back from here so
every call site keeps behaving identically.
"""


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]
