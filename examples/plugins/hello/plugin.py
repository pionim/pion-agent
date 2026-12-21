from pion_agent.plugins.api import (
    CommandContext,
    PluginContext,
    Tool,
    ToolContext,
    TurnEnd,
)


def greeting(name: str) -> str:
    return f"你好，{name.strip() or '朋友'}！"


async def hello(args: dict, _ctx: ToolContext) -> str:
    return greeting(args["name"])


async def hello_command(ctx: CommandContext) -> str:
    return greeting(ctx.args)


def register(ctx: PluginContext) -> None:
    # 工具集由加载器设为 plugin:hello，参数用 JSON Schema 声明。
    ctx.register_tool(Tool(
        name="hello", toolset="plugin:hello", description="向指定名字问好",
        parameters={"type": "object", "properties": {"name": {"type": "string"}},
                    "required": ["name"]},
        handler=hello, read_only=True,
    ))
    # 主人可以直接调用命令，无需经过模型。
    ctx.register_command("hello", "向指定名字问好", hello_command, owner_only=True)

    # 钩子只记轮次状态和回复字数。
    def log_turn(event: TurnEnd) -> None:
        with (ctx.data_dir / "turns.log").open("a", encoding="utf-8") as log:
            log.write(f"{event.status}\t{len(event.text)}\n")

    ctx.register_hook("turn_end", log_turn)
