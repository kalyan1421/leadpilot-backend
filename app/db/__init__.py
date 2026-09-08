"""Database-layer helpers that sit beside `app.database` (engine, Base, hooks).

Kept as a separate package so `app.database` — which every model imports for
`Base` — stays free of anything that would need to import models back.
"""
