import sys

from .dependency_graph import main as graph_example


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--from-db" in argv:
        from .culprit_rank import _db_main

        return _db_main(argv)
    if "--write-example" in argv:
        from .culprit_rank import main as ranking_example

        return ranking_example(argv)
    if "--selftest" in argv:
        # Offline checks for the whole RCA lane: the static graph, the span
        # adapter, the trace source, and the culprit ranker.
        graph_example(argv)
        from .culprit_rank import _selftest as culprit_selftest
        from .trace_source import _selftest as trace_source_selftest
        from .traces import _selftest as traces_selftest

        traces_selftest()
        trace_source_selftest()
        culprit_selftest()
        return 0
    graph_example(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
