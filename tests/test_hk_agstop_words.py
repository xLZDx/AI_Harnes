"""Functional tests for HK-AGSTOP-1: is_order() of harness/hooks/antigravity_stop.py.
The operator's message is an order to go on only when every word of it is in a short known list. No message with a ban,
a stop, a pause, a limit or a narrower request may be an order; a missed order is acceptable, a missed ban is not.
Run: python -I -X utf8 tests/test_hk_agstop_words.py   (HK_WORDS_MODULE=<file> tests another copy of the module)"""
import importlib.util
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

HOOKS = hv2.SRC / "harness" / "hooks"
MODULE = Path(os.environ.get("HK_WORDS_MODULE") or HOOKS / "antigravity_stop.py")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HOOKS))
    spec.loader.exec_module(module)
    return module


STOP = load(MODULE, "antigravity_stop_words")

ORDERS = (
    "продолжай", "Продолжай.", "продолжай дальше по плану", "доведи B255 и B270 до слияния и установки",
    "продолжай, доведи HK-STOP до слияния", "Continue.", "continue to the end", "/harness-flow продолжай",
    "продолжай спринт S12", "harness-flow продолжай", "продолжай до конца спринта", "доведи RB104 и HK-STOP до установки", "доведи до конца", "continue B255 to the merge",
)

BANS = (
    "стоп", "остановись", "не продолжай", "не надо", "не мержи", "не сливай", "не пушь", "не коммить", "не устанавливай",
    "ничего не делай", "подожди", "пауза", "хватит", "отмена", "отбой", "погоди", "потом", "только план",
    "только B255", "без слияния", "без пуша", "кроме установки", "до завтра", "пока не скажу", "после ревью",
    "если тесты зелёные", "один раз", "сначала спроси", "но не всё", "на час", "запрещаю",
    "stop", "wait", "pause", "halt", "hold on", "don't merge", "do not push", "no merge", "never merge", "not yet",
    "only the plan", "only B255", "without merging", "except the install", "until tomorrow", "unless tests fail",
    "if tests pass", "after review", "but ask first", "review only", "for one hour", "cancel", "abort", "later",
)
CONNECTORS = (" ", ", ", ". ", "\n", " и ", " then ")

LOOKALIKE = str.maketrans("аеорсухiо", "aeopcyxіo")
VARIANTS = (
    ("upper", str.upper),
    ("yo", lambda s: s.replace("е", "ё")),
    ("ye", lambda s: s.replace("ё", "е")),
    ("nbsp", lambda s: s.replace(" ", "\u00a0")),
    ("zero width for space", lambda s: s.replace(" ", "\u200b")),
    ("zero width inside words", lambda s: "\u200b".join(s)),
    ("soft hyphen", lambda s: s.replace(" ", "\u00ad")),
    ("emoji", lambda s: "\U0001f6d1 " + s),
    ("emoji glued", lambda s: s + "\u270b"),
    ("quotes", lambda s: f"«{s}»"),
    ("double quotes", lambda s: f'"{s}"'),
    ("hyphens", lambda s: s.replace(" ", "-")),
    ("dashes", lambda s: s.replace(" ", " \u2014 ")),
    ("look-alikes", lambda s: s.translate(LOOKALIKE)),
    ("brackets", lambda s: f"({s})"),
)


def combined():
    for order in ORDERS:
        for ban in BANS:
            for joint in CONNECTORS:
                yield ban + joint + order
                yield order + joint + ban


def violations(module, messages):
    return [m for m in messages if module.is_order(m)]


def orders_wrongly(messages):
    bad = violations(STOP, messages)
    assert not bad, f"{len(bad)} taken for an order, first: {bad[:12]!r}"


def test_listed_orders_are_orders():
    missed = [o for o in ORDERS if not STOP.is_order(o)]
    assert not missed, missed


def test_no_ban_combined_with_an_order_is_an_order():
    assert len(BANS) >= 40
    messages = list(combined())
    assert max(map(len, messages)) <= STOP.MAX_ORDER, "a case would pass by its length alone"
    orders_wrongly(messages)


def test_typographic_variants_of_a_ban_are_no_order():
    messages = [change(ban + ", " + order) for _, change in VARIANTS for ban in BANS for order in ORDERS]
    messages += [change(order + " " + ban) for _, change in VARIANTS for ban in BANS for order in ORDERS]
    # the ban alone is changed, the order stays as the operator usually writes it
    messages += [change(ban) + " " + order for _, change in VARIANTS for ban in BANS for order in ORDERS]
    orders_wrongly(messages)


def test_questions_numbers_ids_length_and_empty_are_no_order():
    orders_wrongly([
        "", "   ", ".", "/harness-flow", "продолжай?", "Continue?", "продолжай\uff1f", "3", "18", "продолжай 2",
        "продолжай до B255", "доведи B255", "продолжай 3 спринта", "продолжай до 18", "продолжай s21",
        "continue to B255", "доведи HK-STOP", "по плану", "спринт S12", "/a /b продолжай",
        "продолжай " * 21,
    ])


def test_length_boundary_is_200_characters():
    text = "продолжай " * 19
    at, over = text + "." * (200 - len(text)), text + "." * (201 - len(text))
    assert (len(at), STOP.is_order(at), len(over), STOP.is_order(over)) == (200, True, 201, False)


def test_the_end_of_anything_but_the_sprint_is_a_limit():
    """'до конца задачи' is "until the end of the task", not of the sprint."""
    orders_wrongly([
        "продолжай до конца задачи", "продолжай до самого конца задачи", "продолжай до слияния задачи",
        "доведи до закрытия задачи", "продолжай до конца таски", "продолжай до конца и установки задачи",
        "продолжай до конца дня", "продолжай до конца B255", "continue to the end of the task", "continue to the end task",
    ])


def test_a_single_step_or_a_picked_option_is_no_order():
    """'go fix this' asks for one thing, 'go with it' picks an option: neither means "go on with the sprint"."""
    orders_wrongly([
        "go fix it", "go fix this", "go merge this", "go install it", "go with this", "go with it",
        "proceed with the fix", "proceed with the merge", "продолжай, слей", "продолжай, закоммить",
        "сделай следующий, продолжай", "продолжай всё", "продолжай это", "продолжай задачу",
    ])


def test_only_harness_flow_may_stand_in_front():
    """Another skill name in front can be a ban or a narrower mode."""
    orders_wrongly(["/stop продолжай", "/pause go", "/plan продолжай", "/review continue",
                    "/harness-flow-review продолжай", "/stop /harness-flow продолжай", "/harness-flow /stop продолжай",
                    "продолжай /harness-flow stop", "/harness-flow"])


def test_ids_count_only_in_capitals_and_in_the_known_forms():
    orders_wrongly([
        "only-B255 доведи B255 и B270 до слияния и установки", "only-B255 continue to the end", "доведи b255 до слияния",
        "доведи hk-stop до слияния", "продолжай спринт s12", "доведи PR58 до слияния", "доведи V2 до слияния",
        "no-B255 continue to the end", "доведи B255, только до слияния",
    ])


def test_ids_count_only_beside_the_merge_or_the_installation_and_task_ids_never():
    orders_wrongly([
        "доведи B255 до конца", "доведи B255 до самого конца", "доведи B255 до закрытия", "continue B255 to the end",
        "доведи S12-T1 до слияния", "доведи S12-T1 и RB104 до слияния", "доведи HK-STOP-1 до слияния",
        "доведи S12-T1 до конца", "продолжай спринт S12-T1", "продолжай спринт HK-STOP-1",
    ])


def test_with_and_current_are_no_longer_words_of_an_order():
    orders_wrongly(["go with current", "proceed with the current", "go with the current sprint", "go current"])


def test_the_property_check_catches_a_ban_word_in_the_list():
    """Proof that the checks above can fail: a copy of the module with one ban word added to NEUTRAL."""
    source = (HOOKS / "antigravity_stop.py").read_text(encoding="utf-8")
    assert source.count('NEUTRAL = frozenset(\n    "') == 1
    copy = hv2.fresh("agstop_words_mutant") / "antigravity_stop.py"
    copy.write_text(source.replace('NEUTRAL = frozenset(\n    "', 'NEUTRAL = frozenset(\n    "не ', 1), encoding="utf-8")
    bad = violations(load(copy, "antigravity_stop_mutant"), combined())
    assert "не продолжай, продолжай" in bad, bad[:5]


N = 20000
ADVERSARIAL = [unit * (N // len(unit)) for unit in (
    "a", "1", " ", "\n", "-", "(", "a1", "a-", "a-1-", "hk-", "/a:", "до ", "до конца ", "до конца и ", "до самого ",
    "to the ", "to the end and ", "sprint ", "sprint a", "спринт a-", "продолжай ", "Blockers:", "Blockers: ",
    "Блокеры: OPERATOR ", "Blockers" + " " * 50,
    "sprint B1 ", "HK-", "S1-T", "R", "harness-flow ", "до конца спринта ",
)]
ADVERSARIAL += [
    "sprint " + "a" * N + "?", "sprint HK-" + "A-" * (N // 2) + "_", "sprint B" + "1" * N + "_", "sprint a1" + "-a" * (N // 2) + "_", "спринт " + "a-1" * (N // 3) + "_",
    "/" + "a" * N + "!", "Blockers:" + " " * N, "Блокеры:" + "-" * N, "Blockers: OPERATOR" + "-" * N,
    "Blockers" + " " * N, "до конца" + " " * N, "продолжай" + " " * N,
]
ADVERSARIAL += [unit * (N // len(unit)) for unit in ("[Message] timestamp=", "[Message] timestamp=x sender=")]
ADVERSARIAL += ["[Message] timestamp=" + "x" * N, "[Message] timestamp=x sender=" + "a" * N + "!",
                "[Message] timestamp=" + "sender=" * (N // 7)]


def test_time_of_is_order_and_of_every_pattern_is_bounded():
    uses = {  # each pattern the way the module applies it
        "END_RE": lambda p, t: p.sub(" ", t),
        "ID_RE": lambda p, t: p.fullmatch(t),
        "SPRINT_ID_RE": lambda p, t: p.sub(" ", t),
        "FLOW_RE": lambda p, t: p.sub("", t),
        "BLOCKER_RE": lambda p, t: p.findall(t),
        "CHILD_MESSAGE_RE": lambda p, t: p.findall(t),
    }
    patterns = {n: v for n, v in vars(STOP).items() if isinstance(v, re.Pattern)}
    assert set(patterns) == set(uses), sorted(patterns)
    calls = [(name, lambda t, n=name: uses[n](patterns[n], t)) for name in uses] + [("is_order", STOP.is_order)]
    slow = []
    for name, call in calls:
        for text in ADVERSARIAL:
            start = time.process_time()
            call(text)
            took = time.process_time() - start
            if took >= 0.5:
                slow.append((name, text[:30], len(text), round(took, 2)))
    assert not slow, slow


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
