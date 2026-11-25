# Contributing

Bug reports and patches are welcome. For anything larger than a fix, open an issue first so we can agree on the shape before you write it.

- Run `make test` before sending a change. A change in behaviour comes with a test, and the two-sided tests in `tests/test_sync.py` and `tests/test_node.py` are the place for anything that touches what is sent or kept.
- backupper has no dependencies beyond the Python standard library and the three programs it runs. Please keep it that way.
- A new service type belongs in `backupper/services.py` and is a few lines: where that application keeps its data. If it needs more than directories, volumes and databases, say so in the issue.
- Write messages for the person reading the log at three in the morning: what failed, and on which service.

Security problems: see [SECURITY.md](SECURITY.md).
