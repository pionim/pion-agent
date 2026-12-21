import asyncio

from pion_agent.kanban import worker


def register(commands) -> None:
    parser = commands.add_parser("kanban-worker")
    parser.add_argument("--board", required=True)
    parser.add_argument("--task", type=int, required=True)
    parser.add_argument("--run", type=int, required=True)
    commands.metavar = "{" + ",".join(
        name for name in commands.choices if name not in {"selfcheck", "kanban-worker"}
    ) + "}"


def run(args, home) -> int:
    return asyncio.run(worker.run(home, args.board, args.task, args.run))
