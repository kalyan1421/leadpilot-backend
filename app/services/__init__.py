"""Service layer (architecture plan §4.2): business logic that used to live in
the routers. Routers validate, resolve `db` + the caller, make one service
call and return; services own queries, transactions and the response shape.
"""
