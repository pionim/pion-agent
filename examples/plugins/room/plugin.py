from pion_agent.plugins.api import PluginContext

from .room import RoomChannel


def register(ctx: PluginContext) -> None:
    def factory(home, config, secrets):
        token = ctx.secrets.get("ROOM_TOKEN")
        if ctx.config.get("enabled", False) is True and token:
            return RoomChannel(ctx.config.get("port", 8765), token)
        return None

    ctx.register_channel("room", factory)
