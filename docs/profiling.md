# Profiling

`index` and `rebuild` take `--profile PATH`, which writes a standard
`cProfile` / `pstats` dump:

```bash
apple-mail-mcp rebuild --profile /tmp/rebuild.prof
python -m pstats /tmp/rebuild.prof     # then: sort tottime, stats 20
uvx snakeviz /tmp/rebuild.prof         # interactive
```

Normal builds parse in several processes; a profiled one uses a single process,
plus 5-10% overhead. Read it for *where* time goes, not for how long a build
takes.

Dumps contain function names, timings and file paths (including your username),
but no message content or addresses. In a bug report, prefer pasting the
`pstats` text over attaching the dump, and add mailbox size and machine specs.

To compare two revisions on identical generated data, use
[`benchmarks/synthetic.py`](../benchmarks/synthetic.py) instead.
