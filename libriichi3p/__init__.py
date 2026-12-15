""" Import libriichi3p module """
import sys
import os
import platform
import importlib.util
from common.utils import sub_file

def load_module():
    version = sys.version_info[:2]
    python_version = ".".join(map(str, version))
    if not (3, 10) <= version <= (3, 12):
        raise ImportError(f"3P extension requires Python 3.10–3.12, running {python_version}")
    machine = platform.machine().lower()
    architectures = {"arm64": "aarch64", "aarch64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}
    if machine not in architectures:
        raise ImportError(f"Unsupported 3P extension architecture: {machine}")
    proc_str = architectures[machine]

    if platform.system() == "Windows":
        os_ext_str = "pc-windows-msvc.pyd"
    elif platform.system() == "Darwin":
        os_ext_str = "apple-darwin.so"
    elif platform.system() == "Linux":
        os_ext_str = "unknown-linux-gnu.so"
    else:
        raise EnvironmentError(f"Unsupported OS: {platform.system()}")

    # Adjust the path to the directory where the .pyd file is stored
    filename = f"libriichi3p-{python_version}-{proc_str}-{os_ext_str}"
    file_path = sub_file("libriichi3p", filename)
    if not os.path.exists(file_path):
        raise ImportError(f"Could not find file: {file_path}")
    
    # Attempt to load the .pyd file
    spec = importlib.util.spec_from_file_location("libriichi3p", file_path)
    if spec and spec.loader:
        try:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (ImportError, OSError) as exc:
            raise ImportError(f"Cannot load 3P extension {filename} for Python {python_version}: {exc}") from exc
        return module
    else:
        raise ImportError(f"Could not import: {file_path}")
    
libriichi3p = load_module()


# Public submodules used by the 3P model and BotMjai.
consts = libriichi3p.consts
mjai = libriichi3p.mjai
sys.modules[__name__ + ".consts"] = consts
