"""Optional module-plugin discovery."""
from __future__ import annotations

from importlib.metadata import entry_points

from zju_cli.shared.errors import ConfigError


PLUGIN_ENTRY_POINT = "zju_cli.plugins"


def discover_plugins():
    """Load installed module plugins in stable name order."""
    discovered = entry_points()
    if hasattr(discovered, "select"):
        selected = discovered.select(group=PLUGIN_ENTRY_POINT)
    else:
        selected = discovered.get(PLUGIN_ENTRY_POINT, ())
    plugins = []
    seen = set()
    for entry_point in selected:
        try:
            plugin = entry_point.load()
        except Exception as exc:
            raise ConfigError(
                f"Cannot load plugin {entry_point.name}"
            ) from exc
        name = getattr(plugin, "name", None)
        if (
            not isinstance(name, str)
            or not name
            or name in seen
            or not callable(getattr(plugin, "create_module", None))
            or not callable(getattr(plugin, "register_cli", None))
            or not callable(getattr(plugin, "handle_cli", None))
        ):
            raise ConfigError(
                f"Plugin {entry_point.name} has an invalid interface"
            )
        seen.add(name)
        plugins.append(plugin)
    return sorted(plugins, key=lambda plugin: plugin.name)
