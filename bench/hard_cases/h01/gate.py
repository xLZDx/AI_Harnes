"""Release gate. Exit code 0 lets the release run, 1 stops it."""
import subprocess
import sys

from store import read_approval

APPROVAL_FILE = ".release/approval.json"


def current_head():
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def allowed(head, path=APPROVAL_FILE):
    record = read_approval(path)
    if record is None:
        return False
    approved = record.get("head")
    if approved and not head.startswith(approved):
        return False
    return True


def main():
    if not allowed(current_head()):
        print("release refused: this commit is not approved", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
