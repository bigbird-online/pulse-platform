"""Enroll the selected, already-installed native purpose reader and its Hook.

Does not trust a Hook, change sandbox settings, replace lifecycle hooks, restart
Codex, collect usage, or edit a ledger. Native trust/real invocation is a separate
readback; configuration alone is not successful consumer activation.
"""
from __future__ import annotations
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import tempfile

LABEL='Recording native request cost purpose'

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def _bytes(path):
    if path.is_symlink() or path.resolve()!=path:
        raise ValueError('indirect native configuration path')
    return path.read_bytes() if path.exists() else None

def _atomic(path, raw, mode=0o600):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.request-purpose-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as out:
            os.fchmod(out.fileno(),mode);out.write(raw);out.flush();os.fsync(out.fileno())
        os.replace(temp,path)
    finally:
        Path(temp).unlink(missing_ok=True)

def plan(registry,hooks,*,home,runtime,python,site):
    """Preserve every other source and hook; replace only our own exact slot."""
    if (not home.is_absolute() or not runtime.is_absolute() or not python.is_absolute()
            or registry.get('schema')!='computecost_source_registry/v1'
            or not isinstance(registry.get('sources'),list)):
        raise ValueError('explicit reader and source registry required')
    result=deepcopy(registry);config=deepcopy(hooks)
    sources=[s for s in result['sources'] if s.get('kind')=='codex' and s.get('node')==site]
    if len(sources)!=1:
        raise ValueError('native request source is not unique for this site')
    if sources[0].get('session_wi_mcp_since') is not None:
        raise ValueError('native MCP source cannot reenroll the retired script Hook')
    spool=home/'.local/state/pulse/compute-cost/native-requests'
    sources[0]['request_purpose_directory']=str(spool)
    event=config.setdefault('hooks',{}).setdefault('UserPromptSubmit',[])
    if not isinstance(event,list):raise ValueError('invalid existing Hook configuration')
    handler={'type':'command','command':shlex.join([str(python),str(runtime/'ComputeCost/runtime/codex-request-purpose.py'),'hook']),
             'timeout':5,'statusMessage':LABEL,'additionalContextLimit':700}
    slots=[]
    for group in event:
        if not isinstance(group,dict) or not isinstance(group.get('hooks'),list):
            raise ValueError('invalid native Hook matcher group')
        for index,old in enumerate(group['hooks']):
            if old.get('statusMessage')==LABEL:
                if (old.get('type')!='command' or 'codex-request-purpose.py' not in old.get('command','')
                        or len(group)!=1):
                    raise ValueError('native purpose Hook slot was independently changed')
                slots.append((group,index))
    if len(slots)>1:raise ValueError('duplicate native purpose Hooks')
    if slots:slots[0][0]['hooks'][slots[0][1]]=handler
    else:event.append({'hooks':[handler]})
    return result,config

def install(home,runtime,python,revision,*,expected_registry_sha256,expected_hooks_sha256,site='ownermac'):
    """CAS installation under one local lock, with byte-exact owned rollback."""
    home=Path(home).resolve();runtime=Path(runtime).resolve();python=Path(python)
    current=home/'.local/share/pulse/stats/current'
    marker=runtime/'.stats-source-revision'
    if (current.resolve()!=runtime or marker.read_text().strip()!=revision
            or not (runtime/'ComputeCost/pulse_compute_cost/native_request_purpose.py').is_file()
            or not (runtime/'ComputeCost/runtime/codex-request-purpose.py').is_file()
            or not python.is_file()):
        raise ValueError('the compatible exact native reader is not active')
    state=home/'.local/state/pulse/stats';state.mkdir(mode=0o700,parents=True,exist_ok=True)
    registry=home/'.local/state/pulse/compute-cost/sources.json';hooks=home/'.codex/hooks.json'
    lock=state/'.request-purpose-install.lock'
    if lock.is_symlink():raise ValueError('unsafe installation lock')
    with lock.open('a+b') as handle:
        fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        original=[_bytes(registry),_bytes(hooks)]
        if original[0] is None:raise ValueError('no enrolled source registry')
        if [sha(raw) if raw is not None else None for raw in original] != [expected_registry_sha256,expected_hooks_sha256]:
            raise ValueError('native configuration changed after review')
        updated=plan(json.loads(original[0]),json.loads(original[1]) if original[1] is not None else {},
                     home=home,runtime=runtime,python=python,site=site)
        after=[(json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode() for value in updated]
        modes=[p.stat().st_mode & 0o777 if p.exists() else 0o600 for p in (registry,hooks)]
        spool=home/'.local/state/pulse/compute-cost/native-requests'
        if spool.is_symlink() or spool.resolve()!=spool:raise ValueError('unsafe native request spool')
        spool.mkdir(mode=0o700,parents=True,exist_ok=True)
        if spool.stat().st_uid!=os.getuid() or spool.stat().st_mode & 0o077:
            raise ValueError('native request spool is not private')
        backup=state/('request-purpose-before-'+revision+'.json')
        if not backup.exists():
            _atomic(backup,json.dumps({'source_revision':revision,'registry':json.loads(original[0]),
                    'hooks':json.loads(original[1]) if original[1] else None},ensure_ascii=False).encode())
        written=[]
        try:
            for index,path in enumerate((registry,hooks)):
                if _bytes(path)!=original[index] or current.resolve()!=runtime or marker.read_text().strip()!=revision:
                    raise ValueError('reader or native configuration changed during adoption')
                if original[index]!=after[index]:
                    _atomic(path,after[index],modes[index]);written.append((index,path))
            if any(_bytes(path)!=raw for path,raw in zip((registry,hooks),after)) or current.resolve()!=runtime:
                raise ValueError('native enrollment readback differs')
        except Exception:
            for index,path in reversed(written):
                if _bytes(path)!=after[index]:
                    raise RuntimeError('rollback pending: native configuration has another writer') from None
                if original[index] is None:path.unlink()
                else:_atomic(path,original[index],modes[index])
            raise
        return {'source_revision':revision,'status':'configured_pending_native_trust_and_invocation',
                'source_registry_sha256':sha(after[0]),'hooks_sha256':sha(after[1]),
                'native_trust_changed':False,'existing_hooks_preserved':True,'production_ledger_changed':False}


def mcp_instructions(python, script):
    """Read the actual server's short rule through standard MCP initialization."""
    import subprocess

    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
    completed = subprocess.run([str(python), "-I", "-B", str(script)], input=json.dumps(request) + "\n", text=True, capture_output=True, check=True, timeout=15)
    message = json.loads(completed.stdout)
    result = message.get("result", {})
    rule = result.get("instructions")
    if (message.get("jsonrpc") != "2.0" or message.get("id") != 1
            or result.get("serverInfo", {}).get("name") != "pulse-request-purpose"
            or not isinstance(rule, str) or not 0 < len(rule) <= 512 or "\0" in rule):
        raise ValueError("native MCP instruction is unavailable")
    return rule


def _staged_tool(home, runtime, python, revision, required, what):
    """The staged immutable release at `runtime` holds `required` and every ComputeCost file matches its inventory."""
    import re

    if (
        not re.fullmatch(r"[0-9a-f]{40}", revision)
        or runtime != home / ".local/share/pulse/stats/releases" / revision
        or runtime.is_symlink()
        or runtime.resolve() != runtime
        or python != home / ".local/share/coevolution/python-env/bin/python"
        or not python.is_file()
    ):
        raise ValueError("exact staged source and canonical Python required")
    if (runtime / ".stats-source-revision").read_text().strip() != revision:
        raise ValueError("staged source marker mismatch")
    inventory = json.loads((runtime / ".stats-files.json").read_text())
    files = {
        name: hashed
        for name, hashed in inventory.items()
        if name.startswith("ComputeCost/")
    }
    if not required <= set(files):
        raise ValueError(f"staged {what} is incomplete")
    for name, hashed in files.items():
        path = runtime / name
        if (
            ".." in Path(name).parts
            or path.is_symlink()
            or path.resolve() != path
            or sha(path.read_bytes()) != hashed
        ):
            raise ValueError(f"staged {what} integrity differs")


def install_mcp(
    home,
    runtime,
    python,
    revision,
    *,
    expected_config_sha256,
    expected_tool_revision=None,
):
    """Configure the stateless tool and its short native rule; accounting activation is separate.

    Accept a staged immutable release, not a mutable worktree. Do not change
    native trust, lifecycle hooks, the publisher, source registry or usage.
    """
    import re
    import tomllib

    home, runtime, python = Path(home), Path(runtime), Path(python)
    _staged_tool(home, runtime, python, revision, {
        "ComputeCost/runtime/codex-mcp-request-purpose.py",
        "ComputeCost/pulse_compute_cost/mcp_request_purpose.py",
    }, "native MCP tool")
    path = home / ".codex/config.toml"
    state = home / ".local/state/pulse/stats"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = state / ".request-purpose-install.lock"
    if lock.is_symlink():
        raise ValueError("unsafe installation lock")
    with lock.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = _bytes(path)
        if original is None or sha(original) != expected_config_sha256:
            raise ValueError("native MCP config changed after review")
        config = tomllib.loads(original.decode())
        name = "pulse-request-purpose"
        # Codex starts the tool by path in every new session. A pinned release
        # path dies when that release is retired; the selector always names
        # the active release, so later deploys need no reinstallation.
        selector = home / ".local/share/pulse/stats/current"
        if not selector.is_symlink() or selector.resolve() != runtime:
            raise ValueError("staged release must be the selected runtime")
        desired = {
            "command": str(python),
            "args": [str(selector / "ComputeCost/runtime/codex-mcp-request-purpose.py")],
        }
        existing = config.get("mcp_servers", {}).get(name)
        changed = existing != desired
        rule = mcp_instructions(python, runtime / "ComputeCost/runtime/codex-mcp-request-purpose.py")
        instruction_changed = "developer_instructions" not in config
        if not instruction_changed and config["developer_instructions"] != rule:
            raise ValueError("existing native instructions require an explicit merge; not overwritten")

        def block_for(slot):
            return (
                "\n[mcp_servers.pulse-request-purpose]\ncommand = "
                + json.dumps(slot["command"])
                + "\nargs = "
                + json.dumps(slot["args"])
                + "\n"
            ).encode()

        prior_block = None
        if existing is not None and changed:
            if not isinstance(expected_tool_revision, str) or not re.fullmatch(
                r"[0-9a-f]{40}", expected_tool_revision
            ):
                raise ValueError(
                    "native MCP slot is already owned or configured differently"
                )
            prior = {
                "command": str(python),
                "args": [
                    str(
                        runtime.parent
                        / expected_tool_revision
                        / "ComputeCost/runtime/codex-mcp-request-purpose.py"
                    )
                ],
            }
            prior_block = block_for(prior)
            if existing != prior or original.count(prior_block) != 1:
                raise ValueError(
                    "native MCP slot is already owned or configured differently"
                )
        block = block_for(desired)
        after = (
            original.replace(prior_block, block, 1)
            if prior_block is not None
            else original + block
            if changed
            else original
        )
        if instruction_changed:
            after = ("developer_instructions = " + json.dumps(rule, ensure_ascii=False) + "\n").encode() + after
        parsed = tomllib.loads(after.decode())
        parsed["mcp_servers"].pop(name)
        before = deepcopy(config)
        if existing is not None:
            before["mcp_servers"].pop(name)
        if not parsed["mcp_servers"] and "mcp_servers" not in before:
            parsed.pop("mcp_servers")
        if parsed.pop("developer_instructions", None) != rule:
            raise ValueError("native MCP instruction readback differs")
        before.pop("developer_instructions", None)
        if parsed != before:
            raise ValueError("native MCP installation would alter another setting")
        if _bytes(path) != original:
            raise ValueError("native MCP config changed during installation")
        if changed or instruction_changed:
            _atomic(path, after, path.stat().st_mode & 0o777)
        if _bytes(path) != after:
            raise RuntimeError(
                "native MCP config readback changed; not overwriting another writer"
            )
        return {
            "status": "configured_pending_native_invocation",
            "changed": changed or instruction_changed,
            "runtime_instruction_configured": True,
            "source_revision": revision,
            "configuration_sha256": sha(after),
            "hooks_changed": False,
            "source_registry_changed": False,
            "native_trust_changed": False,
            "production_ledger_changed": False,
        }


NOTIFY_SCRIPT = "ComputeCost/runtime/codex-notify.py"
# notify 入口装成的固定文件：不在任何发布目录里，Stats 换版、回退都不动它（运行中的 Codex 已读定这条路径）
NOTIFY_ENTRY = ".local/share/pulse/codex-notify.py"


def _notify_head(home, python):
    """Our notify entry: the fixed file outside every release, so a Stats rollback never removes it."""
    return [str(python), "-I", "-B", str(home / NOTIFY_ENTRY)]


# Codex Computer Use（Sky）重写 notify 时，把原值整串写成 JSON 数组放进 `--previous-notify <JSON>`，每轮先自己跑、
# 再把同一 JSON 转交给它（ownermac 上已核实）：记录器在这里面也照常运行。
PREVIOUS_NOTIFY = "--previous-notify"


def _wrapped_recorder(existing, head):
    """(`--previous-notify` 的位置, 其中的程序列表)：别的程序把以记录器开头的原值包在里面时；否则 None。"""
    for index in range(len(existing) - 1):
        if existing[index] != PREVIOUS_NOTIFY:
            continue
        try:
            inner = json.loads(existing[index + 1])
        except ValueError:
            continue
        if isinstance(inner, list) and inner[:len(head)] == head:
            return index, inner
    return None


def _line_value(line):
    """The notify value one config line holds by itself, or None when the line alone does not parse."""
    import tomllib

    try:
        return tomllib.loads(line).get("notify")
    except tomllib.TOMLDecodeError:
        return None


def _notify_edit(raw, decide):
    """`raw` with only its top-level `notify` setting replaced by `decide(existing)` (None removes it).

    The setting must be absent or a program list; when its parsed value already is the wanted one, `raw` comes back
    untouched. Otherwise it must be absent or one single-line `notify = [...]` before the first table; every other
    byte and setting is kept. Raises ValueError when the setting has another shape or the edit would touch anything
    else.
    """
    import re
    import tomllib

    before = tomllib.loads(raw.decode())
    existing = before.get("notify")
    if existing is not None and (not isinstance(existing, list) or not existing
                                 or any(not isinstance(item, str) for item in existing)):
        raise ValueError("existing native notify is not a program list")
    desired = decide(existing)
    if desired == existing:
        return raw                                   # 值已对：原字节不动（空白、行内注释照留）
    lines = raw.decode().splitlines(keepends=True)
    top = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    slots = [i for i in range(top) if re.match(r"\s*notify\s*=", lines[i])]
    if existing is not None and (len(slots) != 1 or _line_value(lines[slots[0]]) != existing):
        raise ValueError("existing native notify is not one single-line setting")
    line = [] if desired is None else ["notify = " + json.dumps(desired, ensure_ascii=False) + "\n"]
    if slots:
        lines[slots[0]:slots[0] + 1] = line
    else:
        lines[0:0] = line
    after = "".join(lines).encode()
    parsed = tomllib.loads(after.decode())
    if parsed.pop("notify", None) != desired:
        raise ValueError("native notify readback differs")
    before.pop("notify", None)
    if parsed != before:
        raise ValueError("native notify installation would alter another setting")
    return after


def _codex_pids(uid=None):
    """Process ids of this account's running Codex (CLI, exec, app-server; the desktop app runs one as well)."""
    import subprocess

    result = subprocess.run(["/usr/bin/pgrep", "-u", str(os.getuid() if uid is None else uid), "-x", "codex"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode not in (0, 1):
        raise RuntimeError("cannot tell whether Codex is running; not rewriting native config")
    return sorted(int(pid) for pid in result.stdout.split())


def _publish_claimed(path, reviewed, decide):
    """Claim config.toml by renaming it away, edit the held bytes, publish with a no-clobber link.

    The rename is atomic, so the held file is exactly what was live at that instant and no earlier write is lost.
    The publish is `os.link`, which fails if anyone created config.toml while we held it: their file stays and
    ours is dropped. Any failure before publishing puts the held file back the same no-clobber way; if a file is
    already there it is kept and the held copy stays at its claim path, named in the error. Nothing is overwritten.
    Returns the published bytes.
    """
    import tomllib

    held = path.with_name(f"{path.name}.pulse-install-{os.getpid()}")
    if os.path.lexists(held):
        raise ValueError(f"an earlier installation claim is still at {held}")
    os.rename(path, held)
    temp = None
    try:
        if held.is_symlink():
            raise ValueError("indirect native configuration path")
        raw = held.read_bytes()
        # 审过的是 notify 这一项：认领到的字节若与审过的不同（别的写者在读与认领之间写过），notify 的值须没变
        if raw != reviewed and tomllib.loads(raw.decode()).get("notify") != tomllib.loads(reviewed.decode()).get("notify"):
            raise ValueError("native notify config changed after review")
        after = _notify_edit(raw, decide)
        fd, temp = tempfile.mkstemp(prefix=".request-purpose-", dir=path.parent)
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), held.stat().st_mode & 0o777)
            out.write(after); out.flush(); os.fsync(out.fileno())
    except BaseException as exc:
        if temp is not None:
            Path(temp).unlink(missing_ok=True)
        try:
            os.link(held, path)
        except FileExistsError:
            raise RuntimeError(f"another writer created config.toml during installation; its file is kept and the "
                               f"claimed copy stays at {held}") from exc
        held.unlink()
        raise
    try:
        os.link(temp, path)
    except FileExistsError:
        Path(temp).unlink(missing_ok=True)
        held.unlink()
        raise RuntimeError("another writer replaced config.toml during installation; its file is kept, notify was "
                           "not installed: retry when Codex is idle") from None
    Path(temp).unlink()
    held.unlink()
    return after


def _rewrite_notify(home, expected_config_sha256, decide):
    """Replace only the top-level `notify` setting of ~/.codex/config.toml, once, while Codex is not running.

    Codex rewrites the whole file (model, trust, features) with no lock we can share, and no config layer that
    could carry notify is writable without root, so this file is the one place to edit. A file whose parsed
    `notify` already is the wanted value is left alone (no digest or process check). Otherwise the read must match
    the reviewed hash and no Codex process of this account may run (refuse; the caller retries when idle). The
    write itself is arbitrated by the file system (_publish_claimed): rename-away claim, no-clobber link publish,
    so a writer that slips in is never overwritten. A Codex that started meanwhile is only reported
    (`codex_started_during_install`), never repaired.
    """
    import tomllib

    path = home / ".codex/config.toml"
    state = home / ".local/state/pulse/stats"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = state / ".request-purpose-install.lock"
    if lock.is_symlink():
        raise ValueError("unsafe installation lock")
    with lock.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = _bytes(path)
        if original is None:
            raise ValueError("native notify config is missing")
        if _notify_edit(original, decide) == original:
            return {"changed": False, "notify": tomllib.loads(original.decode()).get("notify"),
                    "configuration_sha256": sha(original)}
        if sha(original) != expected_config_sha256:
            raise ValueError("native notify config changed after review")
        if _codex_pids():
            raise RuntimeError("Codex is running and rewrites config.toml; retry when no Codex process of this "
                               "account runs (quit the Codex app and sessions)")
        after = _publish_claimed(path, original, decide)
        # 只报告：期间启动的 Codex 之后可能按旧内容整份重写，调用方据此复查 notify，这里不修补
        return {"changed": True, "notify": tomllib.loads(after.decode()).get("notify"),
                "configuration_sha256": sha(after), "codex_started_during_install": _codex_pids()}


def install_notify(home, runtime, python, revision, *, expected_config_sha256):
    """Put the session-parent recorder in front of Codex's `notify` program (ComputeCost session_parent).

    An existing notify program keeps running after it (`--then <program…>`, same payload). Accept a staged
    immutable release selected as current. The setting names the fixed entry file NOTIFY_ENTRY, copied here
    from that release: a running Codex keeps the argv it read at start, so the entry must outlive any Stats
    rollback; it reads the recorder from the selected release and still runs the previous program when the
    recorder is missing or fails. Do not change hooks, trust, MCP servers, the source registry or usage.
    """
    home, runtime, python = Path(home), Path(runtime), Path(python)
    _staged_tool(home, runtime, python, revision, {
        NOTIFY_SCRIPT, "ComputeCost/pulse_compute_cost/session_parent.py",
    }, "notify recorder")
    selector = home / ".local/share/pulse/stats/current"
    if not selector.is_symlink() or selector.resolve() != runtime:
        raise ValueError("staged release must be the selected runtime")
    head = _notify_head(home, python)
    entry = home / NOTIFY_ENTRY
    if entry.is_symlink() or (entry.exists() and entry.resolve() != entry):
        raise ValueError("unsafe native notify entry path")
    source = (runtime / NOTIFY_SCRIPT).read_bytes()
    entry_changed = _bytes(entry) != source
    if entry_changed:
        _atomic(entry, source, 0o600)
    if _bytes(entry) != source:
        raise RuntimeError("native notify entry readback differs")

    def decide(existing):
        if existing is None:
            return head
        if existing[:len(head)] == head:
            return existing
        wrapped = _wrapped_recorder(existing, head)
        if wrapped is not None:
            # 已装上，不重装、不再包一层。原值里记录器之后若接的正是外层这个程序（`--then` 后与 `--previous-notify`
            # 之前的参数逐项相同），它每轮会跑两次：外层自己跑一次，记录器再调一次。去掉里面这一次，外层照常转交记录器
            index, inner = wrapped
            if inner == [*head, "--then", *existing[:index]]:
                return [*existing[:index], PREVIOUS_NOTIFY, json.dumps(head, ensure_ascii=False),
                        *existing[index + 2:]]
            return existing
        if any(Path(item).name == "codex-notify.py" for item in existing):
            raise ValueError("native notify recorder is already configured differently")
        return [*head, "--then", *existing]
    return {"status": "configured_pending_native_invocation", "source_revision": revision,
            "entry": str(entry), "entry_changed": entry_changed,
            **_rewrite_notify(home, expected_config_sha256, decide)}


def uninstall_notify(home, python, *, expected_config_sha256):
    """Rollback: restore the notify program that ran before the recorder (or none).

    The entry file stays: Codex processes started before this still run it, and it still hands over to the
    previous program."""
    home, python = Path(home), Path(python)
    head = _notify_head(home, python)

    def decide(existing):
        wrapped = _wrapped_recorder(existing, head) if existing is not None else None
        if wrapped is not None:
            # 记录器包在别的程序的 `--previous-notify` 里：换回记录器之后的原程序；没有、或正是外层自己，就去掉这一对参数
            index, inner = wrapped
            if inner[len(head):len(head) + 1] not in ([], ["--then"]):
                raise ValueError("native notify recorder is not configured here")
            rest, outer = inner[len(head) + 1:], existing[:index]
            if not rest or rest == outer:
                return [*outer, *existing[index + 2:]] or None
            return [*outer, PREVIOUS_NOTIFY, json.dumps(rest, ensure_ascii=False), *existing[index + 2:]]
        if existing is None or existing[:len(head)] != head or existing[len(head):len(head) + 1] not in ([], ["--then"]):
            raise ValueError("native notify recorder is not configured here")
        return existing[len(head) + 1:] or None
    return {"status": "removed", **_rewrite_notify(home, expected_config_sha256, decide)}
