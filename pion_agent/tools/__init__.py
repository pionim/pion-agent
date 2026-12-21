"""内置工具注册。"""

from pion_agent.tools.registry import ToolRegistry


def build_registry() -> ToolRegistry:
    # 终端和文件工具经审批模块引用网关，等运行时组装时再加载。
    from pion_agent.tools import (
        browser,
        clarify,
        code,
        cron,
        delegate,
        files,
        image,
        kanban,
        memory,
        messaging,
        session_search,
        skills,
        speech,
        terminal,
        todo,
        vision,
        web,
    )

    registry = ToolRegistry()
    for module in (terminal, files, web, todo, clarify, vision, messaging,
                   memory, skills, session_search, delegate, cron, image, speech, kanban):
        for tool in module.TOOLS:
            registry.register(tool)
    for tool in browser.TOOLS:
        registry.register(tool)
    registry.register(code.make_tool(registry))
    return registry
