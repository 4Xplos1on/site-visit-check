# evidence

`partners-live.json`: the live engine's own status page (`GET /api/partners`), saved raw with the time it was read and the engine's commit. It covers the engine only, not the speech relay. `demonstrated_live` turns true only after a successful call to that partner since the engine's last start (Gemini: from its credentials).

One string is edited in the shipped copy: the ClickHouse table name in the role text used the project's old working name and reads `<visit>_corrections` here. Everything else is the engine's response as served. The status page also lists ClickHouse, which stores corrections; we do not count it as a partner technology.
