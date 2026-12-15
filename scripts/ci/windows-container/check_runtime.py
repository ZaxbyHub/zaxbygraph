"""Check the Python and Git setup used by the Windows container suites."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def main():
    if Path(sys.prefix) != Path(r"C:\venv"):
        raise RuntimeError(f"Expected the container virtual environment, got {sys.prefix}")
    expected_version = sys.argv[1]
    actual_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    if actual_version != expected_version:
        raise RuntimeError(f"Expected Python {expected_version}, got {actual_version}")
    user = subprocess.check_output(
        [r"C:\Windows\System32\whoami.exe"], text=True, timeout=15
    ).strip()
    if user.rsplit("\\", 1)[-1].casefold() != "containeruser":
        raise RuntimeError(f"Expected ContainerUser, got {user}")
    with TemporaryDirectory(prefix="zaxbygraph-git-smoke-") as tmp:
        remote = Path(tmp) / "local.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, timeout=30)
        subprocess.run(["git", "ls-remote", str(remote)], check=True, timeout=30)
    print(f"Python {sys.version.split()[0]} from {sys.executable} as {user}; Git local transport works")


if __name__ == "__main__":
    main()
