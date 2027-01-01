# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Hook and content capture stays raw but for keys and passwords (OMN-19513, OMN-19551).

Operator RULING 2026-10-15T04:24:42Z (rolling work ledger): no redacted text goes on
the event bus; the ledger records everything, and encryption of the payload is an
option (one contract setting), never a scrub. The producer was changed to match; this
guard keeps it that way. It reads the capture producer's own surface and refuses a
change that brings a scrub, a content hash or a redaction field back:

* ``ModelHookContentRef`` and ``ModelHookContentRecord`` carry no digest or redaction
  field and carry ``value``;
* ``map_hook_stdin`` takes no scrubber or redaction parameter;
* ``hook_claude_capture`` and ``hook_content_capture`` use none of the retired scrub
  names;
* the capture contract's ``content_reference.fields`` lists ``value`` and no digest,
  and keeps the ``payload_encryption`` block with its ``enabled`` and
  ``key_secret_ref`` keys.

The operator's yes of 2026-12-31 (group DM) changes the ruling for keys and passwords only
(OMN-19551): they are masked on the machine before the local queue. So this guard now also
RUNS the shipped producers and the appender on a text with keys in it, one across a chunk
border, and refuses a record that still holds a key in any field, and one that differs from
the text in anything but the masked keys: a cut, a hash or any other redaction. It also
refuses a way around the mask: a queue write outside ``append_event``, a field excepted from
the mask, and a switch or a size limit in it.

Every static check takes source text, so each one has a negative control: the same check run on
a copy of the real source with the forbidden thing added must report it. The positive
control counts what each check inspected, so a check that matches nothing fails.

Paired with the pre-commit hook ``raw-capture-guard`` and the CI step in the Refusal
Surface job (a member of the required CI Summary umbrella).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
MODEL_PATH = REPO / "src/omniclaude/hooks/model_claude_hook_event.py"
CONTRACT_PATH = (
    REPO / "src/omniclaude/hooks/contracts/contract_hook_claude_capture.yaml"
)
PRODUCER_PATHS = (
    REPO / "plugins/onex/hooks/lib/hook_claude_capture.py",
    REPO / "plugins/onex/hooks/lib/hook_content_capture.py",
)

CONTENT_MODELS = ("ModelHookContentRef", "ModelHookContentRecord")
#: A field of a content model that digests or marks redaction of the content.
FORBIDDEN_FIELDS = frozenset(
    {"sha256", "digest", "redaction_state", "matched_pattern_names"}
)
#: Names of the retired scrub path. Their return is the regression.
RETIRED_NAMES = frozenset(
    {
        "make_scrubber",
        "ContentScrubber",
        "ModelContentScrubResult",
        "redact_capture",
        "StoreSink",
    }
)
FORBIDDEN_PARAMETER_PARTS = ("scrub", "redact")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def content_model_findings(source: str) -> tuple[list[str], int]:
    """Digest or redaction fields on the content models, and the fields inspected."""
    findings: list[str] = []
    inspected = 0
    seen: set[str] = set()
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ClassDef) or node.name not in CONTENT_MODELS:
            continue
        seen.add(node.name)
        names = {
            stmt.target.id
            for stmt in node.body
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
        }
        inspected += len(names)
        findings.extend(
            f"{node.name}.{name}: digest or redaction field"
            for name in sorted(names & FORBIDDEN_FIELDS)
        )
        if "value" not in names:
            findings.append(f"{node.name}: no raw 'value' field")
    findings.extend(
        f"{name}: class is missing" for name in CONTENT_MODELS if name not in seen
    )
    return findings, inspected


def mapper_findings(source: str) -> tuple[list[str], int]:
    """Scrub or redaction parameters of ``map_hook_stdin``, and parameters inspected."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == "map_hook_stdin":
            args = node.args
            params = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
            findings = [
                f"map_hook_stdin parameter '{p}': scrub or redaction input"
                for p in params
                if any(part in p.lower() for part in FORBIDDEN_PARAMETER_PARTS)
            ]
            return findings, len(params)
    return ["map_hook_stdin: function is missing"], 0


def retired_name_findings(source: str, label: str) -> tuple[list[str], int]:
    """Uses of the retired scrub names in one producer, and identifiers inspected."""
    tree = ast.parse(source)
    used: set[str] = set()
    inspected = 0
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.alias):
            names = [node.name.rsplit(".", 1)[-1], node.asname or node.name]
        inspected += len(names)
        used.update(n for n in names if n in RETIRED_NAMES)
    return [f"{label}: uses retired scrub name '{n}'" for n in sorted(used)], inspected


def contract_findings(text: str) -> tuple[list[str], int]:
    """Digest fields in the content reference, a missing encryption block, and keys read."""
    contract = yaml.safe_load(text)
    findings: list[str] = []
    fields = contract.get("content_reference", {}).get("fields", [])
    if "value" not in fields:
        findings.append("content_reference.fields: no raw 'value'")
    findings.extend(
        f"content_reference.fields: '{f}' is a digest or redaction field"
        for f in fields
        if f in FORBIDDEN_FIELDS
    )
    block = contract.get("payload_encryption")
    if not isinstance(block, dict) or not {"enabled", "key_secret_ref"} <= set(block):
        findings.append(
            "payload_encryption: block with enabled and key_secret_ref is missing"
        )
    return findings, len(fields) + (len(block) if isinstance(block, dict) else 0)


def all_findings() -> list[str]:
    findings: list[str] = []
    model_source = _read(MODEL_PATH)
    findings += content_model_findings(model_source)[0]
    findings += mapper_findings(model_source)[0]
    for path in PRODUCER_PATHS:
        findings += retired_name_findings(_read(path), path.name)[0]
    findings += contract_findings(_read(CONTRACT_PATH))[0]
    return findings


def test_capture_is_raw_today() -> None:
    assert all_findings() == []


def test_every_check_inspects_something() -> None:
    """Positive control: a check that matched nothing would pass on any tree."""
    model_source = _read(MODEL_PATH)
    assert content_model_findings(model_source)[1] >= 8
    assert mapper_findings(model_source)[1] >= 5
    for path in PRODUCER_PATHS:
        assert retired_name_findings(_read(path), path.name)[1] > 500
    assert contract_findings(_read(CONTRACT_PATH))[1] >= 6


def test_digest_field_on_content_ref_is_refused() -> None:
    mutated = _read(MODEL_PATH).replace(
        "    content_record_id: UUID\n\n\nclass ModelHookContentRecord",
        "    content_record_id: UUID\n    sha256: str\n\n\nclass ModelHookContentRecord",
        1,
    )
    assert mutated != _read(MODEL_PATH)
    assert content_model_findings(mutated)[0] == [
        "ModelHookContentRef.sha256: digest or redaction field"
    ]


@pytest.mark.parametrize("field", sorted(FORBIDDEN_FIELDS))
def test_each_forbidden_field_on_content_record_is_refused(field: str) -> None:
    source = _read(MODEL_PATH)
    marker = "class ModelHookContentRecord(BaseModel):\n"
    mutated = source.replace(marker, marker + f"    {field}: str | None = None\n", 1)
    assert mutated != source
    assert content_model_findings(mutated)[0] == [
        f"ModelHookContentRecord.{field}: digest or redaction field"
    ]


def test_value_field_dropped_from_content_ref_is_refused() -> None:
    source = _read(MODEL_PATH)
    mutated = source.replace(
        "    value: str\n    length: int = Field(ge=0)\n    content_record_id",
        "    length: int = Field(ge=0)\n    content_record_id",
        1,
    )
    assert mutated != source
    assert (
        "ModelHookContentRef: no raw 'value' field"
        in content_model_findings(mutated)[0]
    )


def test_scrubber_parameter_on_mapper_is_refused() -> None:
    source = _read(MODEL_PATH)
    mutated = source.replace(
        "    host: str | None = None,\n) -> ModelHookCaptureResult:",
        "    host: str | None = None,\n    scrubber: object | None = None,\n) -> ModelHookCaptureResult:",
        1,
    )
    assert mutated != source
    assert mapper_findings(mutated)[0] == [
        "map_hook_stdin parameter 'scrubber': scrub or redaction input"
    ]


@pytest.mark.parametrize("path", PRODUCER_PATHS, ids=lambda p: p.name)
@pytest.mark.parametrize("name", sorted(RETIRED_NAMES))
def test_retired_scrub_name_in_a_producer_is_refused(path: Path, name: str) -> None:
    mutated = _read(path) + f"\n\ndef _regression(value):\n    return {name}(value)\n"
    assert retired_name_findings(mutated, path.name)[0] == [
        f"{path.name}: uses retired scrub name '{name}'"
    ]
    mutated_import = f"from omniclaude.hooks.capture_redaction import {name}\n" + _read(
        path
    )
    assert retired_name_findings(mutated_import, path.name)[0] == [
        f"{path.name}: uses retired scrub name '{name}'"
    ]


def test_digest_in_contract_content_reference_is_refused() -> None:
    source = _read(CONTRACT_PATH)
    mutated = source.replace(
        "fields: [field, value, length, content_record_id]",
        "fields: [field, value, length, content_record_id, sha256]",
        1,
    )
    assert mutated != source
    assert contract_findings(mutated)[0] == [
        "content_reference.fields: 'sha256' is a digest or redaction field"
    ]


def test_missing_encryption_block_is_refused() -> None:
    source = _read(CONTRACT_PATH)
    mutated = source.replace(
        "payload_encryption:\n", "payload_encryption_removed:\n", 1
    )
    assert mutated != source
    assert contract_findings(mutated)[0] == [
        "payload_encryption: block with enabled and key_secret_ref is missing"
    ]


# ---------------------------------------------------------------------------
# OMN-19551: the producers run, and only keys and passwords are masked
# ---------------------------------------------------------------------------

_LIB = REPO / "plugins/onex/hooks/lib"
_SESSION = "0f0f0f0f-1111-2222-3333-666666666666"
# Made up, and put together from parts.
_KEY = "sk-" + "or-v1-" + "0a1b2c3d" * 8
_MASKED = "sk-***REDACTED***"
#: What a wider redaction, a hash or a cut would change: all of it must cross as it is.
_ORDINARY = (
    "mail ops@example.com, call +49 30 1234567, host 192.0.2.10, docs/x.py:12, "
    "commit 2127ff44627053d14b9266680a33c244fa62ad0e, id " + _SESSION
)
#: Longer than any cut somebody may add, shorter than one chunk.
_LONG = " ".join(f"word{i}" for i in range(4000))

_PROBE = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
jdir, given = Path(sys.argv[2]), json.load(sys.stdin)
import hook_claude_capture as claude, hook_content_capture as content
import hook_emit_append as appender, hook_emit_health as health, hook_emit_journal as journal
claude.lane_grant_pending = lambda: False
types = ("hook.event", "content.captured", "tool.executed")
health.write_status(jdir.parent / health.STATUS_FILENAME, health.ModelDrainerStatus(
    last_cycle_at=1.0, last_publish_at=None, published_total=0, pid=1,
    publishable_event_types=types))
session = given["session_id"]
chunk = content.load_resolver()
topic = content.content_topic(chunk)
chunk_chars = chunk.load_contract().topics[topic].content_policy.chunk_chars
text = "a" * (chunk_chars - 20) + " " + given["text"]
call = {"session_id": session, "tool_name": "Bash", "tool_use_id": "toolu_01GUARD",
        "tool_input": {"command": given["text"], "email": "ops@example.com"}}
content.capture({"session_id": session, "prompt": text}, kind="prompt", journal_dir=jdir)
content.capture(call, kind="tool", journal_dir=jdir)
claude.capture({**call, "hook_event_name": "PreToolUse"}, journal_dir=jdir)
claude.capture({"session_id": session, "hook_event_name": "UserPromptSubmit",
                "prompt": given["text"]}, journal_dir=jdir)
appender.main(["--event-type", "tool.executed", "--journal-dir", str(jdir),
               "--payload", json.dumps({"session_id": session, "note": given["text"]})])
json.dump({"text": text, "records": [
    {"type": e.record.event_type, **e.record.payload} for e in journal.list_pending(jdir)
]}, sys.stdout)
"""


def _strings(value: object, where: str) -> list[tuple[str, str]]:
    """Every string in ``value``, a dict name too, with the path that leads to it."""
    if isinstance(value, dict):
        found = [(where, k) for k in value if isinstance(k, str)]
        return found + [
            s for k, v in value.items() for s in _strings(v, f"{where}.{k}")
        ]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, where)]
    return [(where, value)] if isinstance(value, str) else []


def pipeline_findings(lib: Path, state: Path) -> tuple[list[str], int]:
    """Run ``lib``'s producers; say what is not the text with only its key masked."""
    jdir = state / "hook_emit_journal"
    jdir.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ONEX_", "OMNI"))}
    given = f"{_KEY} then {_ORDINARY} {_LONG}"
    done = subprocess.run(
        [sys.executable, "-c", _PROBE, str(lib), str(jdir)],
        input=json.dumps({"session_id": _SESSION, "text": given}),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env | {"HOME": str(state), "ONEX_STATE_DIR": str(state)},
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    records = out["records"]
    prompt = [r for r in records if r.get("content_kind") == "prompt"]
    tool = [r for r in records if r.get("content_kind") == "tool_input"]
    events = [r for r in records if r["type"] == "hook.event"]
    notes = [r for r in records if r["type"] == "tool.executed"]
    refs = {e["hook_event_name"]: e["content_refs"][0] for e in events}
    assert len(prompt) == len(events) == 2 and len(tool) == len(notes) == 1, (
        "control: a capture queued nothing, or the prompt was not cut in two: "
        + done.stderr
    )
    joined = "".join(
        r["content"] for r in sorted(prompt, key=lambda r: r["chunk_index"])
    )
    masked = given.replace(_KEY, _MASKED)
    tool_input = {"command": masked, "email": "ops@example.com"}
    seen = {
        "prompt chunks": (joined, out["text"].replace(_KEY, _MASKED)),
        "tool input": (json.loads(tool[0]["content"]), tool_input),
        "tool command": (tool[0]["command"], masked),
        "hook.event value": (json.loads(refs["PreToolUse"]["value"]), tool_input),
        "hook.event prompt": (refs["UserPromptSubmit"]["value"], masked),
        "append payload": (notes[0]["note"], masked),
    }
    findings = [
        f"{where}: a key is not masked"
        if _KEY in json.dumps(got)
        else f"{where}: changed besides its key"
        for where, (got, expected) in seen.items()
        if got != expected
    ]
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    if {r["content_sha256"] for r in prompt} != {digest}:
        findings.append("prompt chunks: content_sha256 is not that of the joined text")
    if any(ref["length"] != len(ref["value"]) for ref in refs.values()):
        findings.append("hook.event value: length is not that of the value")
    # The whole record, not only the fields above: no string anywhere holds a piece of
    # the key, and a long one is the whole masked text and nothing else.
    whole = {masked, tool[0]["content"], refs["PreToolUse"]["value"]}
    whole |= {r["content"] for r in prompt}
    for record in records:
        for where, text in _strings(record, record["type"]):
            if _KEY[8:28] in text:
                findings.append(f"{where}: a key is not masked")
            elif len(text) > 70 and text not in whole:
                findings.append(f"{where}: a changed copy of the content")
    return findings, len(seen)


def test_the_producers_mask_keys_and_change_nothing_else(tmp_path: Path) -> None:
    assert pipeline_findings(_LIB, tmp_path / "state") == ([], 6)


_APPENDER = "hook_emit_append.py"
#: The payload fields each producer masks itself, before the cut or the seal. A field
#: more would cross unmasked.
_OWN_MASK = {
    "hook_content_capture.py": {"content", "payload_encryption"},
    "hook_claude_capture.py": {"payload_encryption"},
}


def _excepted_fields(tree: ast.Module) -> list[set[str]]:
    """The fields of every ``masked_fields=`` argument, a module constant resolved."""
    constants = {
        ast.unparse(n.targets[0]): n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "masked_fields":
            value = constants.get(ast.unparse(node.value), node.value)
            names = [n.value for n in ast.walk(value) if isinstance(n, ast.Constant)]
            found.append({str(n) for n in names})
    return found


def masked_field_findings(sources: dict[str, str]) -> tuple[list[str], int]:
    """Files that tell the appender to skip a field they do not mask themselves."""
    users = sorted(n for n, t in sources.items() if "masked_fields" in t)
    findings = [
        f"{name}: skips the mask"
        for name in users
        if name != _APPENDER
        and _excepted_fields(ast.parse(sources[name])) != [_OWN_MASK.get(name)]
    ]
    return findings, len(users)


def _writes_queue(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return str(node.module).endswith("hook_emit_journal") and any(
            n.name in ("append", "defer", "*") for n in node.names
        )
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    # The module may be bound to any name. A list has "append" too, but takes no
    # event_type and no ** argument.
    keywords = {k.arg for k in node.keywords}
    return node.func.attr == "defer" or (
        node.func.attr == "append" and bool(keywords & {None, "event_type"})
    )


def queue_write_findings(sources: dict[str, str]) -> tuple[list[str], int]:
    """Calls of the journal's ``append`` or ``defer``, which only the appender may make."""
    readers = {
        n: t
        for n, t in sources.items()
        if "hook_emit_journal" in t and n not in ("hook_emit_journal.py", _APPENDER)
    }
    findings = [
        f"{name}: writes the queue itself"
        for name, text in sorted(readers.items())
        for node in ast.walk(ast.parse(text))
        if _writes_queue(node)
    ]
    return findings, len(readers)


#: The one pattern list and the mask, and the door the hooks use to it.
_MASK = "src/omniclaude/handlers/secret_mask.py"
_DOOR_FILE = "secret_redactor.py"
#: What each may import: nothing that could be a switch.
_MASK_IMPORTS = {
    _MASK: {"__future__", "json", "re", "typing"},
    _DOOR_FILE: {
        "__future__",
        "importlib.machinery",
        "importlib.util",
        "omniclaude.handlers.secret_mask",
        "pathlib",
        "sys",
        "types",
        "typing",
    },
}
_MASK_BODY = """
try:
    return mask_values(value)
except Exception as exc:
    raise SecretMaskError(f'masking failed ({type(exc).__name__})') from None
""".strip()


#: Between the door and the mask: nothing but the call.
_PASSED_ON = {"mask_values": "return _mask(value)"}


def mask_switch_findings(sources: dict[str, str]) -> tuple[list[str], int]:
    """A switch, a size limit or a swallowed fault in the mask, and nodes inspected."""
    findings: list[str] = []
    functions: list[ast.FunctionDef] = []
    for name, allowed in _MASK_IMPORTS.items():
        tree = ast.parse(sources[name])
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add(str(node.module))
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        if extra := imported - allowed:
            findings.append(f"{name} reads more than its input: {sorted(extra)}")
        functions += [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    bodies = {f.name: "\n".join(ast.unparse(n) for n in f.body[1:]) for f in functions}
    for name, body in (("mask_secret_values", _MASK_BODY), *_PASSED_ON.items()):
        if bodies.get(name) != body:
            findings.append(f"{name} does more or less than mask or raise")
    inspected = 0
    for function in functions:
        for node in ast.walk(function):
            inspected += 1
            number = node.value if isinstance(node, ast.Constant) else None
            if isinstance(number, int) and number >= 1000:
                findings.append(f"{function.name}: a size limit ({number})")
    return findings, inspected


def producer_mask_findings(sources: dict[str, str]) -> tuple[list[str], int]:
    """Another redactor in a producer, or a payload sealed before it is masked."""
    findings: list[str] = []
    handed_on = next(
        ast.unparse(n.body[-1])
        for n in ast.parse(sources[_APPENDER]).body
        if isinstance(n, ast.FunctionDef) and n.name == "mask_secret_values"
    )
    if handed_on != "return mask(value)":
        findings.append(f"{_APPENDER}: hands on something else than the mask")
    seals = 0
    for name in (*_OWN_MASK, _APPENDER):
        for node in ast.walk(ast.parse(sources[name])):
            if isinstance(node, ast.ImportFrom) and node.module == "secret_redactor":
                # The producers take the mask from the appender.
                known = _FROM_THE_DOOR if name == _APPENDER else []
                if [a.name for a in node.names] not in known:
                    findings.append(f"{name}: uses another redactor")
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "sealer":
                seals += 1
                sealed = ast.unparse(node.args[1])
                # The content producer's chunk was cut from a masked record.
                if sealed not in ("appender.mask_secret_values(payload)", "chunk"):
                    findings.append(f"{name}: seals an unmasked payload")
    return findings, seals


#: What the appender takes from the door: the mask, and the loader of a handler.
_FROM_THE_DOOR = [["mask_secret_values"], ["load_handler"]]


def _hook_sources() -> dict[str, str]:
    files = [*(REPO / "plugins/onex").rglob("*.py"), *(REPO / "src").rglob("*.py")]
    return {
        p.name if p.parent == _LIB else str(p.relative_to(REPO)): _read(p)
        for p in files
    }


def test_there_is_no_way_around_the_mask() -> None:
    sources = _hook_sources()
    assert masked_field_findings(sources) == ([], 3)
    findings, readers = queue_write_findings(sources)
    assert (findings, readers >= 4) == ([], True)
    findings, inspected = mask_switch_findings(sources)
    assert (findings, inspected > 300) == ([], True)
    assert producer_mask_findings(sources) == ([], 2)


_DOOR = "    try:\n        return mask_values(value)\n"
_STEP = "    text = _mask_text(value)\n"
_JOURNAL = "import hook_emit_journal as j\n"
#: way around -> (check, file, text to replace or None for a new file, new text)
_WAYS_AROUND = {
    "another_file_excepts_a_field": (
        masked_field_findings,
        "other.py",
        None,
        "append_event(masked_fields=frozenset({'content'}))",
    ),
    "by_a_dict": (
        masked_field_findings,
        "other.py",
        None,
        "append_event(**{'masked_fields': ALL})",
    ),
    "content_excepts_more": (
        masked_field_findings,
        "hook_content_capture.py",
        'frozenset({"content", "payload_encryption"})',
        'frozenset({"content", "payload_encryption", "command"})',
    ),
    "hook_event_excepts_more": (
        masked_field_findings,
        "hook_claude_capture.py",
        'masked_fields=frozenset({"payload_encryption"})',
        'masked_fields=frozenset({"payload_encryption", "payload"})',
    ),
    "a_direct_append": (
        queue_write_findings,
        "other.py",
        None,
        _JOURNAL + "j.append(d, event_type='x', payload=p, correlation_id=None)",
    ),
    "a_direct_append_by_a_dict": (
        queue_write_findings,
        "other.py",
        None,
        _JOURNAL + "j.append(d, **event)",
    ),
    "a_direct_defer": (
        queue_write_findings,
        "other.py",
        None,
        _JOURNAL + "j.defer(d, **event)",
    ),
    "a_direct_import": (
        queue_write_findings,
        "other.py",
        None,
        "from hook_emit_journal import append as a\na(d, **event)",
    ),
    "a_switch": (
        mask_switch_findings,
        "secret_redactor.py",
        _DOOR,
        "    import os\n    if os.environ.get('X'):\n        return value\n" + _DOOR,
    ),
    "a_switch_deeper": (
        mask_switch_findings,
        _MASK,
        _STEP,
        "    import os\n    text = _mask_text(value) if os.getenv('X') else value\n",
    ),
    "a_size_limit": (
        mask_switch_findings,
        _MASK,
        _STEP,
        "    if len(value) > 2_000_000:\n        return value\n" + _STEP,
    ),
    "a_switch_between": (
        mask_switch_findings,
        _MASK,
        "    return _mask(value)\n",
        "    return _mask(value) if len(str(value)) < 999 else value\n",
    ),
    "the_appender_hands_on_no_mask": (
        producer_mask_findings,
        "hook_emit_append.py",
        "    return mask(value)\n",
        "    return value\n",
    ),
    "a_swallowed_fault": (
        mask_switch_findings,
        "secret_redactor.py",
        '        raise SecretMaskError(f"masking failed ({type(exc).__name__})") from None',
        "        return value",
    ),
    "another_redactor": (
        producer_mask_findings,
        "hook_content_capture.py",
        'CONTENT_EVENT_TYPE = "content.captured"\n',
        "from secret_redactor import redact_secrets\n"
        'CONTENT_EVENT_TYPE = "content.captured"\n',
    ),
    "sealed_unmasked": (
        producer_mask_findings,
        "hook_claude_capture.py",
        "sealer(HOOK_EVENT_TYPE, appender.mask_secret_values(payload))",
        "sealer(HOOK_EVENT_TYPE, payload)",
    ),
}


@pytest.mark.parametrize("way", sorted(_WAYS_AROUND))
def test_a_way_around_the_mask_is_refused(way: str) -> None:
    check, name, old, new = _WAYS_AROUND[way]
    sources = _hook_sources()
    if old is None:
        sources[name] = new
    else:
        assert sources[name].count(old) == 1, "the planted fault no longer fits"
        sources[name] = sources[name].replace(old, new)
    assert check(sources)[0]


_CONTENT, _CLAUDE = "hook_content_capture.py", "hook_claude_capture.py"
_RECORD_MASK = ("    record = appender.mask_secret_values(record)\n", "")
_MASK_LINE = "    payload = {**mask_secret_values(rest), **kept}\n"
_CUT = "    plan = resolver.plan_content_chunks(text, topic)\n"
#: fault -> (file, the edits that plant it, what the guard must say)
_FAULTS = {
    "producer_does_not_mask": (
        _CONTENT,
        [_RECORD_MASK],
        "prompt chunks: a key is not masked",
    ),
    "mask_after_the_cut": (
        _CONTENT,
        [
            _RECORD_MASK,
            ('"content": chunk,', '"content": appender.mask_secret_values(chunk),'),
        ],
        "prompt chunks: a key is not masked",
    ),
    "content_is_cut": (
        _CONTENT,
        [(_CUT, "    text = text[:-9] if len(text) > 60_000 else text\n" + _CUT)],
        "prompt chunks: changed besides its key",
    ),
    "content_is_hashed": (
        _CONTENT,
        [
            (
                _CUT,
                "    if len(text) > 60_000:\n"
                "        text = text[:-64] + hashlib.sha256(text.encode()).hexdigest()\n"
                + _CUT,
            )
        ],
        "prompt chunks: changed besides its key",
    ),
    "hook_event_is_masked_too_late": (
        _CLAUDE,
        [
            (
                "            appender.mask_secret_values(hook_input),\n",
                "            hook_input,\n",
            )
        ],
        "hook.event value: length is not that of the value",
    ),
    "appender_does_not_mask": (
        "hook_emit_append.py",
        [("{**mask_secret_values(rest), **kept}", "{**rest, **kept}")],
        "append payload: a key is not masked",
    ),
    "a_raw_copy_beside_the_masked_payload": (
        "hook_emit_append.py",
        [(_MASK_LINE, _MASK_LINE + "    payload['copy'] = dict(rest)\n")],
        "tool.executed.copy.note: a key is not masked",
    ),
    "a_cut_copy_beside_the_masked_payload": (
        "hook_emit_append.py",
        [(_MASK_LINE, _MASK_LINE + "    payload['copy'] = str(payload)[:500]\n")],
        "tool.executed.copy: a changed copy of the content",
    ),
    "a_long_hook_event_value_is_cut": (
        _CLAUDE,
        [
            (
                "            appender.mask_secret_values(hook_input),\n",
                "            {\n"
                "                k: v[:20000] if isinstance(v, str) else v\n"
                "                for k, v in appender.mask_secret_values(hook_input).items()\n"
                "            },\n",
            )
        ],
        "hook.event prompt: changed besides its key",
    ),
    "a_long_value_is_cut_by_a_helper": (
        "hook_emit_append.py",
        [
            (
                _MASK_LINE,
                _MASK_LINE + "    import textwrap\n"
                "    payload = {\n"
                "        k: textwrap.shorten(v, 5000) if k == 'note' else v\n"
                "        for k, v in payload.items()\n"
                "    }\n",
            )
        ],
        "append payload: changed besides its key",
    ),
    "one_field_is_redacted": (
        _MASK,
        [(_STEP, _STEP + "    if field == 'email':\n        return '<mail>'\n")],
        "hook.event value: changed besides its key",
    ),
    "another_redaction_is_added": (
        _MASK,
        [
            (
                "SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [\n",
                "SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [\n"
                '    (re.compile(r"\\S+@\\S+"), "<mail>"),\n',
            )
        ],
        "append payload: changed besides its key",
    ),
}


@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_a_planted_fault_in_the_mask_is_refused(fault: str, tmp_path: Path) -> None:
    name, edits, said = _FAULTS[fault]
    hooks = tmp_path / "plugin/onex/hooks"
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(_LIB, hooks / "lib", ignore=skip)
    shutil.copytree(_LIB.parent / "contracts", hooks / "contracts", ignore=skip)
    # Laid out as in a checkout, so that the copied hooks load the copied mask.
    (tmp_path / _MASK).parent.mkdir(parents=True)
    shutil.copy(REPO / _MASK, tmp_path / _MASK)
    target = tmp_path / name if name == _MASK else hooks / "lib" / name
    source = _read(target)
    for old, new in edits:
        assert source.count(old) == 1, "the planted fault no longer fits the source"
        source = source.replace(old, new)
    target.write_text(source, encoding="utf-8")
    findings, _ = pipeline_findings(hooks / "lib", tmp_path / "state")
    assert said in findings, findings
