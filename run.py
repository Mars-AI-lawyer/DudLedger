import sys


def main():
    if sys.argv[1:2] == ["--agent-task"]:
        from ledger_viewer.agent_tasks import main as task_main
        return task_main(sys.argv[2:])
    if sys.argv[1:2] == ["--agent-query"]:
        from ledger_viewer.agent_query import main as query_main
        return query_main(sys.argv[2:])
    if sys.argv[1:2] == ["--agent-import"]:
        from ledger_viewer.agent_import import main as agent_main
        return agent_main(sys.argv[2:])
    from ledger_viewer.ui import main as ui_main
    ui_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
