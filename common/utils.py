""" Common/utility methods
no logging in this file because logging might not have been initialized yet
"""

from enum import Enum, auto
import pathlib
import re
import socket
import sys
import ctypes
import time
import subprocess
import random
import string
from cryptography import x509
from cryptography.hazmat.backends import default_backend
import requests

from .lan_str import LanStr

# Constants
WEBSITE = "https://mjcopilot.com"

MAJSOUL_DOMAINS = [
    "maj-soul.com",     # China
    "majsoul.com",      # old?
    "mahjongsoul.com",  # Japan
    "yo-star.com"       # English
]

class Folder:
    """ Folder name consts"""
    MODEL = "models"
    BROWSER_DATA = "browser_data"
    RES = 'resources'
    LOG = 'log'
    MITM_CONF = 'mitm_config'
    PROXINJECT = 'proxinject'
    UPDATE = "update"
    TEMP = 'temp'
    CHROME_EXT = 'chrome_ext'


INSTANCES_DIR_NAME = "instances"
INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# Runtime data isolated per --instance profile.  Read-only assets (models,
# resources, liqi_proto, proxinject, chrome_ext, ...) stay shared in app_root.
INSTANCE_MUTABLE_FOLDERS = frozenset({
    Folder.BROWSER_DATA,
    Folder.LOG,
    Folder.MITM_CONF,
    Folder.TEMP,
    Folder.UPDATE,
})

_instance_name = None
_instance_root = None
_instance_lock_handle = None


class InstanceAlreadyRunning(RuntimeError):
    """Raised when another process already owns the selected instance profile."""


def app_root() -> pathlib.Path:
    """Return the immutable application root (exe dir when frozen, else cwd)."""
    try:
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        base_path = pathlib.Path(sys._MEIPASS).parent   # pylint: disable=W0212,E1101
    except Exception:  # pylint: disable=broad-except
        base_path = pathlib.Path('.')
    return base_path.resolve()


def configure_instance(name=None, *, instances_dir=None) -> pathlib.Path:
    """Activate an isolated multi-open profile, or restore legacy mode.

    ``name=None`` keeps the historical layout directly under :func:`app_root`.
    Named instances live under ``<app_root>/instances/<name>/`` (or
    ``instances_dir/<name>``) and own settings, browser data, logs, mitm config
    and temp files.  Shared assets keep resolving from the application root.
    """
    global _instance_name, _instance_root
    if name is None or str(name).strip() == "":
        release_instance_lock()
        _instance_name = None
        _instance_root = None
        return app_root()
    raw = str(name)
    if raw != raw.strip():
        raise ValueError(
            "实例名只能包含字母、数字、下划线和连字符，长度 1-32，且必须以字母或数字开头"
        )
    clean = raw
    if not INSTANCE_NAME_RE.match(clean):
        raise ValueError(
            "实例名只能包含字母、数字、下划线和连字符，长度 1-32，且必须以字母或数字开头"
        )
    base = pathlib.Path(instances_dir).resolve() if instances_dir else (app_root() / INSTANCES_DIR_NAME)
    root = (base / clean).resolve()
    root.mkdir(parents=True, exist_ok=True)
    _instance_name = clean
    _instance_root = root
    return root


def instance_name():
    """Return the active instance name, or None in legacy single-instance mode."""
    return _instance_name


def is_instance_mode() -> bool:
    return _instance_name is not None


def instance_root() -> pathlib.Path:
    """Return the active instance data root, or app_root in legacy mode."""
    return _instance_root if _instance_root is not None else app_root()


def instance_file(filename) -> pathlib.Path:
    """Resolve a file under the active instance root (absolute paths pass through)."""
    path = pathlib.Path(filename)
    if not path.is_absolute():
        path = instance_root() / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def release_instance_lock():
    """Release the current process's instance profile lock (if any)."""
    global _instance_lock_handle
    handle = _instance_lock_handle
    _instance_lock_handle = None
    if handle is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:  # pylint: disable=broad-except
        pass
    try:
        handle.close()
    except Exception:  # pylint: disable=broad-except
        pass


def acquire_instance_lock():
    """Prevent two processes from opening the same instance profile at once."""
    global _instance_lock_handle
    if not is_instance_mode():
        return None
    if _instance_lock_handle is not None:
        return _instance_lock_handle
    lock_path = instance_root() / ".instance.lock"
    handle = open(lock_path, "a+b")
    try:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise InstanceAlreadyRunning(
            f"实例 '{_instance_name}' 已在运行（配置目录：{instance_root()}）"
        ) from exc
    _instance_lock_handle = handle
    return handle


def reset_instance_context():
    """Test helper: release lock and return to legacy single-instance layout."""
    configure_instance(None)


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    """Return True when TCP ``host:port`` can be bound right now."""
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(preferred: int = 10999, host: str = "127.0.0.1",
                   attempts: int = 200, step: int = 2) -> int:
    """Find a free TCP port starting at *preferred* (odd offset stepping)."""
    start = max(1024, int(preferred))
    for index in range(max(1, int(attempts))):
        candidate = start + index * step
        if candidate > 65535:
            break
        if is_port_free(candidate, host):
            return candidate
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


class GameClientType(Enum):
    """ Game client type"""
    PLAYWRIGHT = auto()     # playwright browser
    PROXY = auto()          # other client through mitm proxy


class GameMode(Enum):
    """ Game Modes for bots/models"""
    MJ4P = "4P"
    MJ3P = "3P"


# for automation
GAME_MODES = ['4E', '4S', '3E', '3S']


class UiState(Enum):
    """ UI State for the game"""
    NOT_RUNNING = 0
    MAIN_MENU = 1
    IN_GAME = 10
    GAME_ENDING = 20


# === Exceptions ===    
class LocalModelException(Exception):
    """ Exception for model file error"""

class MITMException(Exception):
    """ Exception for MITM error"""

class MitmCertNotInstalled(Exception):
    """ mitm certificate not installed"""
    
class BotNotSupportingMode(Exception):
    """ Bot not supporting current mode"""
    def __init__(self, mode:GameMode):
        super().__init__(mode)


def error_to_str(error:Exception, lan:LanStr) -> str:
    """ Convert error to language specific string"""
    if isinstance(error, LocalModelException):
        return lan.LOCAL_MODEL_ERROR
    elif isinstance(error, MitmCertNotInstalled):
        return lan.MITM_CERT_NOT_INSTALLED + f"{error.args}"    
    elif isinstance(error, MITMException):
        return lan.MITM_SERVER_ERROR    
    elif isinstance(error, BotNotSupportingMode):
        return lan.MODEL_NOT_SUPPORT_MODE_ERROR + f' {error.args[0].value}'
    elif isinstance(error, requests.exceptions.ConnectionError):
        return lan.CONNECTION_ERROR + f': {error}'
    elif isinstance(error, requests.exceptions.ReadTimeout):
        return lan.CONNECTION_ERROR + f': {error}'
    else:
        return str(error)


def sub_folder(folder_name:str) -> pathlib.Path:
    """ return the subfolder Path, create it if not exists"""
    if is_instance_mode() and folder_name in INSTANCE_MUTABLE_FOLDERS:
        base_path = instance_root()
    else:
        base_path = app_root()

    subfolder = base_path / folder_name
    subfolder.mkdir(parents=True, exist_ok=True)
    return subfolder.resolve()


def sub_file(folder:str, file:str) -> str:
    """ return the file absolute path string, given folder and filename, create the folder if not exists"""
    subfolder = sub_folder(folder)
    file_str = str((subfolder / file).resolve())
    return file_str


def wait_for_file(file:str, timeout:int=5) -> bool:
    """ Wait for file creation (blocking until the file exists) for {timeout} seconds
    returns:
        bool: True if file exists within timeout, False otherwise
    """
    # keep checking if the file exists until timeout
    start_time = time.time()
    while not pathlib.Path(file).exists():
        if time.time() - start_time > timeout:
            return False
        time.sleep(0.5)
    return True


def sub_run_args() -> dict:
    """返回 subprocess.run 的跨平台通用参数。

    扩展点：仅在 Windows (win32) 下注入 STARTUPINFO/SW_HIDE 以隐藏控制台闪烁，
    macOS/Linux 下禁用 shell=True 防止列表参数被拆解。
    """
    args = {
        'capture_output': True,
        'text': True,
        'check': False,
    }
    if sys.platform == "win32":
        startup_cls = getattr(subprocess, "STARTUPINFO", None)
        if startup_cls is not None:
            startup_info = startup_cls()
            startup_info.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            startup_info.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            args['startupinfo'] = startup_info
        args['shell'] = True
    else:
        args['shell'] = False
    return args


def get_cert_serial_number(cert_file:str) ->str:
    """Extract the serial number as a hexadecimal string from a certificate."""
    with open(cert_file, 'rb') as file:
        cert_data = file.read()
    cert = x509.load_pem_x509_certificate(cert_data, default_backend())
    # Convert serial number to hex, remove leading zeroes for consistent comparison
    hex_serial = format(cert.serial_number, 'X').lstrip("0")
    return hex_serial


def is_certificate_installed(cert_file:str) -> tuple[bool, str]:
    """跨平台检查指定根证书是否已安装到系统信任库。

    Returns:
        (bool, str): 在 win32/darwin/linux 三端统一返回二元组 (是否已安装, 命令输出或说明)，
        避免非 Windows 平台触发 AttributeError 或解包 TypeError。
    """
    try:
        serial_number = get_cert_serial_number(cert_file)

        if sys.platform == "win32":
            # Windows：通过 certutil 按序列号查询 Root 证书库
            cmd = ['certutil', '-store', 'Root', serial_number]
            store_found_phrase = serial_number
        elif sys.platform == "darwin":
            # macOS：通过 security 查询系统钥匙串
            cmd = ['security', 'find-certificate', '-c', serial_number, '/Library/Keychains/System.keychain']
            store_found_phrase = 'attributes:'
        else:
            # Linux 及其他类 Unix 平台：系统证书库路径因发行版而异，统一返回 (False, 提示信息)
            return False, f"Certificate store check is not automated on platform: {sys.platform}"

        args = sub_run_args()
        result = subprocess.run(cmd, **args)    #pylint:disable=subprocess-run-check
        output_text = (result.stdout or "") + (result.stderr or "")
        if result.returncode == 0:
            if store_found_phrase in output_text or store_found_phrase.lower() in output_text.lower():
                return True, output_text
        return False, output_text
    except subprocess.SubprocessError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)
    

def install_root_cert(cert_file:str):
    """ Install Root certificate onto the system
    params:
        cert_file(str): certificate file to be installed
    Returns:
        (bool, str): True if the certificate is installed successfully, str is the stdout
    """
    # Install cert. If the cert exists, system will skip installation
    if sys.platform == "win32":
        print(f'"{cert_file}"')
        full_command = ["certutil","-addstore","Root",cert_file]
        # full_command = [
        #     'powershell', '-Command', 
        #     f"Start-Process 'certutil' -ArgumentList '-addstore', 'Root', '{cert_file}' -Wait -Verb 'RunAs';"
        #     f"exit $LASTEXITCODE"
        # ]
        p=subprocess.run(full_command, **sub_run_args())
        stdout, stderr = p.stdout, p.stderr        
    elif sys.platform == "darwin":
        # TODO Test on MAC system
        cmd = ['sudo', 'security', 'add-trusted-cert', '-d', '-r', 'trustRoot', '-k', '/Library/Keychains/System.keychain', cert_file]
        p = subprocess.run(cmd, capture_output=True, text=True, check=False)
        stdout, stderr = p.stdout, p.stderr
    else:
        print("Unknown Platform. Please manually install MITM certificate:", cert_file)
        return False, ""
    
    # Check if successful
    text = f"{stdout}\n{stderr}"
    if p.returncode == 0:  # success     
        return True, text
    else:   # error        
        return False, text

    
def list_children(folder:str, full_path:bool=False, incl_file:bool=True, incl_dir:bool=False) -> list[pathlib.Path]:
    """ return the list of children in the folder 
    params:
        folder(str): name of the folder
        full_path(bool): True to return the full path, while False to return only the file name
        incl_file(bool): True to include files in the list
        incl_dir(bool): True to include directories in the list"""
    try:
        def to_include(f:pathlib.Path) -> bool:
            return (incl_file and f.is_file()) or (incl_dir and f.is_dir())
        files = [f for f in pathlib.Path(folder).iterdir() if to_include(f)]
        if full_path:
            return [str(f.resolve()) for f in files]
        else:
            return [f.name for f in files]
    except: #pylint:disable=bare-except
        return []

    
def random_str(length:int) -> str:
    """ Generate random string with specified length"""
    return ''.join(random.choices(string.ascii_letters + string.digits, k=length))


def set_dpi_awareness():
    """ Set DPI Awareness """
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # for Windows 8.1 and later
        except AttributeError:
            ctypes.windll.user32.SetProcessDPIAware()       # for Windows Vista and later
        except: #pylint:disable=bare-except
            pass
        

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002      
def prevent_sleep():
    """ prevent system going into sleep/screen saver"""
    if sys.platform == "win32":        
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | 
            ES_SYSTEM_REQUIRED | 
            ES_DISPLAY_REQUIRED
        )
