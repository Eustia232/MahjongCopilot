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

import sys


def main():
    """ Main entry point """
    # Lightweight native WebView2 shell child (spawned by ModernWebGUI).
    # Keep heavy imports inside the normal branch so the shell starts fast.
    if "--native-shell" in sys.argv:
        from gui.native_shell import run_native_shell
        idx = sys.argv.index("--native-shell")
        if idx + 1 >= len(sys.argv):
            raise SystemExit("usage: --native-shell <app-url>")
        raise SystemExit(run_native_shell(sys.argv[idx + 1]))

    from common import utils
    from common.single_instance import acquire_single_instance
    from common.log_helper import LogHelper
    from common.settings import Settings
    from common.session_manager import MultiSessionManager

    # The native shell keeps running in the system tray after its window is
    # closed.  Reuse that instance instead of starting a second copy that
    # shares profile directories and fails to bind the local MITM ports.
    if not acquire_single_instance(utils.app_root()):
        return

    LogHelper.config_logging()
    setting = Settings()
    # utils.set_dpi_awareness()
    utils.prevent_sleep()
    bot_manager = MultiSessionManager(setting)
    gui_settings = bot_manager.settings_proxy
    if "--legacy-tk" in sys.argv:
        from gui.main_gui import MainGUI
        gui = MainGUI(gui_settings, bot_manager)
    else:
        from gui.web_ui import ModernWebGUI
        gui = ModernWebGUI(gui_settings, bot_manager)
    gui.mainloop()

if __name__ == "__main__":
    main()
