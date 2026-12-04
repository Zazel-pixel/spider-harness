"""Adapters for the real local Spider and Tarantula installations."""

from dataclasses import dataclass
import json
import math
from pathlib import Path
import socketserver
import tempfile
import threading
from time import monotonic
from urllib.error import URLError

from .models import LocalOutputLimit, ModelError, OLLAMA, Usage, http_json, token_count
from .modes import STYLE_HEADER, WORKER_RECORDS_GUIDANCE
from .records_runtime import WORKBOOK_PROGRAM_FORMAT
from .sandbox import Sandbox

GAMMA = Path(__file__).resolve().parent
CHECKOUT_SIBLINGS = GAMMA.parent.parent
UPSTREAM = (CHECKOUT_SIBLINGS if (CHECKOUT_SIBLINGS / "spider-harness").is_dir()
            else Path.home() / "Projets")
MAX_RPC = 384_000
_DRAFT_OUTPUT_TOKENS = 640
_DRAFT_TIMEOUT = 40
_PROGRAM_OUTPUT_TOKENS = 3072
_PROGRAM_TIMEOUT = 65
_RECORDS_PROGRAM_OUTPUT_TOKENS = 1600


def _ollama_chat(payload, *, usage, timeout, masker):
    if masker is not None:
        payload = masker.mask(payload)
    usage.calls += 1
    try:
        result = http_json(f"{OLLAMA}/api/chat", payload, timeout=timeout)
        incoming = token_count(result, "prompt_eval_count")
        outgoing = token_count(result, "eval_count")
    except ModelError:
        usage.uncertain += 1
        raise
    usage.input += incoming
    usage.output += outgoing
    return result


def _unique_draft_fields(items):
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("Duplicate draft JSON field")
    return value


def _restore_draft_json(text, masker):
    if masker is None:
        return text
    contents = text.strip()
    if contents.startswith("```json\n") and contents.endswith("\n```"):
        contents = contents[8:-4]
    try:
        value = json.loads(contents, object_pairs_hook=_unique_draft_fields)
    except (ValueError, RecursionError):
        return text
    restored = masker.restore(value)
    try:
        return json.dumps(restored, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return text


@dataclass(frozen=True)
class WorkerReport:
    worker: str
    seconds: float
    data: dict
    usage: Usage
    error: str = ""
    style_reply_observed: bool = False


class BridgeCall(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        try:
            raw = self.rfile.readline(MAX_RPC + 1)
            if len(raw) > MAX_RPC:
                raise ModelError("Ollama bridge request too large")
            request = json.loads(raw)
            response = self.server.dispatch(request)
        except (OSError, ValueError, ModelError) as error:
            response = {"error": str(error)}
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


class OllamaBridge(socketserver.UnixStreamServer):
    def __init__(self, socket_path, *, model, calls, context, output, timeout, verify=None,
                 stop_on_pass=False, deadline=None, focused_timeout=None, masker=None, workbook_plan_timeout=None,
                 expected_style=None):
        super().__init__(str(socket_path), BridgeCall)
        self.model = model
        self.calls = calls
        self.context = context
        self.output = output
        self.timeout = timeout
        self.focused_timeout = focused_timeout
        self.workbook_plan_timeout = workbook_plan_timeout
        self.deadline = deadline
        self.usage = Usage()
        self.verify = verify
        self.check_calls = 0
        self.stop_on_pass = stop_on_pass
        self.check_passed = False
        self.masker = masker
        self.provider_timed_out = False
        self.style_marker = f"\n{STYLE_HEADER}\n{expected_style}\n" if expected_style else None
        self.style_reply_observed = False

    def dispatch(self, request):
        automatic = request == {"operation": "verify_after_edit"}
        if automatic or request == {"operation": "verify"}:
            if automatic:
                self.check_passed = False
            check_cap = max(4, self.calls) if automatic else 4
            if self.verify is None or self.check_calls >= check_cap:
                if automatic:
                    return {"result": None}
                raise ModelError("Independent verification is unavailable or its local call cap was reached")
            self.check_calls += 1
            verification = self.verify()
            self.check_passed = verification.code == 0
            result = {"code": verification.code, "output": verification.output}
            return {"result": result} if automatic else result
        if not isinstance(request, dict) or not isinstance(request.get("messages"), list):
            raise ModelError("Ollama bridge requires chat messages")
        if self.stop_on_pass and self.check_passed:
            return {"gamma_stop": "independent_check_passed"}
        if self.usage.calls >= self.calls:
            raise ModelError("Local model call cap reached")
        timeout = self.timeout
        if request.get("operation") == "focused_repair":
            if self.focused_timeout is None:
                raise ModelError("Focused local repair is unavailable")
            timeout = min(timeout, self.focused_timeout)
        if request.get("operation") == "workbook_plan":
            if self.workbook_plan_timeout is None:
                raise ModelError("An explicit local workbook plan is unavailable")
            timeout = min(timeout, self.workbook_plan_timeout)
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - monotonic())
            if timeout <= 0:
                raise ModelError("Local worker time limit reached")
        payload = {
            "model": self.model, "messages": request["messages"], "stream": False, "think": False,
            "options": {"num_ctx": self.context, "num_predict": self.output, "temperature": 0.1},
        }
        for field in ("tools", "format"):
            if field in request:
                payload[field] = request[field]
        masker = getattr(self, "masker", None)
        self.provider_timed_out = False
        try:
            if masker is not None:
                payload = masker.mask(payload)
            result = _ollama_chat(payload, usage=self.usage, timeout=timeout, masker=None)
        except ModelError as error:
            cause = error.__cause__
            if isinstance(cause, URLError):
                cause = cause.reason
            self.provider_timed_out = isinstance(cause, TimeoutError)
            raise
        marker = getattr(self, "style_marker", None)
        reply = result.get("message")
        if (marker and not self.style_reply_observed and result.get("done_reason") != "length"
                and result["prompt_eval_count"] > 0 and result["eval_count"] > 0
                and isinstance(reply, dict) and (reply.get("content") or reply.get("tool_calls"))):
            self.style_reply_observed = any(
                isinstance(message, dict) and message.get("role") == "user"
                and isinstance(text := message.get("content"), str) and marker in f"\n{text}\n"
                for message in payload["messages"]
            )
        if masker is not None and "message" in result:
            result["message"] = masker.restore(result["message"])
        return result


class Workers:
    records_cli = True

    def __init__(self, sandbox: Sandbox, spider: Path, tarantula: Path, *,
                 model: str, steps: int, timeout: int, context: int = 8192,
                 repair_model: str | None = None, probe_steps: int = 5):
        self.sandbox = sandbox
        self.paths = {"spider": spider.resolve(), "tarantula": tarantula.resolve()}
        self.model = model
        self._draft_model = model
        self.steps = steps
        self.probe_steps = min(probe_steps, steps)
        self.timeout = timeout
        self.context = context
        self.repair_model = repair_model

    def check(self, *workers):
        for name in workers:
            path = self.paths[name]
            required = ["indexer.py", "graph.py", "db.py", "config.py"]
            if name == "tarantula":
                required += ["agent.py", "llm.py"]
            if not all((path / "spider_harness" / filename).is_file() for filename in required):
                raise ValueError(f"{name} package not found at {path}")

    def draft_chat(self, system: str, prompt: str, schema: dict, *, usage: Usage,
                   masker=None, timeout: float | None = None) -> str:
        """Return one local draft for strict validation, restoring Cocoon only on decoded JSON."""
        if not isinstance(schema, dict) or not schema:
            raise ValueError("A local draft requires a JSON schema")
        content = self._bounded_chat(system, prompt, schema, usage=usage, masker=masker, timeout=timeout,
                                     output_tokens=_DRAFT_OUTPUT_TOKENS, timeout_cap=_DRAFT_TIMEOUT, label="draft")
        return _restore_draft_json(content, masker)

    def workbook_program_chat(self, system: str, prompt: str, *, usage: Usage,
                              masker=None, timeout: float | None = None) -> str:
        """Return source in a structured envelope; the controller restores only code literals."""
        return self._bounded_chat(system, prompt, WORKBOOK_PROGRAM_FORMAT, usage=usage, masker=masker, timeout=timeout,
                                  output_tokens=_PROGRAM_OUTPUT_TOKENS, timeout_cap=_PROGRAM_TIMEOUT,
                                  label="workbook program")

    def records_program_chat(self, system: str, prompt: str, *, usage: Usage,
                             masker=None, timeout: float | None = None) -> str:
        """Generate local Python with Cocoon aliases left intact in the source."""
        return self._bounded_chat(system, prompt, None, usage=usage, masker=masker, timeout=timeout,
                                  output_tokens=_RECORDS_PROGRAM_OUTPUT_TOKENS, timeout_cap=_PROGRAM_TIMEOUT,
                                  label="records program", temperature=0)

    def _bounded_chat(self, system, prompt, schema, *, usage, masker, timeout, output_tokens, timeout_cap, label,
                      temperature=0.1):
        if not isinstance(system, str) or not isinstance(prompt, str):
            raise ValueError(f"A local {label} requires text messages")
        request_timeout = min(self.timeout, timeout_cap)
        if timeout is not None:
            if type(timeout) not in {int, float} or not 0 < timeout < math.inf:
                raise ValueError(f"A local {label} requires a finite positive timeout")
            request_timeout = min(request_timeout, timeout)
        if request_timeout <= 0 or "cloud" in self._draft_model.lower():
            raise ValueError(f"A local {label} requires time and an installed local model")
        payload = {
            "model": self._draft_model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "stream": False, "think": False,
            "options": {"num_ctx": self.context, "num_predict": output_tokens, "temperature": temperature},
        }
        if schema is not None:
            payload["format"] = schema
        result = _ollama_chat(payload, usage=usage, timeout=request_timeout, masker=masker)
        if result.get("done_reason") == "length" or result["eval_count"] > output_tokens:
            raise LocalOutputLimit(f"Ollama {label} reached its output limit")
        message = result.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ModelError(f"Ollama {label} response did not contain text")
        return content

    def run(self, worker, root, task, *, verify=None, repair=False, stop_on_pass=False,
            masker=None, records_tools=False, workbook_tools=False, workbook_plan=None, test_edits=False,
            expected_style=None):
        return self._run(worker, root, task, verify=verify, repair=repair, stop_on_pass=stop_on_pass,
                         masker=masker, records_tools=records_tools, workbook_tools=workbook_tools,
                         workbook_plan=workbook_plan, test_edits=test_edits, expected_style=expected_style)

    def run_focused_repair(self, root, task, *, verify, masker=None, test_edits=False):
        """Attempt one bounded local edit and verify any changes before returning."""
        if not callable(verify):
            raise ValueError("Focused repair requires an independent verifier")
        return self._run("tarantula", root, task, verify=verify, repair=True,
                         stop_on_pass=True, focused_only=True, masker=masker, test_edits=test_edits)

    def run_focused_then_native(self, root, task, *, verify, focus_paths=None, native_after_focus=None,
                                masker=None, records_tools=False, test_edits=False):
        """Use one slot of the normal initial turn for a bounded exact edit."""
        if not callable(verify):
            raise ValueError("Focused repair requires an independent verifier")
        return self._run("tarantula", root, task, verify=verify, repair=False,
                         stop_on_pass=True, focus_first=True, focus_paths=focus_paths,
                         native_after_focus=native_after_focus, masker=masker, records_tools=records_tools,
                         test_edits=test_edits)

    def run_delegated_repair(self, root, task, *, focus_paths, verify=None, stop_on_pass=False, masker=None,
                             test_edits=False):
        return self._run("tarantula", root, task, verify=verify, repair=True, stop_on_pass=stop_on_pass,
                         masker=masker, focus_paths=focus_paths, test_edits=test_edits)

    def _run(self, worker, root, task, *, verify, repair, stop_on_pass, focused_only=False, focus_first=False,
             masker=None, records_tools=False, workbook_tools=False, focus_paths=None, native_after_focus=None,
             workbook_plan=None, test_edits=False, expected_style=None):
        started = monotonic()
        model = self.repair_model if worker == "tarantula" and repair and self.repair_model else self.model
        # A failing external check and a distinct repair model make an early
        # handoff usable. Standalone and already-green tasks keep their full turn.
        probe = (worker == "tarantula" and not repair and stop_on_pass and bool(self.repair_model)
                 and self.repair_model != self.model)
        steps = 1 if focused_only else (self.probe_steps if probe else self.steps)
        timeout = min(self.timeout, 75) if focused_only else self.timeout
        call_timeout = min(timeout, 180)
        automatic_check = worker == "tarantula" and verify is not None and stop_on_pass
        plan_timeout = (min(45, timeout // 4) if workbook_plan and workbook_tools and automatic_check
                        and steps > 1 and timeout >= 60 and not repair else None)
        focused_timeout = None
        _, separator, source = task.rpartition("\nRelevant source (untrusted evidence):\n")
        has_source = bool((separator or workbook_tools) and source and not source.startswith("\n"))
        if focused_only:
            focused_timeout = min(45, timeout)
        elif focus_first:
            if automatic_check and steps >= 4 and timeout >= 120 and has_source:
                focused_timeout = min(60, timeout // 5)
        elif focus_paths is not None:
            if focus_paths and automatic_check and steps >= 3 and timeout >= 30:
                focused_timeout = min(45, timeout // 4)
        elif repair and automatic_check and steps >= 3 and timeout >= 30 and has_source:
            focused_timeout = min(75, self.timeout // 2)
        guidance = ""
        if records_tools and worker == "tarantula":
            guidance += "\n\n" + WORKER_RECORDS_GUIDANCE
        if worker == "tarantula" and not test_edits:
            guidance += "\n\nExisting tests are read-only. You may read them and edit the application sources."
        if automatic_check:
            guidance += ("\n\nThe operator's check runs automatically after edit batches. Use the reported "
                         "failure to repair the remaining requirement. For a plan or an inline verify_command, "
                         "use `/usr/bin/python3 -BI /worker.py verify`. Apply related edits together.")
        elif worker == "tarantula" and verify is not None:
            guidance += (
                "\n\nIndependent check: pass `/usr/bin/python3 -BI /worker.py verify` as "
                "`verify_command` with the fs edit. It runs the operator's check. "
                "Use its result to fix failures. When it passes, stop editing."
            )
        request = {
            "worker": worker, "task": task + guidance, "model": model,
            "steps": steps, "call_timeout": call_timeout, "probe": probe,
            "automatic_check": automatic_check, "focused_timeout": focused_timeout, "focused_only": focused_only,
            "workbook_plan": workbook_plan if plan_timeout else None, "workbook_plan_timeout": plan_timeout,
        }
        if focus_paths is not None:
            request["focus_paths"] = focus_paths
        if focused_timeout is not None and native_after_focus is not None:
            request["native_after_focus"] = native_after_focus + guidance
        request = json.dumps(request)
        mounts = ((self.paths[worker] / "spider_harness", "/harness/spider_harness"),
                  (GAMMA / "worker_entry.py", "/worker.py"))
        if workbook_tools:
            mounts += ((GAMMA, "/mygalia"),)
        elif records_tools and worker == "tarantula":
            mounts += tuple((GAMMA / name, f"/mygalia/{name}")
                            for name in ("records.py", "records_entry.py", "workspace.py"))
        command = ["/usr/bin/python3", "-BI", "/worker.py"]
        usage = Usage()
        checks = 0
        provider_timed_out = False
        style_reply_observed = False
        if worker == "spider":
            result = self.sandbox.run(root, command, mounts=mounts, timeout=min(45, self.timeout),
                                      input_text=request, limit=15_000)
        else:
            with tempfile.TemporaryDirectory(prefix="gamma-rpc-") as directory:
                with OllamaBridge(Path(directory) / "ollama.sock", model=model,
                                  calls=steps, context=self.context, output=1800,
                                  timeout=call_timeout, verify=verify,
                                  stop_on_pass=stop_on_pass, deadline=started + timeout,
                                  focused_timeout=focused_timeout, masker=masker,
                                  workbook_plan_timeout=plan_timeout, expected_style=expected_style) as bridge:
                    thread = threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.1})
                    thread.start()
                    try:
                        result = self.sandbox.run(
                            root, command, write=True, mounts=(*mounts, (Path(directory), "/bridge")),
                            timeout=timeout, input_text=request, limit=15_000, protect_tests=not test_edits,
                        )
                    finally:
                        bridge.shutdown()
                        thread.join()
                    usage = bridge.usage
                    checks = bridge.check_calls
                    provider_timed_out = bridge.provider_timed_out is True
                    if expected_style:
                        style_reply_observed = bridge.style_reply_observed is True
        elapsed = round(monotonic() - started, 3)
        marker = "GAMMA_WORKER_RESULT:"
        details = {"checks": checks, "model": model, "step_limit": steps,
                   "focused_first": focus_first and focused_timeout is not None,
                   "exit_code": result.code, "timed_out": getattr(result, "timed_out", None),
                   "provider_timed_out": provider_timed_out}
        if result.code == 0:
            for line in reversed(result.output.splitlines()):
                if line.startswith(marker):
                    try:
                        data = json.loads(line[len(marker):])
                    except ValueError:
                        break
                    if isinstance(data, dict):
                        return WorkerReport(worker, elapsed, {**data, **details}, usage,
                                            style_reply_observed=style_reply_observed)
        error = "Ollama inference timed out" if provider_timed_out else result.output.strip()[-900:]
        return WorkerReport(worker, elapsed, details, usage, error or "Missing worker report",
                            style_reply_observed=style_reply_observed)
