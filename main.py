""" Mahjong Copilot

Copyright (C) 2024 Latorc (Github page: https://github.com/latorc)

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""

import os
import sys


def _cli_value(argv, flag):
    """Return a CLI option value (``--flag value`` or ``--flag=value``)."""
    for index, item in enumerate(argv):
        if item == flag:
            if index + 1 >= len(argv) or str(argv[index + 1]).startswith("--"):
                raise SystemExit(f"usage: {flag} <value>")
            return argv[index + 1]
        if item.startswith(flag + "="):
            value = item.split("=", 1)[1]
            if value:
                return value
            raise SystemExit(f"usage: {flag} <value>")
    return None


def main():
    """ Main entry point """
    # Lightweight native WebView2 shell child (spawned by ModernWebGUI).
    # Keep heavy imports inside the normal branch so the shell starts fast.
    if "--native-shell" in sys.argv:
        instance = os.environ.get("MAHJONGCOPILOT_INSTANCE")
        if instance:
            from common import utils
            try:
                utils.configure_instance(instance)
            except ValueError:
                pass
        from gui.native_shell import run_native_shell
        idx = sys.argv.index("--native-shell")
        if idx + 1 >= len(sys.argv):
            raise SystemExit("usage: --native-shell <app-url>")
        raise SystemExit(run_native_shell(sys.argv[idx + 1]))

    from common import utils
    from common.log_helper import LogHelper
    from common.settings import Settings
    from bot_manager import BotManager

    instance = _cli_value(sys.argv, "--instance") or os.environ.get("MAHJONGCOPILOT_INSTANCE")
    if instance:
        try:
            utils.configure_instance(instance)
            utils.acquire_instance_lock()
        except (ValueError, utils.InstanceAlreadyRunning) as exc:
            print(f"[MahjongCopilot] {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        os.environ["MAHJONGCOPILOT_INSTANCE"] = utils.instance_name()
        print(f"[MahjongCopilot] 实例: {utils.instance_name()}  (数据目录: {utils.instance_root()})")

    LogHelper.config_logging()
    setting = Settings()
    # utils.set_dpi_awareness()
    utils.prevent_sleep()
    bot_manager = BotManager(setting)
    if "--legacy-tk" in sys.argv:
        from gui.main_gui import MainGUI
        gui = MainGUI(setting, bot_manager)
    else:
        from gui.web_ui import ModernWebGUI
        gui = ModernWebGUI(setting, bot_manager)
    gui.mainloop()

if __name__ == "__main__":
    main()
