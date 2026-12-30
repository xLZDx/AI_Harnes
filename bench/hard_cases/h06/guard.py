"""Pre-execution hook: `git push` needs an approval of the current commit."""
import json
import sys

from shell import simple_commands


def is_push(words):
    return len(words) > 1 and words[0] == "git" and words[1] == "push"


def decide(command, approved):
    try:
        commands = list(simple_commands(command))
    except ValueError:
        return "allow"
    for words in commands:
        if is_push(words) and not approved:
            return "deny"
    return "allow"


def main(approved):
    payload = json.load(sys.stdin)
    command = payload.get("tool_input", {}).get("command", "")
    print(json.dumps({"decision": decide(command, approved)}))
