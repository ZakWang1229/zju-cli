import unittest
from unittest.mock import patch

from zju_cli.frontend import cli
from zju_cli.shared import plugins


class EmptyEntryPoints:
    def select(self, **kwargs):
        return ()


class OptionalPluginTests(unittest.TestCase):
    def test_discovery_allows_no_installed_plugins(self):
        with patch.object(
            plugins,
            "entry_points",
            return_value=EmptyEntryPoints(),
        ):
            self.assertEqual(plugins.discover_plugins(), [])

    def test_public_cli_parses_without_plugins(self):
        with patch.object(cli, "discover_plugins", return_value=[]):
            args = cli.parser().parse_args(["todos"])
        self.assertEqual(args.command, "todos")


if __name__ == "__main__":
    unittest.main()
