"""MCP stdio server for the SolidWorks CAD kernel.

The server speaks the same JSON-RPC 2.0 protocol, tool names and result shapes
as the SolidCraft MCP server, so the existing bridges, SSE stream, checkpoints
and resume logic keep working.  It owns the document lifecycle (``new_design``,
``open``, ``save``, ``export``) and exposes the modeling/verification subset
implemented in :mod:`solidworks_commands`.

Errors use the shared ``ERROR:`` convention.  An unsupported command is
reported as an MCP tool error with ``review_required: true``; geometry is never
approximated.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from solidworks_api import (
    ADAPTER_VERSION,
    KERNEL,
    SolidWorksDocument,
    SolidWorksError,
    SolidWorksSession,
    SolidWorksUnavailable,
)
from solidworks_commands import (
    CommandContext,
    CommandError,
    UnsupportedCommand,
    UnknownCommand,
    capabilities,
    describe_command,
    execute_step,
    list_commands,
    supported_command_ids,
)

SERVER_NAME = "solidworks-mcp"
PROTOCOL_VERSION = "2024-11-05"

#: SolidCraft tools the bridges may still call that have no SolidWorks analogue.
_SOLIDCRAFT_ONLY_TOOLS = {
    "compare_picture": "image comparison is a SolidCraft-only tool in this scaffold",
}

#: Native SolidWorks document formats accepted by `save`.
_NATIVE_SAVE_SUFFIXES = {".sldprt", ".sldasm"}

#: Formats accepted by `export`.  Native suffixes are saved as a copy so the
#: open document remains the original; STEP suffixes use the same SaveAs path.
_EXPORT_SUFFIXES = {".step", ".stp", *_NATIVE_SAVE_SUFFIXES}

#: Tools that touch the COM document; they run on the session's STA worker thread.
_DOCUMENT_TOOLS = {
    "batch",
    "execute",
    "measure",
    "inspect_design",
    "body_topology",
    "save",
    "export",
    "validate",
}

_SKILL = """# SolidWorks modeling (SolidFlow adapter)

You are driving SolidWorks 2026 through the SolidWorks kernel.  SolidCraft
remains the default kernel; use this backend only when it was selected.

Units and coordinates
- Every length is millimetres, every angle is degrees, Z is up.
- Sketch planes: XY (sketch x=+X, y=+Y), XZ (sketch x=+X, y=-Z), YZ
  (sketch x=+Y, y=+Z).  `offset` moves along the plane normal.
- Expressions may name parameters and use units: `"L/2 - inset"`, `"2 in"`.

Supported commands (W1/W2 subset)
- `parameters.add`, `parameters.change`, `set_parameter`, `parameters.list`
- `sketch.create`, `sketch.line`, `sketch.circle.center`,
  `sketch.rectangle.two_point`, `sketch.rectangle.center`, `sketch.point`,
  `sketch.dimension`, `sketch.draw.dimensioned`, `sketch.finish`,
  `sketch.solve`, `sketch.inspect`
- `solid.extrude` (new/join/cut/auto; positive/negative/symmetric; through_all)
- `solid.fillet`, `solid.chamfer`
- `assembly.add_component` (open an assembly with `new_design {"type":"assembly"}` first)
- `assembly.mate.coincident`, `assembly.mate.concentric`, `assembly.mate.distance`
  (deterministic topology/named-entity selectors only; ambiguous picks fail `review_required`)
- `macro.run` (or the `run_macro` tool) for trusted local `.swp`/`.swb` macros only;
  disabled unless `SOLIDWORKS_ALLOW_MACROS=1` and the path is inside an allowed root
  (`output/`, `macros/`, or `SOLIDWORKS_MACRO_ROOTS`). Never pass a macro path
  derived from a drawing or PDF.

Anything else (loft, sweep, hole wizard, shell, patterns, surfaces, freeform)
fails with `not supported by the SolidWorks backend` and is marked
`review_required`.  Do not replace an unsupported feature with a rough box.

Assemblies: each component stays a separate closed body; never merge bonded
components. Verify body count and contact with `measure` and `inspect_design`
before saving `.sldasm` and exporting `.step`.

Screenshots are supported via `screenshot` (saves the current view as PNG).
`export_replay` writes a deterministic JSON command log for the current design.

Workflow
1. `new_design` or `open`, then `inspect_design`.
2. Add parameters, create one sketch, dimension it (`sketch.solve` should report
   `fully_constrained: true`), finish it, then extrude.
3. Run `measure {}` after every feature.  A cut that leaves the volume unchanged
   has missed, even when the feature reported success.
4. Fillets and chamfers select edges by world point; use `body_topology` when a
   pick is not obvious.
5. `save` writes a native document (`.sldprt` for a part, `.sldasm` for an
   assembly); `export` writes `.step`/`.stp` or a native copy (`.sldprt` or
   `.sldasm`).

Verification
- `measure` returns `{total: {volume_mm3}, bodies: [{volume_mm3, closed, bbox}],
  surfaces: [], closed, whats_wrong}`.
- Surface bodies are listed separately and are never reported as closed solids.
- `capabilities` returns the adapter version, the command set with each command's tier,
  params and needs, and a fingerprint; `list_commands` reports the same fingerprint.
"""


def _json_text(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))

_LOG_PATH = os.environ.get("SOLIDWORKS_MCP_LOG", "").strip()


def _log(message: str) -> None:
    line = f"[solidworks-mcp] {message}"
    print(line, file=sys.stderr, flush=True)
    if _LOG_PATH:
        try:
            Path(_LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
            with open(_LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


class SolidWorksServer:
    """Protocol-independent MCP server core (easy to unit test)."""

    def __init__(self, session: Any = None,
                 session_factory: Optional[Callable[[], Any]] = None) -> None:
        self._session = session
        self._session_factory = session_factory
        self._doc: Optional[Any] = None
        self._context: Optional[CommandContext] = None
        self._stopped = False
        self._document_type = "part"
        self._command_history: List[Dict[str, Any]] = []

    # -- session/document --------------------------------------------------
    def _get_session(self) -> Any:
        if self._session is None:
            factory = self._session_factory or SolidWorksSession
            self._session = factory()
            version = getattr(self._session, "version", "") or "unknown"
            _log(f"session ready kernel={KERNEL} adapter={ADAPTER_VERSION} solidworks={version}")
        return self._session

    def _new_context(self) -> CommandContext:
        if self._doc is None:
            raise SolidWorksError("no design is open; call new_design or open first")
        self._context = CommandContext(self._doc, session=self._get_session())
        return self._context

    def _context_or_new(self) -> CommandContext:
        if self._context is None:
            return self._new_context()
        return self._context

    @property
    def document(self) -> Any:
        return self._doc

    # -- tools -------------------------------------------------------------
    def tool_specs(self) -> List[Dict[str, Any]]:
        def schema(properties: Optional[Dict[str, Any]] = None,
                   required: Optional[Iterable[str]] = None) -> Dict[str, Any]:
            item: Dict[str, Any] = {"type": "object", "properties": properties or {}}
            if required:
                item["required"] = list(required)
            return item

        return [
            {"name": "new_design", "description": "Create a new SolidWorks part or assembly.",
             "inputSchema": schema({"template": {"type": "string"},
                                    "type": {"type": "string", "enum": ["part", "assembly"]}})},
            {"name": "open", "description": "Open an existing SolidWorks part or assembly.",
             "inputSchema": schema({"path": {"type": "string"}}, ["path"])},
            {"name": "save", "description": "Save the open document as .sldprt or .sldasm.",
             "inputSchema": schema({"path": {"type": "string"}}, ["path"])},
            {"name": "export", "description": "Export the open document as STEP (.step/.stp) or native (.sldprt/.sldasm).",
             "inputSchema": schema({"path": {"type": "string"}}, ["path"])},
            {"name": "close_design", "description": "Close the adapter-owned part.",
             "inputSchema": schema()},
            {"name": "batch", "description": "Run SolidCraft commands in order, all-or-nothing.",
             "inputSchema": schema({
                 "commands": {"type": "array", "items": {"type": "object"}},
                 "verbose": {"type": "boolean"},
                 "rollback": {"type": "boolean"},
             }, ["commands"])},
            {"name": "execute", "description": "Run one command step.",
             "inputSchema": schema({"command": {"type": "string"},
                                    "params": {"type": "object"}}, ["command"])},
            {"name": "measure", "description": "Measure bodies, volume, bbox and closed state.",
             "inputSchema": schema({"summary": {"type": "boolean"}})},
            {"name": "inspect_design", "description": "Inspect features, bodies and surfaces.",
             "inputSchema": schema({"measure": {"type": "boolean"},
                                    "sketches": {"type": "boolean"}})},
            {"name": "body_topology", "description": "List bodies and faces; cylinders carry axis data.",
             "inputSchema": schema({"body": {"type": "string"},
                                    "faces": {"type": "string"}})},
            {"name": "list_commands", "description": "List translated commands.",
             "inputSchema": schema({"filter": {"type": "string"}})},
            {"name": "describe_command", "description": "Describe one command id.",
             "inputSchema": schema({"id": {"type": "string"}}, ["id"])},
            {"name": "capabilities",
             "description": "Report the adapter version, SolidWorks version and supported command set.",
             "inputSchema": schema()},
            {"name": "skill_reference", "description": "Return the SolidWorks modeling guide.",
             "inputSchema": schema({"skill": {"type": "string"}})},
            {"name": "validate", "description": "Check that a closed solid exists.",
             "inputSchema": schema()},
            {"name": "run_macro",
             "description": "Run a trusted local SolidWorks macro (.swp/.swb); requires SOLIDWORKS_ALLOW_MACROS=1 and an allowed path.",
             "inputSchema": schema({"path": {"type": "string"},
                                    "module": {"type": "string"},
                                    "procedure": {"type": "string"},
                                    "timeout_s": {"type": "number"}}, ["path"])},
            {"name": "export_replay",
             "description": "Write a deterministic JSON replay of the commands executed on the current design.",
             "inputSchema": schema({"path": {"type": "string"}}, ["path"])},
            {"name": "screenshot", "description": "Capture the current view as a PNG image.",
             "inputSchema": schema({"view": {"type": "string"},
                                    "width": {"type": "integer"},
                                    "height": {"type": "integer"}})},
        ]

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        arguments = dict(arguments or {})
        name = str(name)
        try:
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                if name in _SOLIDCRAFT_ONLY_TOOLS:
                    raise UnsupportedCommand(
                        f"{name} is not supported by the SolidWorks backend: "
                        f"{_SOLIDCRAFT_ONLY_TOOLS[name]}",
                        review_required=True,
                    )
                raise UnknownCommand(f"unknown tool {name!r}")
            if name in _DOCUMENT_TOOLS:
                payload = self._run_document(handler, arguments)
            else:
                payload = handler(arguments)
            if name == "screenshot" and isinstance(payload, dict) and isinstance(payload.get("content"), list):
                return payload
            return {"content": [{"type": "text", "text": _json_text(payload)}]}
        except _BatchFailure as exc:
            return {"content": [{"type": "text", "text": _json_text(exc.payload)}], "isError": True}
        except UnsupportedCommand as exc:
            return self._error(str(exc), review_required=True)
        except CommandError as exc:
            return self._error(str(exc), review_required=exc.review_required)
        except UnknownCommand as exc:
            return self._error(str(exc))
        except SolidWorksUnavailable as exc:
            return self._error(f"SolidWorks unavailable: {exc}")
        except SolidWorksError as exc:
            return self._error(str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            print(f"[solidworks-mcp] {exc}\n{traceback.format_exc()}", file=sys.stderr)
            return self._error(f"internal adapter error: {exc}")

    @staticmethod
    def _error(message: str, review_required: bool = False) -> Dict[str, Any]:
        payload = {"ok": False, "error": message}
        if review_required:
            payload["review_required"] = True
            payload["finding"] = message
        return {"content": [{"type": "text", "text": _json_text(payload)}], "isError": True}

    def _confine_path(self, raw_path: str, allowed_exts: set[str], label: str) -> str:
        import os
        cand = Path(raw_path).expanduser().resolve()
        if allowed_exts and cand.suffix.lower() not in allowed_exts:
            raise CommandError(f"{label} unsupported extension '{cand.suffix or '(none)'}'")
        env_roots = os.environ.get("SOLIDWORKS_ALLOWED_ROOTS", "").strip()
        if env_roots:
            roots = [Path(r).expanduser().resolve() for r in env_roots.split(os.pathsep) if r.strip()]
        else:
            repo_root = Path(__file__).resolve().parent.parent.parent
            roots = [
                (repo_root / "output").resolve(),
                (repo_root / "frontend" / "uploads").resolve(),
                (Path.cwd() / "output").resolve(),
            ]
        if not any(cand.is_relative_to(root) for root in roots):
            raise CommandError(f"{label} path escapes allowed workspace directories")
        return str(cand)

    # -- lifecycle tools ---------------------------------------------------
    def _tool_new_design(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        session = self._get_session()
        template = arguments.get("template")
        if template:
            template = self._confine_path(str(template).strip(), {".prtdot", ".asmdot"}, "template")
        doc_type = str(arguments.get("type") or "part").strip().lower()
        if doc_type not in ("part", "assembly"):
            raise CommandError(f"Unsupported design type '{doc_type}'; use 'part' or 'assembly'")
        if doc_type == "assembly":
            self._doc = session.new_assembly(template)
        else:
            self._doc = session.new_part(template) if template else session.new_part()
        self._context = CommandContext(self._doc)
        self._document_type = doc_type
        self._command_history = []
        _log(f"new_design type={doc_type} template={template or 'default'}")
        return {"ok": True, "document": getattr(self._doc, "title", ""), "kernel": KERNEL,
                "type": doc_type}

    def _tool_open(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise CommandError("open needs a path")
        safe_path = self._confine_path(path, {".sldprt", ".sldasm"}, "open")
        session = self._get_session()
        opener = getattr(session, "open_document", None)
        if callable(opener):
            self._doc = opener(safe_path)
        elif Path(safe_path).suffix.lower() == ".sldasm" and hasattr(session, "open_assembly"):
            self._doc = session.open_assembly(safe_path)
        else:
            self._doc = session.open_part(safe_path)
        self._context = CommandContext(self._doc)
        self._document_type = ("assembly" if Path(safe_path).suffix.lower() == ".sldasm" else "part")
        self._command_history = []
        _log(f"open path={safe_path}")
        return {"ok": True, "document": getattr(self._doc, "title", ""), "path": safe_path}

    def _tool_save(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise CommandError("save needs a path")
        suffix = Path(path).suffix.lower()
        if suffix not in _NATIVE_SAVE_SUFFIXES:
            raise UnsupportedCommand(
                f"save {suffix or '(no extension)'} is not supported by the SolidWorks "
                "backend yet; use .sldprt or .sldasm"
            )
        safe_path = self._confine_path(path, _NATIVE_SAVE_SUFFIXES, "save")
        saved = self._doc.save(safe_path)
        return {"ok": True, "path": saved, "format": suffix}

    def _tool_export(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise CommandError("export needs a path")
        suffix = Path(path).suffix.lower()
        if suffix not in _EXPORT_SUFFIXES:
            raise UnsupportedCommand(
                f"export {suffix or '(no extension)'} is not supported by the SolidWorks "
                "backend yet; use .step, .sldprt, or .sldasm"
            )
        safe_path = self._confine_path(path, _EXPORT_SUFFIXES, "export")
        exported = self._doc.export(safe_path)
        return {"ok": True, "path": exported, "format": suffix}

    def _tool_close_design(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        session = self._get_session()
        session.close_document()
        self._doc = None
        self._context = None
        self._document_type = "part"
        self._command_history = []
        _log("close_design")
        return {"ok": True, "closed": True}

    def _tool_screenshot(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        import base64
        import os
        import tempfile
        view = str(arguments.get("view") or "iso").strip().lower()
        # Try to set the named view before capturing.
        try:
            named = {"iso": "*Isometric", "top": "*Top", "front": "*Front",
                     "right": "*Right", "back": "*Back", "left": "*Left",
                     "bottom": "*Bottom"}.get(view, "*" + view.title().lstrip("*"))
            self._doc.call(lambda: self._doc.doc.ShowNamedView2(named, -1))
        except Exception:
            pass
        try:
            self._doc.call(lambda: self._doc.doc.ViewZoomToFit())
        except Exception:
            pass
        fd, tmp_path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            saved = self._doc.call(lambda: self._doc.save_as_png(tmp_path))
            if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
                raise SolidWorksError("SolidWorks did not produce a screenshot")
            with open(tmp_path, "rb") as fh:
                data = base64.b64encode(fh.read()).decode("ascii")
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return {"content": [{"type": "image", "data": data,
                            "mimeType": "image/png"}]}

    # -- modeling tools ----------------------------------------------------
    def _tool_batch(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        commands = arguments.get("commands")
        if not isinstance(commands, list) or not commands:
            raise CommandError("batch needs a non-empty commands array")
        verbose = bool(arguments.get("verbose", True))
        rollback = bool(arguments.get("rollback", True))
        context = self._context_or_new()
        snapshot = self._doc.feature_count()
        state = context.snapshot()
        steps: List[Dict[str, Any]] = []
        for index, step in enumerate(commands):
            if not isinstance(step, dict):
                raise CommandError(f"batch step {index} is not an object")
            command_id = str(step.get("command") or "").strip()
            if not command_id:
                raise CommandError(f"batch step {index} has no command")
            try:
                result = execute_step(context, command_id, step.get("params"))
            except (CommandError, SolidWorksError) as exc:
                review_req = bool(getattr(exc, "review_required", False))
                rolled_back = False
                if rollback:
                    try:
                        self._doc.abort_sketch()
                        self._doc.rollback(snapshot)
                        context.restore(state)
                        rolled_back = True
                    except SolidWorksError as rollback_error:
                        rolled_back = False
                        if verbose:
                            steps.append({"index": index, "command": command_id,
                                          "rollback_error": str(rollback_error)})
                payload = {
                    "ok": False,
                    "failed": {
                        "index": index,
                        "command": command_id,
                        "error": str(exc),
                        "review_required": review_req,
                        **({"finding": str(exc)} if review_req else {}),
                    },
                    "rolled_back": rolled_back,
                }
                if verbose:
                    payload["steps"] = steps
                raise _BatchFailure(str(exc), payload) from exc
            steps.append(result if verbose else {"command": command_id, "ok": True})
            self._command_history.append({
                "command": command_id,
                "params": dict(step.get("params") or {}),
            })
        if verbose:
            return {"ok": True, "steps": steps, "count": len(steps)}
        return {"ok": True, "count": len(steps)}

    def _tool_execute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        command_id = str(arguments.get("command") or "").strip()
        if not command_id:
            raise CommandError("execute needs a command")
        params = arguments.get("params")
        if params is None and isinstance(arguments.get("arguments"), dict):
            params = arguments.get("arguments")
        context = self._context_or_new()
        snapshot = self._doc.feature_count()
        state = context.snapshot()
        try:
            result = execute_step(context, command_id, params)
            self._command_history.append({
                "command": command_id,
                "params": dict(params or {}),
            })
            return result
        except (CommandError, SolidWorksError):
            try:
                self._doc.abort_sketch()
                self._doc.rollback(snapshot)
                context.restore(state)
            except SolidWorksError:
                pass
            raise

    def _tool_measure(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        return self._doc.measure(summary=bool(arguments.get("summary", False)))

    def _tool_inspect_design(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        return self._doc.inspect(measure=bool(arguments.get("measure", True)))

    def _tool_body_topology(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        return self._doc.body_topology(arguments.get("body"), str(arguments.get("faces") or "all"))

    def _tool_list_commands(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        manifest = self._manifest()
        payload = {"commands": list_commands(arguments.get("filter"))}
        payload.update({
            "kernel": manifest["kernel"],
            "manifest_version": manifest["manifest_version"],
            "fingerprint": manifest["fingerprint"],
            "command_count": manifest["command_count"],
        })
        return payload

    def _tool_describe_command(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return describe_command(str(arguments.get("id") or ""))

    def _tool_capabilities(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._manifest()

    def _manifest(self) -> Dict[str, Any]:
        """Command set for this adapter build; reports the live SolidWorks version if attached."""
        version = ""
        document = self._doc
        session = getattr(document, "session", None) if document is not None else None
        if session is None and self._session is not None:
            session = self._session
        if session is not None:
            version = str(getattr(session, "version", "") or "")
        return capabilities(version)

    def _tool_skill_reference(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return {"skill": "solidworks-modeling",
                "kernel": KERNEL,
                "supported_commands": supported_command_ids(),
                "text": _SKILL}

    def _tool_validate(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._require_document()
        measured = self._doc.measure(summary=True)
        ok = bool(measured.get("closed")) and bool(measured.get("bodies"))
        return {"ok": ok, "closed": bool(measured.get("closed")),
                "bodies": len(measured.get("bodies") or []),
                "surfaces": len(measured.get("surfaces") or []),
                "volume_mm3": (measured.get("total") or {}).get("volume_mm3"),
                "whats_wrong": measured.get("whats_wrong", 0),
                "review_required": not ok}

    def _tool_run_macro(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        context = (self._context if self._context is not None
                   else CommandContext(None, session=self._get_session()))
        return execute_step(context, "macro.run", arguments)

    def _tool_export_replay(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise CommandError("export_replay needs a path")
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        manifest = self._manifest()
        payload = {
            "kernel": KERNEL,
            "adapter_version": ADAPTER_VERSION,
            "manifest_version": manifest.get("manifest_version"),
            "fingerprint": manifest.get("fingerprint"),
            "document_type": self._document_type,
            "command_count": len(self._command_history),
            "commands": list(self._command_history),
        }
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")
        return {"ok": True, "path": str(target), "command_count": len(self._command_history)}

    # -- helpers -----------------------------------------------------------
    def _run_document(self, handler: Callable[[Dict[str, Any]], Any],
                      arguments: Dict[str, Any]) -> Any:
        """Run a document tool on the session's STA worker thread."""
        doc = self._doc
        if doc is None:
            raise SolidWorksError("no design is open; call new_design or open first")
        call = getattr(doc, "call", None)
        if callable(call):
            return call(lambda: handler(arguments))
        return handler(arguments)

    def _require_document(self) -> None:
        if self._doc is None:
            raise SolidWorksError("no design is open; call new_design or open first")

    # -- JSON-RPC ----------------------------------------------------------
    def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(message, dict):
            return _rpc_error(None, -32600, "invalid request")
        method = str(message.get("method") or "")
        request_id = message.get("id")
        if message.get("jsonrpc") != "2.0" or not method:
            return _rpc_error(request_id, -32600, "invalid JSON-RPC request")
        if request_id is None and method.startswith("notifications/"):
            return None
        try:
            if method == "initialize":
                params = message.get("params") or {}
                manifest = self._manifest()
                return _rpc_result(request_id, {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": ADAPTER_VERSION,
                        "kernel": manifest["kernel"],
                        "solidworks_version": manifest["solidworks_version"],
                        "capabilities": {
                            "manifest_version": manifest["manifest_version"],
                            "fingerprint": manifest["fingerprint"],
                            "command_count": manifest["command_count"],
                            "tiers": manifest["tiers"],
                            "commands": sorted(manifest["commands"]),
                        },
                    },
                })
            if method == "ping":
                return _rpc_result(request_id, {})
            if method == "tools/list":
                return _rpc_result(request_id, {"tools": self.tool_specs()})
            if method == "tools/call":
                params = message.get("params") or {}
                name = str(params.get("name") or "")
                result = self.call_tool(name, params.get("arguments") or {})
                return _rpc_result(request_id, result)
            return _rpc_error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:  # pragma: no cover - defensive
            print(f"[solidworks-mcp] {exc}\n{traceback.format_exc()}", file=sys.stderr)
            return _rpc_error(request_id, -32603, f"internal error: {exc}")


class _BatchFailure(CommandError):
    """A batch step failed; carries the full batch reply for the MCP result."""

    def __init__(self, message: str, payload: Dict[str, Any]) -> None:
        super().__init__(message, review_required=bool((payload.get("failed") or {}).get("review_required")))
        self.payload = payload


def _rpc_result(request_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SolidWorks MCP stdio server")
    parser.add_argument("--stdio", action="store_true",
                        help="use stdio JSON-RPC (the only transport; accepted for bridge compatibility)")
    parser.add_argument("--template", help="path to the .prtdot part template")
    parser.add_argument("--hidden", action="store_true", help="start SolidWorks hidden")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="per-COM-call timeout in seconds")
    args = parser.parse_args(argv)

    def factory() -> SolidWorksSession:
        return SolidWorksSession(template=args.template, visible=not args.hidden,
                                 timeout_s=args.timeout)

    server = SolidWorksServer(session_factory=factory)
    print(f"[solidworks-mcp] ready (adapter {ADAPTER_VERSION})", file=sys.stderr, flush=True)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception as exc:
                print(_json_text(_rpc_error(None, -32700, f"parse error: {exc}")), flush=True)
                continue
            if isinstance(message, list):
                responses = [server.handle(item) for item in message]
                responses = [item for item in responses if item is not None]
                if responses:
                    print(_json_text(responses), flush=True)
                continue
            response = server.handle(message)
            if response is not None:
                print(_json_text(response), flush=True)
    finally:
        session = server._session
        if session is not None:
            try:
                session.exit()
            except Exception:
                pass
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(_main())
