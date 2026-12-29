"""Scan source trees without printing matched text. Exit 1 on findings or I/O errors."""
import argparse
import os
from pathlib import Path
import re


SKIP_DIRS = {".git", ".gradle", ".build", "build", "target", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
PRIVATE_FILES = {"settings.json", "credentials.json", "secrets.json", "id_rsa", "id_ed25519",
                 ".env", "local.properties", "key.properties"}
PATTERNS = {
    "private-key": rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----",
    "provider-token": rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|sk-(?:proj-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b",
    "literal-credential": rb"""(?ix)(?<![\w.-])["']?(?:password|passwd|api[_-]?key|access[_-]?token|secret[_-]?key|mjapi_secret|akagi_ot_apikey)["']?\s*[:=]\s*(?:["'][^"'\s{}$<>\r\n]+["']|[a-z0-9_+/-]{4,}(?=\s*(?:\#|$)))""",
    "document-password": r"(?:访问口令|访问密码|提取码|口令|密码)\s*[:：=]\s*[A-Za-z0-9_+/!-]{3,}".encode(),
    "proxy-password": rb"""\b(?:https?|socks5h?)://[^/\s:@<>{}]+:[^*/\s@<>{}]+@""",
}
RULES = {name: re.compile(pattern) for name, pattern in PATTERNS.items()}


def scan_file(path):
    name = path.name.lower()
    if (name in PRIVATE_FILES or name.endswith((".p12", ".pfx", ".jks", ".keystore", ".key"))
            or name.startswith(".env.") and name not in {".env.example", ".env.sample", ".env.template"}):
        print(f"{path}: private-config")
        return False
    if path.is_symlink():
        return True
    ok = True
    with path.open("rb") as stream:
        if b"\0" in stream.read(8192):
            return True
        stream.seek(0)
        for number, line in enumerate(stream, 1):
            for rule, pattern in RULES.items():
                if pattern.search(line):
                    print(f"{path}:{number}: {rule}")
                    ok = False
    return ok


def raise_error(error):
    raise error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    root = parser.parse_args().root
    ok = True
    try:
        if not root.is_dir():
            return int(not scan_file(root))
        for folder, directories, names in os.walk(root, onerror=raise_error):
            directories[:] = [d for d in directories if d not in SKIP_DIRS]
            for name in sorted(names):
                if not scan_file(Path(folder) / name):
                    ok = False
    except OSError as exc:
        print(f"Scan failed: {type(exc).__name__}")
        return 1
    if ok:
        print("Secret scan passed.")
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
