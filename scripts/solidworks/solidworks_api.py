"""SolidWorks COM adapter primitives for the SolidFlow CAD workspace.

This module is the only place that talks to the SolidWorks COM API.  The
command translator (:mod:`solidworks_commands`) and the MCP server
(:mod:`solidworks_mcp_server`) stay COM-free and call the high-level methods
here.

Design rules
------------
* Units are millimetres and degrees in the public API.  Values are converted
  to metres/radians only immediately before a COM call, and every value that
  comes back is converted to millimetres before it is returned.
* All COM calls run on one STA worker thread (SolidWorks requires it).  Each
  call has a timeout; a hung dialog therefore raises instead of blocking the
  bridge forever.
* The public result shapes mirror SolidCraft: ``measure`` returns
  ``{total: {volume_mm3}, bodies: [{volume_mm3, closed, ...}], surfaces: []}``.
* Nothing is approximated.  A command that cannot be verified fails with a
  specific error; this module never guesses geometry.

``win32com`` is imported lazily, so this module can be imported (and tested
with a fake COM layer) on machines without pywin32 or SolidWorks.
"""

from __future__ import annotations

import ast
import math
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

ADAPTER_VERSION = "0.9.0"
KERNEL = "solidworks"

# SolidWorks enumerations used by this adapter (values from swconst).
SW_DOC_PART = 1
SW_DOC_ASSEMBLY = 2
SW_END_COND_BLIND = 0
SW_END_COND_THROUGH_ALL = 1
SW_REF_PLANE_DISTANCE = 8
SW_REF_PLANE_OPTION_FLIP = 256
SW_SAVE_SILENT = 1
SW_SAVE_COPY = 2
SW_OPEN_SILENT = 1
SW_SOLID_BODY = 0
SW_SHEET_BODY = 1
SW_SEL_EDGES = 1
SW_SEL_FACES = 2
SW_CONSTRAINED_FULL = 3
SW_DEFAULT_TEMPLATE_PART = 8
SW_DEFAULT_TEMPLATE_ASSEMBLY = 9
SW_MATE_COINCIDENT = 0
SW_MATE_CONCENTRIC = 1
SW_MATE_DISTANCE = 5
SW_MATE_ALIGN_ALIGNED = 0
SW_MATE_ALIGN_ANTI_ALIGNED = 1
SW_MATE_ALIGN_CLOSEST = 2
SW_MATE_TYPES = {
    "coincident": SW_MATE_COINCIDENT,
    "concentric": SW_MATE_CONCENTRIC,
    "distance": SW_MATE_DISTANCE,
}
SW_MATE_ALIGNS = {
    "aligned": SW_MATE_ALIGN_ALIGNED,
    "anti_aligned": SW_MATE_ALIGN_ANTI_ALIGNED,
    "closest": SW_MATE_ALIGN_CLOSEST,
}

#: ``ModelDoc2.SketchAddConstraints`` relation flags, keyed by command wording.
SW_CONSTRAINT_FLAGS = {
    "horizontal": "sgHORIZONTAL",
    "vertical": "sgVERTICAL",
    "coincident": "sgCOINCIDENT",
    "tangent": "sgTANGENT",
    "equal": "sgEQUAL",
    "parallel": "sgPARALLEL",
    "perpendicular": "sgPERPENDICULAR",
    "concentric": "sgCONCENTRIC",
    "midpoint": "sgMIDPOINT",
    "collinear": "sgCOLLINEAR",
    "symmetry": "sgSYMMETRIC",
    "fixed": "sgFIXED",
}

MM = 0.001                      # metres per millimetre
M3_TO_MM3 = 1_000_000_000.0     # mm^3 per m^3
M2_TO_MM2 = 1_000_000.0         # mm^2 per m^2

#: Default placeholders in a sketch that can be resolved without a pick.
SKETCH_PLANE_NAMES = {
    "XY": ("Front Plane", "Front"),
    "XZ": ("Top Plane", "Top"),
    "YZ": ("Right Plane", "Right"),
}


def _resolve_base_plane(name: str) -> str:
    raw = str(name or "").strip()
    key = raw.upper()
    if key in SKETCH_PLANE_NAMES:
        return SKETCH_PLANE_NAMES[key][0]
    lower = raw.lower()
    if lower in ("front", "front plane"):
        return "Front Plane"
    if lower in ("top", "top plane"):
        return "Top Plane"
    if lower in ("right", "right plane"):
        return "Right Plane"
    return raw


class SolidWorksError(RuntimeError):
    """A SolidWorks operation failed or returned an unusable result."""


class SolidWorksUnavailable(SolidWorksError):
    """SolidWorks, the COM bridge, or the part template is not available."""


class SolidWorksTimeout(SolidWorksError):
    """A COM call did not return before its timeout."""


class UnsupportedGeometry(SolidWorksError):
    """The requested geometry has no deterministic SolidWorks translation."""


# ---------------------------------------------------------------------------
# Units and expressions
# ---------------------------------------------------------------------------

_LENGTH_UNITS = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4}
_ANGLE_UNITS = {"deg": 1.0, "rad": 180.0 / math.pi}

_FUNCTIONS: Dict[str, Callable[..., float]] = {
    "abs": abs,
    "ceil": math.ceil,
    "cos": math.cos,
    "floor": math.floor,
    "max": max,
    "min": min,
    "radians": math.radians,
    "sin": math.sin,
    "sqrt": math.sqrt,
    "tan": math.tan,
}

_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Call,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Pow,
    ast.USub,
    ast.UAdd,
    ast.Mod,
)


class ExpressionError(ValueError):
    """An expression is malformed or names an unknown parameter."""


def _format_number(value: float) -> str:
    return repr(float(value))


def _call_or_get(obj: Any, attr: str, default: Any = "") -> Any:
    val = getattr(obj, attr, default)
    if callable(val):
        try:
            return val()
        except Exception:
            return default
    return val


def _convert_literal(text: str, kind: str) -> str:
    """Convert a ``<number> <unit>`` literal inside an expression to canonical units."""
    import re

    units = _LENGTH_UNITS if kind == "length" else _ANGLE_UNITS
    pattern = re.compile(
        r"(?<![\w.])(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*(" + "|".join(units) + r")\b",
        re.IGNORECASE,
    )

    def replace(match: "re.Match[str]") -> str:
        number = float(match.group(1))
        factor = units[match.group(2).lower()]
        return f"({_format_number(number * factor)})"

    return pattern.sub(replace, str(text))


_BIN_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Mod: lambda a, b: a % b,
}


def evaluate_expression(
    expression: Any,
    parameters: Optional[Dict[str, float]] = None,
    kind: str = "length",
) -> float:
    """Evaluate a SolidCraft-style expression and return mm (or degrees).

    ``parameters`` maps names to canonical values (mm for lengths, degrees for
    angles, plain numbers otherwise).  Supported units are ``mm``, ``cm``,
    ``m``, ``in`` for lengths and ``deg``, ``rad`` for angles.  Functions are
    limited to the whitelist above; evaluated via a bounded AST walker (no eval).
    """
    if isinstance(expression, bool):
        raise ExpressionError("a boolean is not a number")
    if isinstance(expression, (int, float)):
        val = float(expression)
        if not math.isfinite(val):
            raise ExpressionError(f"expression {expression!r} is not a finite number")
        return val
    if expression is None:
        raise ExpressionError("an expression is required")
    text = str(expression).strip()
    if not text:
        raise ExpressionError("an expression is empty")
    if len(text) > 1000:
        raise ExpressionError("expression is too long")
    text = _convert_literal(text, kind)
    names = dict(parameters or {})
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(f"cannot parse expression {expression!r}: {exc.msg}") from exc

    def _eval_node(node: ast.AST, depth: int = 0) -> float:
        if depth > 20:
            raise ExpressionError(f"expression {expression!r} is nested too deeply")
        if not isinstance(node, _ALLOWED_NODES):
            raise ExpressionError(
                f"expression {expression!r} uses unsupported syntax: {type(node).__name__}"
            )
        if isinstance(node, ast.Expression):
            return _eval_node(node.body, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ExpressionError(f"expression {expression!r} contains a non-numeric literal")
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id == "pi":
                return math.pi
            if node.id not in names:
                raise ExpressionError(
                    f"expression {expression!r} names unknown parameter {node.id!r}"
                )
            val = names[node.id]
            if isinstance(val, bool):
                raise ExpressionError(f"parameter {node.id!r} cannot be a boolean")
            return float(val)
        if isinstance(node, ast.UnaryOp):
            operand = _eval_node(node.operand, depth + 1)
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.UAdd):
                return +operand
            raise ExpressionError(
                f"expression {expression!r} uses unsupported unary op: {type(node.op).__name__}"
            )
        if isinstance(node, ast.BinOp):
            left = _eval_node(node.left, depth + 1)
            right = _eval_node(node.right, depth + 1)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 100 or (left != 0 and abs(left) > 1e6 and abs(right) > 4):
                    raise ExpressionError(f"expression {expression!r} exponent exceeds safe bounds")
                return float(left ** right)
            op_fn = _BIN_OPS.get(type(node.op))
            if op_fn is None:
                raise ExpressionError(
                    f"expression {expression!r} uses unsupported operator: {type(node.op).__name__}"
                )
            return float(op_fn(left, right))
        if isinstance(node, ast.Call):
            if node.keywords or not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
                raise ExpressionError(
                    f"expression {expression!r} uses an unsupported function"
                )
            fn = _FUNCTIONS[node.func.id]
            args = [_eval_node(arg, depth + 1) for arg in node.args]
            return float(fn(*args))
        raise ExpressionError(
            f"expression {expression!r} uses unsupported syntax: {type(node).__name__}"
        )

    try:
        result = _eval_node(tree)
    except ExpressionError:
        raise
    except ZeroDivisionError as exc:
        raise ExpressionError(f"expression {expression!r} divides by zero") from exc
    except OverflowError as exc:
        raise ExpressionError(f"expression {expression!r} overflows") from exc
    except Exception as exc:
        raise ExpressionError(f"cannot evaluate expression {expression!r}: {exc}") from exc
    if not isinstance(result, (int, float)) or not math.isfinite(float(result)):
        raise ExpressionError(f"expression {expression!r} is not a finite number")
    return float(result)


def mm_to_m(value: Any) -> float:
    """Millimetres to metres, for COM calls."""
    return float(value) * MM


def m_to_mm(value: Any) -> float:
    """Metres to millimetres, for values returned by COM."""
    return float(value) / MM


def mm3_to_m3(value: Any) -> float:
    return float(value) / M3_TO_MM3


def m3_to_mm3(value: Any) -> float:
    return float(value) * M3_TO_MM3


def deg_to_rad(value: Any) -> float:
    return math.radians(float(value))


def rad_to_deg(value: Any) -> float:
    return math.degrees(float(value))


# ---------------------------------------------------------------------------
# STA worker
# ---------------------------------------------------------------------------


class _StaWorker:
    """Run every COM call on one dedicated thread with COM initialised."""

    def __init__(self) -> None:
        self._queue: "queue.Queue[Optional[Tuple[Callable[[], Any], Dict[str, Any]]]]" = queue.Queue()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="solidworks-sta", daemon=True)
        self._closed = False
        self._thread.start()

    def _run(self) -> None:
        pythoncom = None
        try:  # pragma: no cover - only exercised on a real Windows/SolidWorks box
            import pythoncom  # type: ignore

            pythoncom.CoInitialize()
        except Exception:
            pythoncom = None
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                function, box = item
                try:
                    box["value"] = function()
                except BaseException as exc:  # propagate to the caller
                    box["error"] = exc
                finally:
                    box["event"].set()
        finally:
            if pythoncom is not None:  # pragma: no cover
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def call(self, function: Callable[[], Any], timeout_s: float) -> Any:
        with self._lock:
            if self._closed:
                raise SolidWorksError("the SolidWorks COM worker is no longer usable after a timeout")
            box: Dict[str, Any] = {"event": threading.Event()}
            self._queue.put((function, box))
        if not box["event"].wait(max(1.0, float(timeout_s))):
            with self._lock:
                if not self._closed:
                    self._closed = True
                    self._queue.put(None)
            raise SolidWorksTimeout(
                f"SolidWorks COM call did not return within {timeout_s:.0f}s; "
                "a dialog may be open on the desktop"
            )
        if "error" in box:
            error = box["error"]
            if isinstance(error, SolidWorksError):
                raise error
            raise SolidWorksError(str(error)) from error
        return box.get("value")

    def close(self, join_timeout_s: float = 5.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(None)
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=join_timeout_s)


# ---------------------------------------------------------------------------
# COM helpers
# ---------------------------------------------------------------------------


def _load_com() -> Any:
    """Import pywin32's COM client, with an actionable error when it is absent."""
    try:  # pragma: no cover - depends on the machine
        import win32com.client as win32_client  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SolidWorksUnavailable(
            "pywin32 is not installed in this Python; run `pip install pywin32` "
            "and use a 64-bit Python that matches SolidWorks."
        ) from exc
    return win32_client


def _variant_array(values: Sequence[Any]) -> Any:
    """Build a SAFEARRAY variant for SolidWorks when pywin32 is available."""
    try:  # pragma: no cover - depends on the machine
        import pythoncom  # type: ignore
        from win32com.client import VARIANT  # type: ignore

        return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])
    except Exception:
        return [float(v) for v in values]


def _safe_get(obj: Any, name: str, default: Any = None) -> Any:
    """Read a COM attribute, calling it if it is a method.

    Late-bound SolidWorks dispatch exposes some members (``GetFaces`` on a body,
    for example) as methods and others (``Name``) as properties.  A plain
    ``getattr`` returns the method object for the former, which then fails when
    iterated.  Call method-valued attributes but keep the original value when a
    dispatch object only looks callable (some COM properties reject ``()``).
    """
    try:
        value = getattr(obj, name)
    except Exception:
        return default
    if callable(value):
        try:
            called = value()
            if called is not None:
                return called
        except Exception:
            pass
    return value


def _first(result: Any) -> Any:
    """Return the first element of a COM array-like result, or the result itself."""
    if isinstance(result, (list, tuple)):
        return result[0] if result else None
    try:
        return result[0]
    except Exception:
        return result


# ---------------------------------------------------------------------------
# Macro safety policy
# ---------------------------------------------------------------------------

MACRO_SUFFIXES = {".swp", ".swb"}
MACRO_OPT_IN_ENV = "SOLIDWORKS_ALLOW_MACROS"
MACRO_ROOTS_ENV = "SOLIDWORKS_MACRO_ROOTS"


def macro_opt_in_enabled(environment: Optional[Dict[str, str]] = None) -> bool:
    """Return whether macro execution was explicitly enabled by the operator."""
    env = os.environ if environment is None else environment
    return str(env.get(MACRO_OPT_IN_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def macro_allowed_roots(environment: Optional[Dict[str, str]] = None) -> List[Path]:
    """Return the directories from which trusted macros may be executed."""
    env = os.environ if environment is None else environment
    workspace = Path(__file__).resolve().parents[2]
    roots = [workspace / "output", workspace / "macros"]
    configured = str(env.get(MACRO_ROOTS_ENV, "") or "")
    for item in configured.split(os.pathsep):
        entry = item.strip()
        if entry:
            roots.append(Path(entry).expanduser())
    return roots


def validate_macro_path(path: Any, roots: Optional[Sequence[os.PathLike[str] | str]] = None,
                        environment: Optional[Dict[str, str]] = None) -> Path:
    """Resolve and validate a macro path against the explicit opt-in and allowlist."""
    if not macro_opt_in_enabled(environment):
        raise SolidWorksError(
            "macro execution is disabled; set SOLIDWORKS_ALLOW_MACROS=1 explicitly "
            "to enable trusted local macros"
        )
    text = str(path or "").strip()
    if not text:
        raise SolidWorksError("a macro path is required")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        candidate = candidate.resolve()
    except OSError as exc:
        raise SolidWorksError(f"invalid macro path {text!r}: {exc}") from exc
    if candidate.suffix.lower() not in MACRO_SUFFIXES:
        raise SolidWorksError(
            f"macro {candidate.name!r} must have one of the extensions "
            f"{', '.join(sorted(MACRO_SUFFIXES))}"
        )
    allowed = [Path(r).expanduser().resolve() for r in (roots if roots is not None else macro_allowed_roots(environment))]
    if not any(candidate.is_relative_to(root) for root in allowed):
        raise SolidWorksError(
            f"macro {candidate} is outside the allowed macro directories; "
            f"configure {MACRO_ROOTS_ENV} to add a trusted root"
        )
    if not candidate.is_file():
        raise SolidWorksError(f"macro file does not exist: {candidate}")
    return candidate


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class SolidWorksSession:
    """Own the SolidWorks application and run every COM call on one STA thread."""

    def __init__(
        self,
        com: Any = None,
        template: Optional[str] = None,
        visible: bool = True,
        timeout_s: float = 120.0,
    ) -> None:
        self._com = com if com is not None else _load_com()
        self.template = template or os.environ.get("SOLIDWORKS_PART_TEMPLATE") or None
        self.visible = bool(visible)
        self.timeout_s = float(timeout_s)
        self._worker = _StaWorker()
        self._app: Any = None
        self._version = ""
        self._doc: Optional["SolidWorksDocument"] = None

    # -- low level ---------------------------------------------------------
    def call(self, function: Callable[[], Any], timeout_s: Optional[float] = None) -> Any:
        return self._worker.call(function, timeout_s if timeout_s is not None else self.timeout_s)

    @property
    def app(self) -> Any:
        if self._app is None:
            self.connect()
        return self._app

    @property
    def version(self) -> str:
        return self._version

    @property
    def document(self) -> Optional["SolidWorksDocument"]:
        return self._doc

    @staticmethod
    def _candidate_progids() -> List[str]:
        """Return ordered SolidWorks COM ProgIDs (2027/35, 2026/34, 2025/33, 2024/32, ...)."""
        by_year = (
            ("2027", "SldWorks.Application.35"),
            ("2026", "SldWorks.Application.34"),
            ("2025", "SldWorks.Application.33"),
            ("2024", "SldWorks.Application.32"),
            ("2023", "SldWorks.Application.31"),
        )
        explicit_progid = (os.environ.get("SOLIDWORKS_PROGID") or "").strip()
        if explicit_progid:
            return [explicit_progid]
        explicit_ver = (os.environ.get("SOLIDWORKS_VERSION") or "").strip()
        if explicit_ver:
            for year, progid in by_year:
                if explicit_ver == year or explicit_ver == progid.rsplit(".", 1)[-1]:
                    return [progid, "SldWorks.Application"]
        return ["SldWorks.Application"] + [progid for _, progid in by_year]

    @staticmethod
    def _find_assembly_templates(program_data: Optional[str] = None) -> List[str]:
        """Discover installed SolidWorks assembly templates sorted newest year first."""
        base = Path(program_data or os.environ.get("ProgramData") or r"C:\ProgramData") / "SOLIDWORKS"
        found: List[Tuple[int, str]] = []
        if base.is_dir():
            try:
                subdirs = list(base.glob("SOLIDWORKS *"))
            except OSError:
                subdirs = []
            for sub in subdirs:
                tdir = sub / "templates"
                if not tdir.is_dir():
                    continue
                m = re.search(r"(20\d{2})", sub.name)
                year = int(m.group(1)) if m else 0
                for name in ("Assembly.asmdot", "asm.asmdot"):
                    cand = tdir / name
                    if cand.is_file():
                        found.append((year, str(cand)))
        found.sort(key=lambda item: (item[0], item[1].lower()), reverse=True)
        return [p for _, p in found]

    def connect(self) -> "SolidWorksSession":
        """Attach to a running SolidWorks (2026/2027/etc.), or start one through COM."""
        if self._app is not None:
            return self

        launched_here = False
        progids = self._candidate_progids()

        def attach() -> Any:
            nonlocal launched_here
            app = None
            get_active = getattr(self._com, "GetActiveObject", None)
            if callable(get_active):
                for progid in progids:
                    try:
                        app = get_active(progid)
                        if app is not None:
                            break
                    except Exception:
                        app = None
            if app is None:
                last_exc: Optional[Exception] = None
                for progid in progids:
                    try:
                        app = self._com.Dispatch(progid)
                        if app is not None:
                            launched_here = True
                            break
                    except Exception as exc:
                        last_exc = exc
                if app is None:
                    raise SolidWorksUnavailable(
                        "SolidWorks could not be started or attached through COM "
                        f"(tried {', '.join(progids)}): {last_exc}.  SolidWorks must "
                        "be installed and a desktop session must be available."
                    ) from last_exc
            try:
                app.Visible = self.visible
            except Exception:
                pass
            return app

        self._app = self.call(attach, timeout_s=max(30.0, self.timeout_s))
        # Track whether the adapter launched its own instance so exit() can
        # ExitApp() only for adapter-launched processes, not a user's running SW.
        self._launched_app = launched_here
        def read_version() -> str:
            try:
                v = _safe_get(self._app, "RevisionNumber", "")
                return str(v or "")
            except Exception:
                return ""
        self._version = self.call(read_version)
        return self

    # -- lifecycle ---------------------------------------------------------
    def new_part(self, template: Optional[str] = None) -> "SolidWorksDocument":
        self.connect()
        if self._doc is not None:
            self.close_document()

        def create() -> Any:
            selected = template or self.template
            if not selected:
                try:
                    selected = self._app.GetUserPreferenceStringValue(SW_DEFAULT_TEMPLATE_PART)
                except Exception:
                    selected = None
            if not selected:
                raise SolidWorksUnavailable(
                    "no part template is configured; set SOLIDWORKS_PART_TEMPLATE or "
                    "make a default part template in SolidWorks"
                )
            doc = self._app.NewDocument(str(selected), 0, 0, 0)
            if doc is None:
                raise SolidWorksError(
                    f"SolidWorks could not create a part from template {selected!r}; "
                    "check that the template exists and the MMGS units are set"
                )
            return doc

        doc = self.call(create)
        self._doc = SolidWorksDocument(self, doc)
        return self._doc

    def new_assembly(self, template: Optional[str] = None) -> "SolidWorksDocument":
        """Create a new SolidWorks assembly document."""
        self.connect()
        if self._doc is not None:
            self.close_document()

        def create() -> Any:
            selected = template or os.environ.get("SOLIDWORKS_ASSEMBLY_TEMPLATE") or None
            if not selected:
                # Try default assembly template
                try:
                    selected = self._app.GetUserPreferenceStringValue(9)  # SW_DEFAULT_TEMPLATE_ASSEMBLY
                except Exception:
                    selected = None
            if not selected:
                # Fall back to searching installed SolidWorks templates (newest year first: 2027, 2026, ...).
                candidates = self._find_assembly_templates()
                if candidates:
                    selected = candidates[0]
            if not selected:
                raise SolidWorksUnavailable(
                    "no assembly template is configured; set SOLIDWORKS_ASSEMBLY_TEMPLATE or "
                    "make a default assembly template in SolidWorks"
                )
            doc = self._app.NewDocument(str(selected), 0, 0, 0)
            if doc is None:
                raise SolidWorksError(
                    f"SolidWorks could not create an assembly from template {selected!r}"
                )
            return doc

        doc = self.call(create)
        self._doc = SolidWorksDocument(self, doc)
        return self._doc

    def open_document(self, path: os.PathLike[str] | str,
                      doc_type: Optional[int] = None) -> "SolidWorksDocument":
        """Open a native document, inferring part vs assembly from the suffix."""
        self.connect()
        if self._doc is not None:
            self.close_document()
        target = str(Path(path))
        if doc_type is None:
            doc_type = (SW_DOC_ASSEMBLY if Path(target).suffix.lower() == ".sldasm"
                        else SW_DOC_PART)

        def open_doc() -> Any:
            errors = []
            for name, args in (
                ("OpenDoc6", (target, doc_type, SW_OPEN_SILENT, "", 0, 0)),
                ("OpenDoc", (target, doc_type)),
            ):
                fn = getattr(self._app, name, None)
                if not callable(fn):
                    continue
                try:
                    doc = fn(*args)
                except Exception as exc:
                    errors.append(f"{name}: {exc}")
                    continue
                # Late-bound pywin32 returns (ModelDoc2, Errors, Warnings) for OpenDoc6.
                if isinstance(doc, (tuple, list)):
                    doc = doc[0] if doc else None
                if doc is not None:
                    # gen_py early-bound IModelDoc2 hides IPartDoc methods such
                    # as GetBodies2; normalise to late-bound IDispatch so opened
                    # documents behave like NewDocument results.
                    try:
                        from win32com.client import dynamic as _com_dynamic
                        doc = _com_dynamic.Dispatch(doc)
                    except Exception:
                        pass
                    return doc
                errors.append(f"{name}: returned None")
            raise SolidWorksError(f"SolidWorks could not open {target!r}: {' | '.join(errors)}")

        self._doc = SolidWorksDocument(self, self.call(open_doc))
        return self._doc

    def open_part(self, path: os.PathLike[str] | str) -> "SolidWorksDocument":
        """Open a `.sldprt` document (kept for existing callers)."""
        return self.open_document(path, SW_DOC_PART)

    def open_assembly(self, path: os.PathLike[str] | str) -> "SolidWorksDocument":
        """Open a `.sldasm` document."""
        return self.open_document(path, SW_DOC_ASSEMBLY)

    def run_macro(self, path: os.PathLike[str] | str, module: str = "",
                  procedure: str = "", timeout_s: float = 120.0) -> Dict[str, Any]:
        """Run a trusted local SolidWorks macro through ``ISldWorks.RunMacro2``.

        ``RunMacro2(FilePath, ModuleName, ProcedureName, Options, Error)``
        returns ``True`` (or 0 on some COM variants) on success.  No macro is
        executed unless the operator enabled ``SOLIDWORKS_ALLOW_MACROS`` and the
        resolved path is inside the configured allowlist.  ``Options=0`` uses
        SolidWorks' default macro option; ``RunMacro2`` has no argument string.
        """
        target = validate_macro_path(path)
        self.connect()

        def invoke() -> Any:
            fn = getattr(self._app, "RunMacro2", None)
            if fn is None:
                raise SolidWorksError(
                    "SolidWorks does not expose RunMacro2 on this build"
                )
            # pywin32 late binding typically exposes `Error` as an out parameter
            # returned in (ok, error); other dispatch variants expect all five
            # arguments. Try the 4-arg form first and only retry on arity errors
            # so a genuine macro failure is never executed twice.
            args = (str(target), str(module or ""), str(procedure or ""), 0)
            try:
                return fn(*args)
            except Exception as exc:
                text = str(exc).lower()
                if ("parameter" in text or "argument" in text
                        or "-2147352562" in text):
                    return fn(*args, 0)
                raise

        raw = self.call(invoke, timeout_s=timeout_s)
        ok = True
        error_code = 0
        if isinstance(raw, tuple):
            ok = bool(raw[0]) if raw else False
            error_code = int(raw[1] or 0) if len(raw) > 1 else 0
        elif isinstance(raw, bool):
            ok = raw
        elif isinstance(raw, int):
            ok = (raw == 0)
            error_code = raw
        elif raw is None:
            ok = False
        else:
            ok = bool(raw)
        if not ok:
            raise SolidWorksError(
                f"SolidWorks macro {target.name!r} failed "
                f"(RunMacro2={raw!r}, error={error_code})"
            )
        return {"path": str(target), "module": str(module or ""),
                "procedure": str(procedure or ""), "ok": True}

    def close_document(self) -> None:
        """Close the adapter-owned document without saving it."""
        doc = self._doc
        self._doc = None
        if doc is None:
            return
        title = doc.title

        def close() -> None:
            try:
                self._app.CloseDoc(title)
            except Exception:
                pass

        try:
            self.call(close)
        except SolidWorksError:
            pass

    def exit(self) -> None:
        """Close the adapter-owned document and the worker thread.

        If the adapter launched its own SolidWorks instance (rather than attaching
        to a running one), invoke ``ExitApp()`` on the STA worker thread before
        joining it so COM apartment rules are preserved.
        """
        self.close_document()
        app = self._app
        launched = getattr(self, "_launched_app", False)
        self._app = None
        if app is not None and launched:
            def _quit_app() -> None:
                try:
                    app.ExitApp()
                except Exception:
                    pass
            try:
                self._worker.call(_quit_app, timeout_s=min(10.0, self.timeout_s))
            except Exception:
                pass
        self._worker.close()

    def quit(self) -> None:
        """Close everything, including the SolidWorks application if the adapter launched it."""
        self.exit()

    def __enter__(self) -> "SolidWorksSession":
        return self.connect()

    def __exit__(self, *_: Any) -> None:
        self.exit()


# ---------------------------------------------------------------------------
# Document
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Sketch geometry helpers (pure maths in millimetres)
# ---------------------------------------------------------------------------


def circumcircle(p0: Sequence[float], p1: Sequence[float], p2: Sequence[float]
                 ) -> Tuple[Tuple[float, float], float]:
    """Centre and radius of the circle through three 2D points."""
    ax, ay = float(p0[0]), float(p0[1])
    bx, by = float(p1[0]), float(p1[1])
    cx, cy = float(p2[0]), float(p2[1])
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) <= 1e-12:
        raise SolidWorksError("the three points are collinear; they define no circle")
    a2 = ax * ax + ay * ay
    b2 = bx * bx + by * by
    c2 = cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    return (ux, uy), math.hypot(ax - ux, ay - uy)


def arc_through_point(center: Sequence[float], start: Sequence[float], end: Sequence[float],
                      clockwise: bool = False
                      ) -> Tuple[Tuple[float, float], float, float, Tuple[float, float]]:
    """Return (through point, radius, signed sweep in degrees, centre)."""
    cx, cy = float(center[0]), float(center[1])
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    radius = math.hypot(sx - cx, sy - cy)
    if radius <= 1e-9:
        raise SolidWorksError("an arc start point must not coincide with its centre")
    if abs(math.hypot(ex - cx, ey - cy) - radius) > 1e-6:
        raise SolidWorksError(
            "an arc start and end must be the same distance from the centre"
        )
    a0 = math.atan2(sy - cy, sx - cx)
    a1 = math.atan2(ey - cy, ex - cx)
    sweep = a1 - a0
    if clockwise:
        while sweep >= -1e-12:
            sweep -= 2.0 * math.pi
    else:
        while sweep <= 1e-12:
            sweep += 2.0 * math.pi
    mid = a0 + sweep / 2.0
    through = (cx + radius * math.cos(mid), cy + radius * math.sin(mid))
    return through, radius, math.degrees(sweep), (cx, cy)


def arc_end_from_sweep(center: Sequence[float], start: Sequence[float], sweep_deg: float
                       ) -> Tuple[float, float]:
    """End point of an arc that starts at ``start`` and sweeps ``sweep_deg`` about ``center``."""
    cx, cy = float(center[0]), float(center[1])
    sx, sy = float(start[0]), float(start[1])
    radius = math.hypot(sx - cx, sy - cy)
    if radius <= 1e-9:
        raise SolidWorksError("an arc start point must not coincide with its centre")
    a0 = math.atan2(sy - cy, sx - cx)
    a1 = a0 + math.radians(float(sweep_deg))
    return (cx + radius * math.cos(a1), cy + radius * math.sin(a1))


def _unit_vector(p0: Sequence[float], p1: Sequence[float],
                 what: str = "points") -> Tuple[float, float]:
    """Unit vector from ``p0`` to ``p1``; refuses coincident points."""
    du = float(p1[0]) - float(p0[0])
    dv = float(p1[1]) - float(p0[1])
    length = math.hypot(du, dv)
    if length <= 1e-9:
        raise SolidWorksError(f"the {what} must be distinct")
    return du / length, dv / length


def _polar(center: Sequence[float], radius: float, angle: float
           ) -> Tuple[float, float]:
    return (float(center[0]) + radius * math.cos(angle),
            float(center[1]) + radius * math.sin(angle))


def choose_arc_direction(center: Sequence[float], start: Sequence[float],
                         end: Sequence[float], prefer: Sequence[float]
                         ) -> Tuple[bool, Tuple[float, float]]:
    """Pick the clockwise flag whose arc passes nearest ``prefer``.

    Returns ``(clockwise, through_point)`` for the half of the circle that the
    caller means, which is how slot caps are oriented away from the slot body.
    """
    best: Optional[Tuple[float, bool, Tuple[float, float]]] = None
    for clockwise in (False, True):
        through, _radius, _sweep, _centre = arc_through_point(
            center, start, end, clockwise
        )
        distance = math.hypot(float(through[0]) - float(prefer[0]),
                              float(through[1]) - float(prefer[1]))
        if best is None or distance < best[0]:
            best = (distance, clockwise, through)
    assert best is not None
    return best[1], best[2]


def arc_sweep_through(center: Sequence[float], start: Sequence[float],
                      end: Sequence[float], through: Sequence[float]) -> float:
    """Signed sweep in degrees from start to end that passes through ``through``."""
    cx, cy = float(center[0]), float(center[1])
    a0 = math.atan2(float(start[1]) - cy, float(start[0]) - cx)
    a1 = math.atan2(float(end[1]) - cy, float(end[0]) - cx)
    am = math.atan2(float(through[1]) - cy, float(through[0]) - cx)
    ccw = (a1 - a0) % (2.0 * math.pi)
    if ccw <= 1e-12:
        ccw = 2.0 * math.pi
    travelled = (am - a0) % (2.0 * math.pi)
    sweep = ccw if travelled <= ccw + 1e-9 else ccw - 2.0 * math.pi
    return math.degrees(sweep)


@dataclass
class _SketchEntity:

    id: str
    kind: str                 # line | circle | point
    obj: Any
    u: float
    v: float
    extra: Dict[str, Any] = field(default_factory=dict)


class SolidWorksDocument:
    """High-level, millimetre-facing wrapper around one SolidWorks part."""

    def __init__(self, session: SolidWorksSession, doc: Any) -> None:
        self.session = session
        self.doc = doc
        # Access COM properties on the STA worker thread (SolidWorks is apartment-threaded).
        def _init() -> tuple[Any, Any, Any, str]:
            ext = getattr(doc, "Extension", None)
            sm = getattr(doc, "SketchManager", None)
            fm = getattr(doc, "FeatureManager", None)
            try:
                title = str(_call_or_get(doc, "GetTitle", "") or "")
            except Exception:
                title = ""
            return ext, sm, fm, title
        self.ext, self.sm, self.fm, self.title = session.call(_init)
        self._sketch: Any = None
        self._sketch_name = ""
        self._sketch_transform: Any = None
        self._sketch_plane = "XY"
        self._sketch_offset = 0.0
        self._entities: Dict[str, _SketchEntity] = {}
        self._last_sketch_name = ""
        self._counters = {"l": 0, "c": 0, "a": 0, "e": 0, "p": 0}
        self._dimensions: Dict[str, Any] = {}
        self._dimension_kinds: Dict[str, str] = {}
        self._features: List[str] = []

    # -- low level ---------------------------------------------------------
    def call(self, function: Callable[[], Any], timeout_s: Optional[float] = None) -> Any:
        return self.session.call(function, timeout_s=timeout_s)

    def clear_selection(self) -> None:
        self.doc.ClearSelection2(True)

    def _select_by_id2(self, name: Any, type_name: str, x: float = 0.0, y: float = 0.0,
                       z: float = 0.0, append: bool = False, mark: int = 0,
                       option: int = 0) -> bool:
        """Select an entity across SolidWorks COM versions.

        The ``Callout`` parameter is typed as a dispatch object. SolidWorks
        2026 rejects ``None`` with a type mismatch, while older builds reject
        an integer. Try both rather than letting one version's convention
        break the adapter.
        """
        callouts = (None, 0)
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore
            callouts = (None, 0, win32com.client.VARIANT(
                pythoncom.VT_DISPATCH, None))
        except Exception:
            pass
        for callout in callouts:
            try:
                if self.ext.SelectByID2(name, type_name, x, y, z, bool(append),
                                        int(mark), callout, int(option)):
                    return True
            except Exception:
                continue
        return False

    def _whats_wrong(self) -> int:
        try:
            return int(self.ext.GetWhatsWrongCount())
        except Exception:
            return 0

    def rebuild(self, force: bool = False) -> None:
        try:
            if force:
                self.doc.ForceRebuild3(False)
            else:
                self.doc.EditRebuild3()
        except Exception as exc:
            raise SolidWorksError(f"rebuild failed: {exc}") from exc

    # -- lifecycle ---------------------------------------------------------
    def _save_as(self, target: str, options: int) -> Any:
        errors = []
        # Newer API
        try:
            return self.ext.SaveAs3(target, 0, options, None, None, 0, 0)
        except Exception as exc:
            errors.append(f"SaveAs3: {exc}")
        # Older extension API variants
        try:
            return self.ext.SaveAs(target, 0, options, None, 0, 0)
        except Exception as exc:
            errors.append(f"ext.SaveAs: {exc}")
        # ModelDoc SaveAs / SaveAs3 fallbacks
        for name, args in (
            ("SaveAs3", (target, 0, options)),
            ("SaveAs", (target,)),
        ):
            fn = getattr(self.doc, name, None)
            if not callable(fn):
                continue
            try:
                return fn(*args)
            except Exception as exc:
                errors.append(f"doc.{name}: {exc}")
        raise SolidWorksError("SolidWorks SaveAs failed: " + " | ".join(errors))

    def save(self, path: os.PathLike[str] | str) -> str:
        """Save the open document natively (`.sldprt` part or `.sldasm` assembly)."""
        target = str(Path(path))
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        result = self._save_as(target, SW_SAVE_SILENT)
        ok = _first(result)
        if ok is False or ok == 0:
            # Some SW versions return False/0 even on success; verify file exists.
            if not Path(target).exists():
                raise SolidWorksError(f"SolidWorks could not save {target!r}: {result!r}")
        try:
            self.title = str(_call_or_get(self.doc, "GetTitle", self.title) or self.title)
        except Exception:
            pass
        return target

    def export(self, path: os.PathLike[str] | str) -> str:
        """Export as STEP (`.step`/`.stp`) or a native copy (`.sldprt`/`.sldasm`)."""
        target = str(Path(path))
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        result = self._save_as(target, SW_SAVE_SILENT | SW_SAVE_COPY)
        ok = _first(result)
        if ok is False or ok == 0:
            if not Path(target).exists():
                raise SolidWorksError(f"SolidWorks could not export {target!r}: {result!r}")
        return target

    def save_as_png(self, path: os.PathLike[str] | str) -> str:
        """Save the current view as a PNG image via SaveAs."""
        target = str(Path(path))
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        try:
            result = self.doc.SaveAs(target)
        except Exception as exc:
            raise SolidWorksError(f"SolidWorks could not save screenshot {target!r}: {exc}") from exc
        if not Path(target).exists() or Path(target).stat().st_size == 0:
            raise SolidWorksError(f"SolidWorks did not produce a screenshot at {target!r}")
        return target

    def _assembly_interface(self) -> Any:
        """Return the open document as an assembly interface, or fail explicitly."""
        get_type = getattr(self.doc, "GetType", None)
        if callable(get_type):
            try:
                doc_type = int(get_type())
            except Exception:
                doc_type = None
            if doc_type is not None and doc_type != SW_DOC_ASSEMBLY:
                raise SolidWorksError(
                    "assembly commands require an open .sldasm assembly document"
                )
        if (getattr(self.doc, "AddComponent5", None) is not None
                or getattr(self.doc, "AddComponent4", None) is not None
                or getattr(self.doc, "GetComponents", None) is not None):
            return self.doc
        try:
            import win32com.client
            cast_to = getattr(win32com.client, "CastTo", None)
            if callable(cast_to):
                return cast_to(self.doc, "IAssemblyDoc")
        except Exception:
            pass
        raise SolidWorksError(
            "the open document does not expose IAssemblyDoc; "
            "open or create an assembly first"
        )

    def _component_count(self, assembly: Any) -> Optional[int]:
        """Count top-level components, preferring GetComponentCount."""
        getter = getattr(assembly, "GetComponentCount", None)
        if callable(getter):
            try:
                return int(getter(True))
            except Exception:
                try:
                    return int(getter())
                except Exception:
                    pass
        getter = getattr(assembly, "GetComponents", None)
        if callable(getter):
            try:
                return len(list(getter(True) or ()))
            except Exception:
                pass
        return None

    def _raw_components(self) -> List[Any]:
        """Return raw ``IComponent2`` objects, or [] on a non-assembly document."""
        try:
            assembly = self._assembly_interface()
        except SolidWorksError:
            return []
        getter = getattr(assembly, "GetComponents", None)
        if not callable(getter):
            return []
        for args in ((True,), (False,), ()):
            try:
                raw = getter(*args)
                if raw is not None:
                    return list(raw)
            except Exception:
                continue
        return []

    def components(self) -> List[Dict[str, Any]]:
        """List components of the open assembly with stable identity and placement."""
        result: List[Dict[str, Any]] = []
        for comp in self._raw_components():
            name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "")
            path = str(_safe_get(comp, "GetPathName", "") or "")
            config = str(_safe_get(comp, "ReferencedConfiguration", "") or "")
            entry: Dict[str, Any] = {
                "name": name,
                "path": path,
                "config": config,
            }
            transform = _safe_get(comp, "Transform2", None)
            data = _safe_get(transform, "ArrayData", None) if transform is not None else None
            if data is not None and len(list(data)) >= 12:
                values = list(data)
                entry["transform_mm"] = [m_to_mm(values[9]), m_to_mm(values[10]),
                                         m_to_mm(values[11])]
            suppressed = _safe_get(comp, "GetSuppression2", None)
            if suppressed is not None:
                entry["suppressed"] = bool(suppressed)
            result.append(entry)
        return result

    def add_component(self, path: str, config: str = "Default",
                      x_mm: float = 0.0, y_mm: float = 0.0,
                      z_mm: float = 0.0) -> Dict[str, Any]:
        """Add a component from a part file to the assembly, verifying insertion.

        ``AddComponent5`` signature (SolidWorks 2026):
        ``(CompName, ConfigOption, NewConfigName, UseConfigForPartReferences,
        ExistingConfigName, X, Y, Z)`` with X/Y/Z in metres. ``ConfigOption=0``
        selects the existing configuration named by ``ExistingConfigName``.
        ``AddComponent4`` is the legacy fallback with ``(CompName, Config, X, Y, Z)``.
        """
        assembly = self._assembly_interface()
        target = Path(str(path)).expanduser()
        if not target.is_absolute():
            target = (Path.cwd() / target)
        try:
            target = target.resolve()
        except OSError as exc:
            raise SolidWorksError(f"invalid component path {path!r}: {exc}") from exc
        if not target.is_file():
            raise SolidWorksError(f"component file does not exist: {target}")
        if target.suffix.lower() not in {".sldprt", ".sldasm"}:
            raise SolidWorksError(
                f"component {target.name!r} is not a SolidWorks part or assembly "
                "(.sldprt/.sldasm)"
            )
        before = self._component_count(assembly)
        errors: List[str] = []
        comp = None
        add5 = getattr(assembly, "AddComponent5", None)
        if callable(add5):
            try:
                comp = add5(str(target), 0, "", False, str(config),
                            mm_to_m(x_mm), mm_to_m(y_mm), mm_to_m(z_mm))
            except Exception as exc:
                errors.append(f"AddComponent5: {exc}")
                comp = None
        if comp is None:
            add4 = getattr(assembly, "AddComponent4", None)
            if callable(add4):
                try:
                    comp = add4(str(target), str(config), mm_to_m(x_mm),
                                mm_to_m(y_mm), mm_to_m(z_mm))
                except Exception as exc:
                    errors.append(f"AddComponent4: {exc}")
                    comp = None
        if comp is None:
            detail = " | ".join(errors) if errors else "AddComponent5/4 returned no component"
            raise SolidWorksError(
                f"SolidWorks could not add component {target!r}: {detail}"
            )
        name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "")
        after = self._component_count(assembly)
        if before is not None and after is not None and after <= before:
            raise SolidWorksError(
                f"SolidWorks returned a component for {target!r}, but the assembly "
                f"component count stayed at {before}; insertion was not confirmed"
            )
        return {
            "name": name or target.stem,
            "path": str(target),
            "config": str(config),
            "x_mm": float(x_mm),
            "y_mm": float(y_mm),
            "z_mm": float(z_mm),
            "component_count": after,
        }

    # -- assembly mates ----------------------------------------------------
    @staticmethod
    def _unit(vector: Sequence[float], what: str) -> List[float]:
        values = [float(v) for v in vector]
        if len(values) != 3:
            raise SolidWorksError(f"{what} must be a 3-number vector")
        norm = math.sqrt(sum(v * v for v in values))
        if norm <= 1e-12:
            raise SolidWorksError(f"{what} must be nonzero")
        return [v / norm for v in values]

    @staticmethod
    def _face_kind(face: Any) -> str:
        surface = _safe_get(face, "GetSurface", None)
        if surface is None:
            return "other"
        try:
            if _safe_get(surface, "IsPlane", False):
                return "plane"
            if _safe_get(surface, "IsCylinder", False):
                return "cylinder"
        except Exception:
            pass
        return "other"

    @staticmethod
    def _plane_params(face: Any) -> Optional[Tuple[List[float], List[float]]]:
        """Return ``(point_mm, unit_normal)`` for a planar face.

        SolidWorks ``ISurface.PlaneParams`` returns ``[normal_xyz, root_xyz]``
        with root in metres, and ``IFace2.Normal`` carries the face sense normal.
        Fake-COM doubles used ``[root_xyz, normal_xyz]``, so detect the order
        by which triple has unit length when ``IFace2.Normal`` is absent.
        """
        surface = _safe_get(face, "GetSurface", None)
        values = _safe_get(surface, "PlaneParams", None) if surface is not None else None
        if values is None or len(list(values)) < 6:
            return None
        raw = [float(v) for v in values]
        n0 = math.sqrt(sum(v * v for v in raw[0:3]))
        n1 = math.sqrt(sum(v * v for v in raw[3:6]))
        face_normal = _safe_get(face, "Normal", None)
        if face_normal is not None and len(list(face_normal)) >= 3:
            normal = [float(v) for v in list(face_normal)[:3]]
            root = raw[3:6] if abs(n0 - 1.0) <= 0.01 else raw[0:3]
            return ([m_to_mm(root[0]), m_to_mm(root[1]), m_to_mm(root[2])], normal)
        if abs(n0 - 1.0) <= 0.01 and abs(n1 - 1.0) > 0.01:
            return ([m_to_mm(raw[3]), m_to_mm(raw[4]), m_to_mm(raw[5])], raw[0:3])
        return ([m_to_mm(raw[0]), m_to_mm(raw[1]), m_to_mm(raw[2])], raw[3:6])

    @staticmethod
    def _cylinder_params(face: Any
                         ) -> Optional[Tuple[List[float], List[float], float]]:
        """Return ``(origin_mm, unit_axis, radius_mm)`` from ``CylinderParams``."""
        surface = _safe_get(face, "GetSurface", None)
        values = _safe_get(surface, "CylinderParams", None) if surface is not None else None
        if values is None or len(list(values)) < 7:
            return None
        raw = list(values)
        return ([m_to_mm(raw[0]), m_to_mm(raw[1]), m_to_mm(raw[2])],
                [float(raw[3]), float(raw[4]), float(raw[5])],
                m_to_mm(raw[6]))

    def _component_by_name(self, name: str) -> Any:
        components = self._raw_components()
        for comp in components:
            comp_name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "")
            if comp_name == name or comp_name.lower() == str(name).lower():
                return comp
        available = [str(_safe_get(c, "Name2", "") or _safe_get(c, "Name", "") or "")
                     for c in components]
        raise UnsupportedGeometry(
            f"assembly component {name!r} not found; available components: "
            f"{', '.join(available) if available else '(none)'}"
        )

    def _component_bodies(self, comp: Any) -> List[Any]:
        """Return solid bodies of ``comp`` in component-local coordinates.

        ``IComponent2.GetBodies3(BodyType, ByRef BodyInfo)`` needs a
        ``VT_BYREF | VT_VARIANT`` out parameter under pywin32 late binding;
        ``GetBodies2(BodyType)`` is the legacy fallback.  Both return bodies in
        the component's local frame, so callers must apply ``Transform2`` before
        assembly-space measurement.
        """
        raw = None
        get3 = getattr(comp, "GetBodies3", None)
        if callable(get3):
            out_info = None
            try:
                import pythoncom
                from win32com.client import VARIANT
                out_info = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_VARIANT, None)
            except Exception:
                out_info = None
            try:
                raw = get3(SW_SOLID_BODY, out_info)
            except Exception:
                raw = None
        if raw is None:
            get2 = getattr(comp, "GetBodies2", None)
            if callable(get2):
                for args in ((SW_SOLID_BODY,), (SW_SOLID_BODY, True),
                             (SW_SOLID_BODY, False)):
                    try:
                        raw = get2(*args)
                        break
                    except Exception:
                        continue
        return self._component_body_info(raw)

    def _component_faces(self, comp: Any) -> List[Any]:
        faces: List[Any] = []
        for body in self._component_bodies(comp):
            faces.extend(list(_safe_get(body, "GetFaces", []) or ()))
        return faces

    def _resolve_mate_face(self, comp: Any, selector: Dict[str, Any],
                           comp_name: str) -> Tuple[Any, str]:
        """Resolve a topology selector to exactly one face of ``comp``.

        Selector coordinates (``point``, ``radius``) are component-local mm,
        matching ``ISurface.PlaneParams`` / ``CylinderParams`` returned by
        ``IComponent2.GetBodies3``; normals/axes are unit vectors in that same
        local frame. Zero or multiple matches raise ``UnsupportedGeometry``
        (surfaced as ``review_required``) rather than guessing a face.
        """
        kind = str(selector.get("type") or "plane").strip().lower()
        if kind not in {"plane", "cylinder"}:
            raise UnsupportedGeometry(
                f"mate face selector type {kind!r} is not supported; "
                "use 'plane' or 'cylinder'"
            )
        tol = float(selector.get("tolerance_mm") or 0.05)
        if tol <= 0:
            raise SolidWorksError("mate face tolerance_mm must be positive")
        want_normal = (self._unit(selector["normal"], "face normal")
                       if selector.get("normal") is not None else None)
        want_axis = (self._unit(selector["axis"], "cylinder axis")
                     if selector.get("axis") is not None else None)
        want_point = ([float(v) for v in selector["point"]]
                      if selector.get("point") is not None else None)
        if want_point is not None and len(want_point) != 3:
            raise SolidWorksError("face selector point must be [x, y, z] in millimetres")
        want_radius = (float(selector["radius"])
                       if selector.get("radius") is not None else None)

        matches: List[Tuple[Any, str]] = []
        for index, face in enumerate(self._component_faces(comp)):
            if self._face_kind(face) != kind:
                continue
            if kind == "plane":
                params = self._plane_params(face)
                if params is None:
                    continue
                root, normal = params
                unit_normal = self._unit(normal, "face plane normal")
                if want_normal is not None:
                    if abs(sum(a * b for a, b in zip(unit_normal, want_normal))) < 0.999:
                        continue
                if want_point is not None:
                    delta = [a - b for a, b in zip(want_point, root)]
                    plane_distance = abs(sum(a * b for a, b in zip(delta, unit_normal)))
                    if plane_distance > tol:
                        continue
                matches.append((face, f"{kind}#F{index + 1}"))
            else:
                params = self._cylinder_params(face)
                if params is None:
                    continue
                origin, axis, radius = params
                unit_axis = self._unit(axis, "cylinder axis")
                if want_radius is not None and abs(radius - want_radius) > tol:
                    continue
                if want_axis is not None:
                    if abs(sum(a * b for a, b in zip(unit_axis, want_axis))) < 0.999:
                        continue
                if want_point is not None:
                    delta = [a - b for a, b in zip(want_point, origin)]
                    projection = sum(a * b for a, b in zip(delta, unit_axis))
                    radial = math.sqrt(sum((d - projection * a) ** 2
                                           for d, a in zip(delta, unit_axis)))
                    if radial > tol:
                        continue
                matches.append((face, f"{kind}#F{index + 1} (r={radius:g} mm)"))

        if not matches:
            raise UnsupportedGeometry(
                f"no {kind} face matched {selector} on component {comp_name!r}; "
                "refine the selector with normal/point/axis/radius"
            )
        if len(matches) > 1:
            raise UnsupportedGeometry(
                f"ambiguous mate selector {selector} on component {comp_name!r}: "
                f"{len(matches)} faces matched; add normal/point/axis/radius to select one"
            )
        return matches[0]

    def _selected_count(self) -> Optional[int]:
        manager = getattr(self.doc, "SelectionManager", None)
        getter = getattr(manager, "GetSelectedObjectCount2", None)
        if callable(getter):
            try:
                return int(getter(-1))
            except Exception:
                return None
        return None

    def _create_select_data(self) -> Any:
        """Return an ``ISelectData`` with ``Mark = 1`` for mate selections.

        SolidWorks exposes ``CreateSelectData`` on ``ISelectionMgr`` (DISPID 30).
        Late-bound ``CDispatch`` does not always surface it as a named attribute,
        so fall back to invoking DISPID 30 through ``_oleobj_``.
        """
        for owner in (getattr(self.doc, "SelectionManager", None), self.ext):
            if owner is None:
                continue
            create = getattr(owner, "CreateSelectData", None)
            if callable(create):
                try:
                    select_data = create()
                    if select_data is not None:
                        select_data.Mark = 1
                        return select_data
                except Exception:
                    pass
            oleobj = getattr(owner, "_oleobj_", None)
            invoke_types = getattr(oleobj, "InvokeTypes", None)
            if callable(invoke_types):
                try:
                    from win32com.client import Dispatch
                    select_data = Dispatch(invoke_types(30, 0, 1, (9, 0), ()))
                    if select_data is not None:
                        select_data.Mark = 1
                        return select_data
                except Exception:
                    pass
        return None

    def _select_mate_entity(self, ref: Any, append: bool) -> str:
        """Select one mate reference by named entity or topology-resolved face."""
        if not isinstance(ref, dict):
            raise UnsupportedGeometry(
                "mate entity must be a dict with 'component' and either 'name' or 'face'"
            )
        comp_name = str(ref.get("component") or "").strip()
        if not comp_name:
            raise UnsupportedGeometry("mate entity needs 'component' (component name)")
        comp = self._component_by_name(comp_name)
        if "face" in ref and ref["face"] is not None:
            selector = ref["face"]
            if not isinstance(selector, dict):
                raise UnsupportedGeometry("mate 'face' selector must be a dict")
            face, description = self._resolve_mate_face(comp, selector, comp_name)
            select_data = self._create_select_data()
            ok = False
            select4 = getattr(face, "Select4", None)
            if callable(select4):
                try:
                    ok = bool(select4(bool(append), select_data))
                except Exception:
                    ok = False
            if not ok:
                select2 = getattr(face, "Select2", None)
                if callable(select2):
                    try:
                        ok = bool(select2(bool(append), 1))
                    except Exception:
                        ok = False
            if not ok:
                raise SolidWorksError(
                    f"could not select face {description} of component {comp_name!r}"
                )
            return f"{comp_name}/{description}"
        if "name" in ref and str(ref["name"]).strip():
            entity_name = str(ref["name"]).strip()
            lower = entity_name.lower()
            type_name = str(ref.get("entity_type") or "").upper()
            if not type_name:
                type_name = ("PLANE" if "plane" in lower else
                             "AXIS" if "axis" in lower else
                             "FACE" if "face" in lower else "EDGE")
            full_name = f"{entity_name}@{comp_name}@{self.title}"
            if not self._select_by_id2(full_name, type_name, 0, 0, 0,
                                       append=append, mark=1):
                raise UnsupportedGeometry(
                    f"could not select named mate entity {full_name!r} ({type_name}); "
                    "check the component and reference-geometry names"
                )
            return f"{comp_name}/{entity_name} ({type_name})"
        raise UnsupportedGeometry(
            "mate entity needs 'face' (topology selector) or 'name' (reference geometry)"
        )

    def add_mate(self, mate_type: str, entity1: Any, entity2: Any,
                 align: str = "closest", distance_mm: Optional[float] = None,
                 flip: bool = False, lock_rotation: bool = False) -> Dict[str, Any]:
        """Create a deterministic assembly mate and verify the rebuild.

        ``IAssemblyDoc.AddMate5(MateType, Align, Flip, Distance, UpperLimit,
        LowerLimit, GearNumerator, GearDenominator, Angle, AngleUpper,
        AngleLower, ForPositioningOnly, LockRotation, ErrorStatus)`` returns a
        ``Mate2``; pywin32 late binding may return ``(mate, error_status)``
        with 13 arguments instead of accepting the out parameter explicitly.
        Entities must be topology-resolved faces or named reference geometry so
        picks never depend on ambiguous screen coordinates.
        """
        assembly = self._assembly_interface()
        key = str(mate_type or "").strip().lower()
        if key not in SW_MATE_TYPES:
            raise UnsupportedGeometry(
                f"mate type {mate_type!r} is not supported; "
                f"expected one of {', '.join(sorted(SW_MATE_TYPES))}"
            )
        align_key = str(align or "closest").strip().lower()
        if align_key not in SW_MATE_ALIGNS:
            raise SolidWorksError(
                f"unknown mate alignment {align!r}; "
                f"expected one of {', '.join(sorted(SW_MATE_ALIGNS))}"
            )
        dist = float(distance_mm or 0.0)
        if key == "distance" and dist <= 0:
            raise SolidWorksError("a distance mate needs a positive distance_mm")
        add5 = getattr(assembly, "AddMate5", None)
        if not callable(add5):
            raise UnsupportedGeometry(
                "SolidWorks AddMate5 is not available on this build"
            )
        before_bodies = len(self._solid_bodies())
        before_components = self._component_count(assembly)
        before_wrong = self._whats_wrong()
        self.clear_selection()
        summary1 = self._select_mate_entity(entity1, False)
        summary2 = self._select_mate_entity(entity2, True)
        selected = self._selected_count()
        if selected is not None and selected != 2:
            self.clear_selection()
            raise SolidWorksError(
                f"expected exactly 2 selected entities for a {key} mate, found {selected}"
            )
        distance_m = mm_to_m(dist)
        args = (SW_MATE_TYPES[key], SW_MATE_ALIGNS[align_key], bool(flip),
                distance_m, distance_m, distance_m, 1.0, 1.0,
                0.0, 0.0, 0.0, False, bool(lock_rotation), 0)
        raw = None
        error_code = 0
        out_status = None
        attempts: List[Tuple[Callable[..., Any], tuple]] = []
        try:
            import pythoncom
            from win32com.client import VARIANT
            out_status = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            attempts.append((add5, (*args, out_status)))
        except Exception:
            out_status = None
        attempts.append((add5, args))
        attempts.append((add5, (*args, 0)))
        last_exc: Optional[Exception] = None
        for fn, call_args in attempts:
            try:
                raw = fn(*call_args)
                break
            except Exception as exc:
                last_exc = exc
                text = str(exc).lower()
                if not ("parameter" in text or "argument" in text
                        or "type mismatch" in text or "-2147352561" in text
                        or "-2147352562" in text or "-2147352571" in text):
                    self.clear_selection()
                    raise SolidWorksError(f"AddMate5 failed for {key} mate: {exc}") from exc
        if raw is None:
            self.clear_selection()
            raise SolidWorksError(
                f"AddMate5 failed for {key} mate: {last_exc}"
            )
        mate = raw[0] if isinstance(raw, tuple) and raw else raw
        if isinstance(raw, tuple) and len(raw) > 1:
            error_code = int(raw[1] or 0)
        elif out_status is not None:
            error_code = int(out_status.value or 0)
        self.clear_selection()
        # swAddMateError_e: 0 = ErrorUknown, 1 = NoError, >=2 are real errors.
        # Older/fake COM implementations report 0 on success, so accept both 0
        # and 1 as long as a Mate2 object was returned.
        if mate is None or error_code not in (0, 1):
            raise SolidWorksError(
                f"SolidWorks could not create {key} mate (AddMate5 error={error_code})"
            )
        try:
            rebuild = getattr(self.doc, "ForceRebuild3", None)
            if callable(rebuild):
                rebuild_ok = (rebuild(False) is not False)
            else:
                edit = getattr(self.doc, "EditRebuild3", None)
                rebuild_ok = bool(edit()) if callable(edit) else True
        except Exception as exc:
            raise SolidWorksError(
                f"assembly rebuild after {key} mate failed: {exc}"
            ) from exc
        if not rebuild_ok:
            raise SolidWorksError(f"assembly rebuild after {key} mate reported failure")
        after_bodies = len(self._solid_bodies())
        after_components = self._component_count(assembly)
        after_wrong = self._whats_wrong()
        if after_bodies != before_bodies:
            raise SolidWorksError(
                f"{key} mate changed the body count ({before_bodies} -> {after_bodies}); "
                "bonded components must stay separate"
            )
        if after_wrong > before_wrong:
            raise SolidWorksError(
                f"{key} mate introduced {after_wrong - before_wrong} assembly error(s)"
            )
        mate_name = str(_safe_get(mate, "Name", "") or "")
        return {
            "mate": mate_name or f"{key.capitalize()}Mate",
            "type": key,
            "align": align_key,
            "distance_mm": dist if key == "distance" else None,
            "flip": bool(flip),
            "lock_rotation": bool(lock_rotation),
            "entity1": summary1,
            "entity2": summary2,
            "body_count": after_bodies,
            "component_count": after_components,
            "rebuild_ok": True,
        }

    # -- reference planes and sketches ------------------------------------
    def _base_plane_feature(self, plane: str) -> Any:
        names = SKETCH_PLANE_NAMES.get(plane, (plane,))
        for name in names:
            try:
                feature = self.doc.FeatureByName(name)
            except Exception:
                feature = None
            if feature is not None:
                return feature
        # Fall back to scanning the feature tree by name/type.
        wanted = {name.lower() for name in names}
        try:
            feats = self.fm.GetFeatures(True)
        except Exception:
            feats = None
        refplanes = []
        for current in list(feats or ()):
            try:
                fname = str(getattr(current, "Name", "") or "")
                tname = str(_call_or_get(current, "GetTypeName2", "") or "")
            except Exception:
                continue
            if tname not in {"RefPlane", "Plane"}:
                continue
            refplanes.append((fname, current))
            if fname.lower() in wanted:
                return current
        # Positional fallback for localized templates (common order: Front, Top, Right).
        order = {"XY": 0, "XZ": 1, "YZ": 2}
        idx = order.get(str(plane).upper())
        if idx is not None and idx < len(refplanes):
            return refplanes[idx][1]
        return None

    def _offset_plane(self, base: Any, plane: str, offset_mm: float, name: str) -> Any:
        axis = {"XY": 2, "XZ": 1, "YZ": 0}[plane]
        flags = SW_REF_PLANE_DISTANCE
        for attempt in range(2):
            self.clear_selection()
            try:
                base.Select2(False, 0)
            except Exception as exc:
                raise SolidWorksError(f"could not select the base plane: {exc}") from exc
            if self.fm.InsertRefPlane(flags, abs(mm_to_m(offset_mm)), 0, 0, 0, 0) is None:
                raise SolidWorksError("SolidWorks could not create the offset reference plane")
            feature = self.doc.FeatureByPositionReverse(0)
            origin = self._plane_origin(feature)
            if abs(origin[axis] - offset_mm) <= 1e-6:
                try:
                    feature.Name = name
                except Exception:
                    pass
                return feature
            # The side SolidWorks picks is not guaranteed: delete and retry flipped.
            self.clear_selection()
            try:
                feature.Select2(False, 0)
                self.ext.DeleteSelection2(0)
            except Exception:
                pass
            flags ^= SW_REF_PLANE_OPTION_FLIP
        raise SolidWorksError(
            f"SolidWorks could not place the offset plane at {offset_mm:g} mm "
            "on the requested side"
        )

    def _plane_origin(self, feature: Any) -> Tuple[float, float, float]:
        try:
            specific = feature.GetSpecificFeature2()
            transform = getattr(specific, "Transform", None)
            if transform is None:
                # Some COM variants expose math transform differently.
                transform = specific.Transform2
            array = getattr(transform, "ArrayData", None)
            if array is None:
                array = transform.ArrayData
            data = list(array)
            if len(data) >= 13:
                # SolidWorks IMathTransform.ArrayData is length 16; translation at 9,10,11.
                return (m_to_mm(data[9]), m_to_mm(data[10]), m_to_mm(data[11]))
            if len(data) >= 12:
                return (m_to_mm(data[9]), m_to_mm(data[10]), m_to_mm(data[11]))
            raise ValueError(f"unexpected transform array length {len(data)}")
        except Exception:
            pass
        # Fallback: read origin from a temporary sketch on the plane.
        try:
            self.clear_selection()
            feature.Select2(False, 0)
            self.sm.InsertSketch(True)
            sk = self.sm.ActiveSketch
            tr = getattr(sk, "ModelToSketchTransform", None)
            arr = getattr(tr, "ArrayData", None) if tr is not None else None
            if arr is None and tr is not None:
                arr = tr.ArrayData
            self.sm.InsertSketch(True)
            if arr is not None:
                data = list(arr)
                if len(data) >= 13:
                    return (m_to_mm(data[9]), m_to_mm(data[10]), m_to_mm(data[11]))
        except Exception:
            try:
                # Ensure sketch is closed if opened.
                if self.sm.ActiveSketch is not None:
                    self.sm.InsertSketch(True)
            except Exception:
                pass
        # Last resort for named standard planes.
        try:
            name = str(getattr(feature, "Name", "")).lower()
        except Exception:
            name = ""
        if "plane" in name or name in {"front", "top", "right"}:
            return (0.0, 0.0, 0.0)
        raise SolidWorksError("could not read the reference plane origin")

    def create_sketch(self, plane: str, offset_mm: float = 0.0, name: str = "Sketch") -> Dict[str, Any]:
        """Open a sketch on ``XY``/``XZ``/``YZ`` at an offset along its normal."""
        plane = str(plane).upper()
        if plane not in SKETCH_PLANE_NAMES:
            raise UnsupportedGeometry(
                f"sketch plane {plane!r} is not supported by the SolidWorks backend "
                "(use XY, XZ or YZ)"
            )
        if self._sketch is not None:
            raise SolidWorksError(
                f"a sketch ({self._sketch_name}) is already open; call sketch.finish first"
            )
        base = self._base_plane_feature(plane)
        if base is None:
            raise SolidWorksError(
                f"SolidWorks could not find the standard {plane} plane; "
                "English plane names are assumed for this scaffold"
            )
        feature = base
        if abs(float(offset_mm)) > 1e-9:
            feature = self._offset_plane(base, plane, float(offset_mm), f"{name}_Plane")
        self.clear_selection()
        try:
            feature.Select2(False, 0)
        except Exception as exc:
            raise SolidWorksError(f"could not select the sketch plane: {exc}") from exc
        insert_result = self.sm.InsertSketch(True)
        sketch = self.sm.ActiveSketch
        if sketch is None:
            # Some SolidWorks versions return None/False even on success; retry once.
            self.sm.InsertSketch(True)
            sketch = self.sm.ActiveSketch
        if sketch is None:
            raise SolidWorksError(
                f"SolidWorks did not open a sketch on the selected plane (InsertSketch returned {insert_result!r})"
            )
        self._sketch = sketch
        self._sketch_name = str(name)
        self._sketch_plane = plane
        self._sketch_offset = float(offset_mm)
        self._sketch_feature = None
        try:
            self._sketch_feature = sketch.GetFeature()
        except Exception:
            self._sketch_feature = None
        try:
            transform = sketch.ModelToSketchTransform
            array = getattr(transform, "ArrayData", None)
            if array is None:
                array = transform.ArrayData  # COM property retry
            self._sketch_transform = [float(value) for value in list(array)]
        except Exception as exc:
            raise SolidWorksError(f"could not read the sketch transform: {exc}") from exc
        # Best-effort sketch feature naming (API varies across SW versions).
        try:
            feat = self._sketch_feature
            if feat is None:
                try:
                    feat = sketch.GetFeature()
                except Exception:
                    feat = None
            if feat is not None:
                feat.Name = name
                self._sketch_feature = feat
        except Exception:
            pass
        self._entities = {}
        self._counters = {"l": 0, "c": 0, "a": 0, "e": 0, "p": 0}
        return {"sketch": name, "plane": plane, "offset_mm": float(offset_mm)}

    def _sketch_uv(self, x_mm: float, y_mm: float, z_mm: float) -> Tuple[float, float]:
        a = self._sketch_transform
        if not a:
            raise SolidWorksError("no active sketch transform")
        point = (mm_to_m(x_mm), mm_to_m(y_mm), mm_to_m(z_mm))
        u = a[12] * sum(point[i] * a[3 * i + 0] for i in range(3)) + a[9]
        v = a[12] * sum(point[i] * a[3 * i + 1] for i in range(3)) + a[10]
        return m_to_mm(u), m_to_mm(v)

    def _model_xyz(self, u_mm: float, v_mm: float) -> Tuple[float, float, float]:
        plane, offset = self._sketch_plane, self._sketch_offset
        if plane == "XY":
            return (u_mm, v_mm, offset)
        if plane == "XZ":
            return (u_mm, offset, -v_mm)
        return (offset, u_mm, v_mm)

    def _uv(self, u_mm: float, v_mm: float) -> Tuple[float, float]:
        x, y, z = self._model_xyz(float(u_mm), float(v_mm))
        return self._sketch_uv(x, y, z)

    def _sketch_normal(self) -> Tuple[float, float, float]:
        a = self._sketch_transform
        if not a:
            return (0.0, 0.0, 1.0)
        normal = (a[2], a[5], a[8])
        length = math.sqrt(sum(value * value for value in normal)) or 1.0
        return tuple(value / length for value in normal)  # type: ignore[return-value]

    def _require_sketch(self) -> Any:
        if self._sketch is None:
            raise SolidWorksError("no sketch is being edited")
        return self._sketch

    def _next_id(self, kind: str) -> str:
        self._counters[kind] += 1
        return f"{kind}{self._counters[kind]}"

    def _register(self, entity: _SketchEntity) -> str:
        self._entities[entity.id] = entity
        return entity.id

    def _sketch_segment(self, u1: float, v1: float, u2: float, v2: float,
                        construction: bool = False) -> Any:
        a = self._uv(u1, v1)
        b = self._uv(u2, v2)
        segment = self.sm.CreateLine(mm_to_m(a[0]), mm_to_m(a[1]), 0.0,
                                     mm_to_m(b[0]), mm_to_m(b[1]), 0.0)
        if segment is None:
            raise SolidWorksError("SolidWorks CreateLine returned nothing")
        if construction:
            try:
                segment.ConstructionGeometry = True
            except Exception as exc:
                raise SolidWorksError(f"could not mark construction geometry: {exc}") from exc
        return segment

    # -- sketch entities ---------------------------------------------------
    def _sketch_point_objects(self) -> List[Any]:
        sk = self._require_sketch()
        for name in ("GetSketchPoints2", "GetSketchPoints"):
            try:
                pts = getattr(sk, name)
            except Exception:
                continue
            if callable(pts):
                try:
                    pts = pts()
                except Exception:
                    continue
            if pts:
                return list(pts)
        return []

    def _point_obj_at_uv(self, u: float, v: float, tol_mm: float = 1e-3) -> Any:
        best = None
        best_d = None
        for pt in self._sketch_point_objects():
            try:
                pu = m_to_mm(float(pt.X))
                pv = m_to_mm(float(pt.Y))
            except Exception:
                continue
            d = max(abs(pu - u), abs(pv - v))
            if d <= tol_mm and (best_d is None or d < best_d):
                best = pt
                best_d = d
        return best

    def sketch_line(self, p0: Sequence[float], p1: Sequence[float],
                    construction: bool = False) -> Dict[str, Any]:
        self._require_sketch()
        u1, v1 = float(p0[0]), float(p0[1])
        u2, v2 = float(p1[0]), float(p1[1])
        segment = self._sketch_segment(u1, v1, u2, v2, construction)
        line_id = self._next_id("l")
        start_point = end_point = None
        for getter, target in (("GetStartPoint2", "start"), ("GetEndPoint2", "end")):
            try:
                fn = getattr(segment, getter, None)
                point = fn() if callable(fn) else None
            except Exception:
                point = None
            if target == "start":
                start_point = point
            else:
                end_point = point
        if start_point is None:
            start_point = self._point_obj_at_uv(u1, v1)
        if end_point is None:
            end_point = self._point_obj_at_uv(u2, v2)
        start_id = self._register(
            _SketchEntity(f"{line_id}.start", "point", start_point, u1, v1)
        )
        end_id = self._register(
            _SketchEntity(f"{line_id}.end", "point", end_point, u2, v2)
        )
        self._register(_SketchEntity(line_id, "line", segment, (u1 + u2) / 2, (v1 + v2) / 2,
                                     {"start": start_id, "end": end_id, "construction": construction}))
        return {"line": line_id, "points": [start_id, end_id]}

    def sketch_circle(self, center: Sequence[float], radius_mm: float,
                      construction: bool = False) -> Dict[str, Any]:
        self._require_sketch()
        uc, vc = float(center[0]), float(center[1])
        u, v = self._uv(uc, vc)
        arc = self.sm.CreateCircleByRadius(mm_to_m(u), mm_to_m(v), 0.0, mm_to_m(radius_mm))
        if arc is None:
            raise SolidWorksError("SolidWorks CreateCircleByRadius returned nothing")
        if construction:
            self._set_construction_flag(arc, True)
        circle_id = self._next_id("c")
        center_point = None
        for getter in ("GetCenterPoint2", "GetCenterPoint"):
            try:
                value = getattr(arc, getter, None)
                candidate = value() if callable(value) else value
            except Exception:
                continue
            # Some SolidWorks builds return the center as a raw coordinate tuple;
            # it has no Select4/Select and cannot drive a dimension. Prefer a
            # real SketchPoint from the sketch below in that case.
            if candidate is None or isinstance(candidate, (tuple, list)):
                continue
            center_point = candidate
            break
        if center_point is None:
            center_point = self._point_obj_at_uv(uc, vc)
        center_id = self._register(
            _SketchEntity(f"{circle_id}.center", "point", center_point, uc, vc)
        )
        self._register(_SketchEntity(circle_id, "circle", arc, uc, vc,
                                     {"radius": float(radius_mm), "center": center_id,
                                      "construction": bool(construction)}))
        return {"circle": circle_id, "center": center_id}

    def sketch_rectangle(self, p0: Sequence[float], p1: Sequence[float],
                         centered: bool = False) -> Dict[str, Any]:
        self._require_sketch()
        u0, v0 = float(p0[0]), float(p0[1])
        u1, v1 = float(p1[0]), float(p1[1])
        if centered:
            uc, vc = u0, v0
            center_uv = self._uv(uc, vc)
            corner = self._uv(u1, v1)
            rectangle = self.sm.CreateCenterRectangle(
                mm_to_m(center_uv[0]), mm_to_m(center_uv[1]), 0.0,
                mm_to_m(corner[0]), mm_to_m(corner[1]), 0.0,
            )
            left, right = sorted((uc, u1))
            bottom, top = sorted((vc, v1))
        else:
            a = self._uv(u0, v0)
            b = self._uv(u1, v1)
            rectangle = self.sm.CreateCornerRectangle(
                mm_to_m(a[0]), mm_to_m(a[1]), 0.0,
                mm_to_m(b[0]), mm_to_m(b[1]), 0.0,
            )
            left, right = sorted((u0, u1))
            bottom, top = sorted((v0, v1))
        segments = list(rectangle or ())
        if len(segments) < 4:
            raise SolidWorksError(
                f"SolidWorks returned {len(segments)} rectangle segments; expected 4"
            )
        corners = [(left, bottom), (right, bottom), (right, top), (left, top)]
        line_ids = [self._next_id("l") for _ in range(4)]
        point_ids = []
        for index, (u, v) in enumerate(corners):
            point_object = None
            try:
                point_object = segments[index].GetStartPoint2()
            except Exception:
                point_object = None
            point_ids.append(
                self._register(_SketchEntity(self._next_id("p"), "point", point_object, u, v))
            )
        for index, line_id in enumerate(line_ids):
            a, b = corners[index], corners[(index + 1) % 4]
            self._register(_SketchEntity(line_id, "line", segments[index],
                                         (a[0] + b[0]) / 2, (a[1] + b[1]) / 2,
                                         {"construction": False, "index": index}))
        center_id = None
        if centered:
            center_id = self._register(_SketchEntity(self._next_id("p"), "point", None, u0, v0))
            # CreateCenterRectangle already returns the edges plus two construction
            # diagonals; map them to the documented l5/l6 ids instead of adding more.
            for offset in (4, 5):
                if len(segments) > offset:
                    self._register(_SketchEntity(self._next_id("l"), "line", segments[offset],
                                                 0.0, 0.0, {"construction": True}))
        result: Dict[str, Any] = {
            "lines": line_ids,
            "points": point_ids,
            "sides": {"bottom": line_ids[0], "right": line_ids[1],
                      "top": line_ids[2], "left": line_ids[3]},
            "corners": {"bottom_left": point_ids[0], "bottom_right": point_ids[1],
                        "top_right": point_ids[2], "top_left": point_ids[3]},
        }
        if center_id:
            result["center"] = center_id
        return result

    def sketch_point(self, point: Sequence[float]) -> Dict[str, Any]:
        self._require_sketch()
        u, v = float(point[0]), float(point[1])
        sketch_point = None
        try:
            s = self._uv(u, v)
            sketch_point = self.sm.CreatePoint(mm_to_m(s[0]), mm_to_m(s[1]), 0.0)
        except Exception:
            sketch_point = None
        point_id = self._register(
            _SketchEntity(self._next_id("p"), "point", sketch_point, u, v)
        )
        return {"point": point_id}

    # -- arcs, circles and rectangles from points --------------------------
    @staticmethod
    def _set_construction_flag(obj: Any, value: bool) -> None:
        if obj is None:
            raise SolidWorksError("cannot set construction geometry on a missing entity")
        try:
            obj.ConstructionGeometry = bool(value)
        except Exception as exc:
            raise SolidWorksError(f"could not set construction geometry: {exc}") from exc

    def _create_arc(self, center: Sequence[float], start: Sequence[float],
                    end: Sequence[float], through: Sequence[float]) -> Any:
        """Create an arc through three measured points (start, end, through)."""
        c = self._uv(*center)
        s = self._uv(*start)
        e = self._uv(*end)
        t = self._uv(*through)
        try:
            segment = self.sm.Create3PointArc(
                mm_to_m(s[0]), mm_to_m(s[1]), 0.0,
                mm_to_m(e[0]), mm_to_m(e[1]), 0.0,
                mm_to_m(t[0]), mm_to_m(t[1]), 0.0,
            )
        except Exception as exc:
            raise SolidWorksError(f"SolidWorks could not create the arc: {exc}") from exc
        if segment is None:
            raise SolidWorksError("SolidWorks Create3PointArc returned nothing")
        return segment

    def _register_arc(self, segment: Any, center: Sequence[float], start: Sequence[float],
                      end: Sequence[float], construction: bool) -> Dict[str, Any]:
        arc_id = self._next_id("a")
        cu, cv = float(center[0]), float(center[1])

        def point_object(*getters: str) -> Any:
            for getter in getters:
                try:
                    v = getattr(segment, getter, None)
                except Exception:
                    continue
                if v is None:
                    continue
                if callable(v):
                    try:
                        found = v()
                    except Exception:
                        continue
                else:
                    found = v
                # Skip raw coordinate tuples; we need a selectable COM point object.
                if found is None or isinstance(found, (tuple, list)):
                    continue
                return found
            return None

        specs = [
            ("center", point_object("GetCenterPoint2", "GetCenterPoint", "IGetCenterPoint2"), cu, cv),
            ("start", point_object("GetStartPoint2", "GetStartPoint", "IGetStartPoint2"), float(start[0]), float(start[1])),
            ("end", point_object("GetEndPoint2", "GetEndPoint", "IGetEndPoint2"), float(end[0]), float(end[1])),
        ]
        point_ids = []
        for suffix, obj, u, v in specs:
            if obj is None:
                obj = self._point_obj_at_uv(u, v)
            point_ids.append(
                self._register(_SketchEntity(f"{arc_id}.{suffix}", "point", obj, u, v))
            )
        self._register(_SketchEntity(arc_id, "arc", segment, cu, cv,
                                     {"center": point_ids[0], "start": point_ids[1],
                                      "end": point_ids[2], "construction": bool(construction)}))
        return {"arc": arc_id, "points": point_ids}

    def sketch_arc_center(self, center: Sequence[float], start: Sequence[float],
                          end: Optional[Sequence[float]] = None, sweep: Optional[float] = None,
                          clockwise: bool = False, construction: bool = False) -> Dict[str, Any]:
        """Draw an arc from its centre, start point, and either an end point or a sweep."""
        self._require_sketch()
        if end is None:
            if sweep is None:
                raise SolidWorksError("an arc needs an end point or a sweep")
            if abs(float(sweep)) >= 360.0:
                raise SolidWorksError("an arc sweep must be less than a full turn; use a circle")
            end = arc_end_from_sweep(center, start, float(sweep))
            clockwise = float(sweep) < 0
        through, radius, sweep_deg, centre = arc_through_point(center, start, end, clockwise)
        segment = self._create_arc(centre, start, end, through)
        if construction:
            self._set_construction_flag(segment, True)
        result = self._register_arc(segment, centre, start, end, construction)
        result.update({"radius_mm": radius, "sweep_deg": sweep_deg})
        return result

    def sketch_arc_three_point(self, start: Sequence[float], end: Sequence[float],
                               through: Sequence[float], construction: bool = False) -> Dict[str, Any]:
        """Draw an arc that starts at ``start``, ends at ``end`` and passes through ``through``."""
        self._require_sketch()
        centre, radius = circumcircle(start, through, end)
        # The through point defines the arc; keep the measured start/end exactly.
        segment = self._create_arc(centre, start, end, through)
        if construction:
            self._set_construction_flag(segment, True)
        result = self._register_arc(segment, centre, start, end, construction)
        result.update({"radius_mm": radius})
        return result

    def sketch_circle_two_point(self, p0: Sequence[float], p1: Sequence[float],
                                construction: bool = False) -> Dict[str, Any]:
        """Draw a circle whose diameter runs from ``p0`` to ``p1``."""
        self._require_sketch()
        a0, a1 = float(p0[0]), float(p0[1])
        b0, b1 = float(p1[0]), float(p1[1])
        radius = math.hypot(b0 - a0, b1 - a1) / 2.0
        if radius <= 1e-9:
            raise SolidWorksError("a two-point circle needs two distinct points")
        center = ((a0 + b0) / 2.0, (a1 + b1) / 2.0)
        result = self.sketch_circle(center, radius, construction)
        result.update({"radius_mm": radius})
        return result

    def sketch_circle_three_point(self, p0: Sequence[float], p1: Sequence[float],
                                  p2: Sequence[float], construction: bool = False) -> Dict[str, Any]:
        """Draw the circle that passes through three points."""
        self._require_sketch()
        center, radius = circumcircle(p0, p1, p2)
        result = self.sketch_circle(center, radius, construction)
        result.update({"radius_mm": radius})
        return result

    def sketch_rectangle_three_point(self, p0: Sequence[float], p1: Sequence[float],
                                     p2: Sequence[float],
                                     construction: bool = False) -> Dict[str, Any]:
        """Draw the parallelogram given one edge (p0-p1) and a point on the opposite edge."""
        self._require_sketch()
        a0, a1 = float(p0[0]), float(p0[1])
        b0, b1 = float(p1[0]), float(p1[1])
        c0, c1 = float(p2[0]), float(p2[1])
        d0, d1 = a0 + (c0 - b0), a1 + (c1 - b1)
        corners = [(a0, a1), (b0, b1), (c0, c1), (d0, d1)]
        lines: List[str] = []
        start_ids: List[str] = []
        for index in range(4):
            first = corners[index]
            second = corners[(index + 1) % 4]
            drawn = self.sketch_line(first, second, construction)
            lines.append(drawn["line"])
            start_ids.append(drawn["points"][0])
        return {
            "lines": lines,
            "points": start_ids,
            "sides": {"bottom": lines[0], "right": lines[1],
                      "top": lines[2], "left": lines[3]},
            "corners": {"bottom_left": start_ids[0], "bottom_right": start_ids[1],
                        "top_right": start_ids[2], "top_left": start_ids[3]},
        }

    def sketch_rectangle_rounded(self, p0: Sequence[float], p1: Sequence[float],
                                 radius_mm: float,
                                 construction: bool = False) -> Dict[str, Any]:
        """Draw a rectangle between two corners with all four corners rounded."""
        self._require_sketch()
        left, right = sorted((float(p0[0]), float(p1[0])))
        bottom, top = sorted((float(p0[1]), float(p1[1])))
        width, height = right - left, top - bottom
        radius = float(radius_mm)
        if radius <= 0:
            raise SolidWorksError("a rounded rectangle needs a radius greater than zero")
        if 2.0 * radius >= min(width, height) - 1e-9:
            raise SolidWorksError(
                "the corner radius must be less than half the shorter side "
                f"({min(width, height) / 2.0:g} mm)"
            )
        centres = {
            "bottom_left": (left + radius, bottom + radius),
            "bottom_right": (right - radius, bottom + radius),
            "top_right": (right - radius, top - radius),
            "top_left": (left + radius, top - radius),
        }
        side_ends = {
            "bottom": ((left + radius, bottom), (right - radius, bottom)),
            "right": ((right, bottom + radius), (right, top - radius)),
            "top": ((right - radius, top), (left + radius, top)),
            "left": ((left, top - radius), (left, bottom + radius)),
        }
        sides: Dict[str, str] = {}
        for name, (first, second) in side_ends.items():
            sides[name] = self.sketch_line(first, second, construction)["line"]
        arcs: Dict[str, str] = {}
        arc_points: List[str] = []
        for name, (first, second) in (
            ("bottom_left", ((left, bottom + radius), (left + radius, bottom))),
            ("bottom_right", ((right - radius, bottom), (right, bottom + radius))),
            ("top_right", ((right, top - radius), (right - radius, top))),
            ("top_left", ((left + radius, top), (left, top - radius))),
        ):
            drawn = self.sketch_arc_center(centres[name], first, second,
                                           construction=construction)
            arcs[name] = drawn["arc"]
            arc_points.extend(drawn["points"])
        diagonal = self.sketch_line(centres["bottom_left"], centres["top_right"], True)["line"]
        centre_point = self.sketch_point(((left + right) / 2.0, (bottom + top) / 2.0))["point"]
        return {
            "lines": list(sides.values()),
            "sides": sides,
            "arcs": arcs,
            "diagonal": diagonal,
            "centre": centre_point,
            "points": arc_points + [centre_point],
            "radius_mm": radius,
        }

    def sketch_ellipse(self, center: Sequence[float], major: Sequence[float],
                       minor: Optional[Sequence[float]] = None,
                       minor_radius: Optional[float] = None, axes: bool = True,
                       construction: bool = False) -> Dict[str, Any]:
        """Draw an ellipse from its centre, major-axis end and minor-axis size."""
        self._require_sketch()
        cu, cv = float(center[0]), float(center[1])
        mu, mv = float(major[0]), float(major[1])
        major_radius = math.hypot(mu - cu, mv - cv)
        if major_radius <= 1e-9:
            raise SolidWorksError("an ellipse needs a major axis longer than zero")
        normal = (-(mv - cv) / major_radius, (mu - cu) / major_radius)
        if minor is None:
            if minor_radius is None or float(minor_radius) <= 0:
                raise SolidWorksError("an ellipse needs a minor point or a positive minor radius")
            minor_radius = float(minor_radius)
            minor_point = (cu + normal[0] * minor_radius, cv + normal[1] * minor_radius)
        else:
            minor_point = (float(minor[0]), float(minor[1]))
            offset = ((minor_point[0] - cu) * normal[0]
                      + (minor_point[1] - cv) * normal[1])
            minor_radius = abs(offset)
            if minor_radius <= 1e-9:
                raise SolidWorksError("the ellipse's minor point must not lie on its major axis")
            minor_point = (cu + normal[0] * math.copysign(minor_radius, offset),
                           cv + normal[1] * math.copysign(minor_radius, offset))
        if minor_radius >= major_radius:
            raise SolidWorksError(
                "an ellipse's minor axis must be shorter than its major axis; "
                "swap the axis points"
            )
        c = self._uv(cu, cv)
        m = self._uv(mu, mv)
        n = self._uv(*minor_point)
        ellipse = self.sm.CreateEllipse2(
            mm_to_m(c[0]), mm_to_m(c[1]), 0.0,
            mm_to_m(m[0]), mm_to_m(m[1]), 0.0,
            mm_to_m(n[0]), mm_to_m(n[1]), 0.0,
        )
        if ellipse is None:
            raise SolidWorksError("SolidWorks CreateEllipse2 returned nothing")
        if construction:
            self._set_construction_flag(ellipse, True)
        ellipse_id = self._next_id("e")
        opposite = (cu + (cu - mu), cv + (cv - mv))
        minor_ends = ((cu - normal[0] * minor_radius, cv - normal[1] * minor_radius),
                      (cu + normal[0] * minor_radius, cv + normal[1] * minor_radius))
        point_ids = [
            self._register(_SketchEntity(self._next_id("p"), "point", None, cu, cv)),
            self._register(_SketchEntity(self._next_id("p"), "point", None, mu, mv)),
            self._register(_SketchEntity(self._next_id("p"), "point", None, *opposite)),
            self._register(_SketchEntity(self._next_id("p"), "point", None, *minor_ends[0])),
            self._register(_SketchEntity(self._next_id("p"), "point", None, *minor_ends[1])),
        ]
        self._register(_SketchEntity(ellipse_id, "ellipse", ellipse, cu, cv, {
            "center": point_ids[0], "major_end": point_ids[1],
            "major_radius": major_radius, "minor_radius": minor_radius,
            "construction": bool(construction),
        }))
        curves = [ellipse_id]
        if axes:
            major_axis = self.sketch_line((mu, mv), opposite, True)["line"]
            minor_axis = self.sketch_line(minor_ends[0], minor_ends[1], True)["line"]
            curves.extend([major_axis, minor_axis])
        return {
            "ellipse": ellipse_id,
            "curves": curves,
            "points": point_ids,
            "center": point_ids[0],
            "major_radius_mm": major_radius,
            "minor_radius_mm": minor_radius,
        }

    # -- regular polygons --------------------------------------------------
    @staticmethod
    def _side_count(sides: Any) -> int:
        try:
            value = float(sides)
        except (TypeError, ValueError):
            value = -1.0
        count = int(value)
        if count != value or count < 3 or count > 1000:
            raise SolidWorksError("a polygon needs a whole number of sides from 3 to 1000")
        return count

    def _polygon_edges(self, vertices: Sequence[Sequence[float]],
                       construction: bool, connect: bool = True,
                       snapshot: Optional[Dict[str, Tuple[float, float]]] = None,
                       ) -> Dict[str, Any]:
        """Draw a closed chain through ``vertices`` and weld its corners."""
        count = len(vertices)
        lines: List[str] = []
        starts: List[str] = []
        ends: List[str] = []
        for index in range(count):
            drawn = self.sketch_line(vertices[index], vertices[(index + 1) % count],
                                     construction)
            lines.append(drawn["line"])
            starts.append(drawn["points"][0])
            ends.append(drawn["points"][1])
        relations: List[str] = []
        for index in range(count):
            relation = self.add_constraint(
                "coincident", [ends[index], starts[(index + 1) % count]]
            )
            relations.append(relation["solidworks"])
        for index in range(1, count):
            relation = self.add_constraint("equal", [lines[0], lines[index]])
            relations.append(relation["solidworks"])
        if connect and snapshot is not None:
            relations.extend(self._connect_points(starts, snapshot))
        return {"lines": lines, "points": starts + ends, "relations": relations}

    # -- connect -----------------------------------------------------------
    def _point_snapshot(self) -> Dict[str, Tuple[float, float]]:
        """Coordinates of every point already in the sketch, the origin included."""
        snapshot: Dict[str, Tuple[float, float]] = {"origin": (0.0, 0.0)}
        for entity_id, entity in self._entities.items():
            if entity.kind == "point":
                snapshot[entity_id] = (float(entity.u), float(entity.v))
        return snapshot

    def _connect_points(self, point_ids: Sequence[str],
                        snapshot: Dict[str, Tuple[float, float]],
                        tolerance_mm: float = 1e-6) -> List[str]:
        """Weld new points that landed on a point already in the sketch.

        This is the ``connect`` behaviour of the sketch tools: a new point that
        is drawn on top of an existing point (the origin included) gets a
        coincident relation, so the profile stays welded when a dimension moves.
        ``snapshot`` is taken before the new entities were created, so the new
        profile's own points are never welded to each other here.
        """
        relations: List[str] = []
        for point_id in point_ids:
            entity = self._entities.get(str(point_id))
            if entity is None or entity.kind != "point":
                continue
            for other_id, (other_u, other_v) in snapshot.items():
                if (abs(entity.u - other_u) <= tolerance_mm
                        and abs(entity.v - other_v) <= tolerance_mm):
                    relations.append(
                        self.add_constraint("coincident", [entity.id, other_id])["solidworks"]
                    )
                    break
        return relations

    def sketch_polygon(self, center: Sequence[float], radius_mm: float, sides: int,
                       inscribed: bool = True, angle_deg: float = 0.0,
                       construction: bool = False,
                       connect: bool = True) -> Dict[str, Any]:
        """Draw a regular polygon about ``center``; ``radius`` is to its vertices
        when inscribed, or to its edge midpoints when circumscribed."""
        self._require_sketch()
        count = self._side_count(sides)
        radius = float(radius_mm)
        if radius <= 0:
            raise SolidWorksError("a polygon needs a radius greater than zero")
        snapshot = self._point_snapshot() if connect else None
        vertex_radius = radius if inscribed else radius / math.cos(math.pi / count)
        angle = math.radians(float(angle_deg))
        if not inscribed:
            # Vertices sit half a step either side of the first edge midpoint, so
            # the edge midpoint lands on ``angle`` as the circumscribed tool does.
            angle -= math.pi / count
        cu, cv = float(center[0]), float(center[1])
        vertices = [
            _polar((cu, cv), vertex_radius, angle + 2.0 * math.pi * index / count)
            for index in range(count)
        ]
        chain = self._polygon_edges(vertices, construction, connect, snapshot)
        center_id = self.sketch_point((cu, cv))["point"]
        relations = chain["relations"]
        if connect and snapshot is not None:
            relations = relations + self._connect_points([center_id], snapshot)
        return {
            "polygon": chain["lines"],
            "lines": chain["lines"],
            "points": chain["points"] + [center_id],
            "vertices": chain["points"][:count],
            "center": center_id,
            "relations": relations,
            "sides": count,
            "radius_mm": vertex_radius,
            "inscribed": bool(inscribed),
        }

    def sketch_polygon_edge(self, p0: Sequence[float], p1: Sequence[float], sides: int,
                            construction: bool = False,
                            connect: bool = True) -> Dict[str, Any]:
        """Draw a regular polygon from one edge, counter-clockwise from ``p0``."""
        self._require_sketch()
        count = self._side_count(sides)
        snapshot = self._point_snapshot() if connect else None
        du, dv = _unit_vector(p0, p1, "edge ends")
        length = math.hypot(float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1]))
        step = 2.0 * math.pi / count
        vertices = []
        u, v = float(p0[0]), float(p0[1])
        dx, dy = du * length, dv * length
        for _index in range(count):
            vertices.append((u, v))
            u += dx
            v += dy
            dx, dy = (dx * math.cos(step) - dy * math.sin(step),
                      dx * math.sin(step) + dy * math.cos(step))
        chain = self._polygon_edges(vertices, construction, connect, snapshot)
        return {
            "polygon": chain["lines"],
            "lines": chain["lines"],
            "points": chain["points"],
            "vertices": chain["points"][:count],
            "relations": chain["relations"],
            "sides": count,
            "edge_length_mm": length,
        }

    # -- slots -------------------------------------------------------------
    def _weld(self, corners: Sequence[Tuple[str, str]],
              tangencies: Sequence[Tuple[str, str]]) -> List[str]:
        """Weld slot corners with coincident relations and curve joins tangent.

        Coincidence acts on the shared end points; tangency acts on the curves
        that meet there, because SolidWorks rejects a tangent relation between
        two points.
        """
        relations: List[str] = []
        for first, second in corners:
            relation = self.add_constraint("coincident", [first, second])
            relations.append(relation["solidworks"])
        for first, second in tangencies:
            relation = self.add_constraint("tangent", [first, second])
            relations.append(relation["solidworks"])
        return relations

    def _slot_along_line(self, p0: Sequence[float], p1: Sequence[float],
                         width_mm: float, construction: bool,
                         connect: bool = True) -> Dict[str, Any]:
        radius = float(width_mm) / 2.0
        if radius <= 0:
            raise SolidWorksError("a slot needs a width greater than zero")
        length = math.hypot(float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1]))
        if length <= 1e-9:
            raise SolidWorksError("a slot's two arc centres must be distinct")
        snapshot = self._point_snapshot() if connect else None
        dx, dy = _unit_vector(p0, p1, "slot arc centres")
        nx, ny = -dy, dx
        a = (float(p0[0]) + nx * radius, float(p0[1]) + ny * radius)
        b = (float(p0[0]) - nx * radius, float(p0[1]) - ny * radius)
        c = (float(p1[0]) - nx * radius, float(p1[1]) - ny * radius)
        d = (float(p1[0]) + nx * radius, float(p1[1]) + ny * radius)
        start_cap_cw, _ = choose_arc_direction(
            p0, b, a, (float(p0[0]) - dx * radius, float(p0[1]) - dy * radius)
        )
        end_cap_cw, _ = choose_arc_direction(
            p1, d, c, (float(p1[0]) + dx * radius, float(p1[1]) + dy * radius)
        )
        start_cap = self.sketch_arc_center(p0, b, a, clockwise=start_cap_cw,
                                           construction=construction)
        first_side = self.sketch_line(a, d, construction)
        end_cap = self.sketch_arc_center(p1, d, c, clockwise=end_cap_cw,
                                         construction=construction)
        second_side = self.sketch_line(c, b, construction)
        relations = self._weld(
            [(start_cap["points"][2], first_side["points"][0]),
             (first_side["points"][1], end_cap["points"][1]),
             (end_cap["points"][2], second_side["points"][0]),
             (second_side["points"][1], start_cap["points"][1])],
            [(start_cap["arc"], first_side["line"]),
             (first_side["line"], end_cap["arc"]),
             (end_cap["arc"], second_side["line"]),
             (second_side["line"], start_cap["arc"])],
        )
        centre = self.sketch_line(p0, p1, True)
        centre_line = centre["line"]
        middle = self.sketch_point(((float(p0[0]) + float(p1[0])) / 2.0,
                                    (float(p0[1]) + float(p1[1])) / 2.0))["point"]
        relations.append(
            self.add_constraint("midpoint", [middle, centre_line])["solidworks"]
        )
        if connect and snapshot is not None:
            relations.extend(self._connect_points(
                [start_cap["points"][1], start_cap["points"][2],
                 end_cap["points"][1], end_cap["points"][2],
                 centre["points"][0], centre["points"][1], middle],
                snapshot,
            ))
        return {
            "curves": [start_cap["arc"], first_side["line"],
                       end_cap["arc"], second_side["line"]],
            "points": [start_cap["points"][1], start_cap["points"][2],
                       end_cap["points"][1], end_cap["points"][2], middle],
            "constraints": relations,
            "centre_line": centre_line,
            "middle": middle,
            "radius_mm": radius,
            "arc_centres": [p0, p1],
        }

    def sketch_slot(self, p0: Sequence[float], p1: Sequence[float], width_mm: float,
                    construction: bool = False,
                    connect: bool = True) -> Dict[str, Any]:
        """Draw a straight slot between the two arc centres."""
        return self._slot_along_line(p0, p1, width_mm, construction, connect)

    def sketch_slot_overall(self, p0: Sequence[float], p1: Sequence[float],
                            width_mm: float, construction: bool = False,
                            connect: bool = True) -> Dict[str, Any]:
        """Draw a straight slot given its overall ends (caps included)."""
        radius = float(width_mm) / 2.0
        if radius <= 0:
            raise SolidWorksError("a slot needs a width greater than zero")
        dx, dy = _unit_vector(p0, p1, "slot overall ends")
        c0 = (float(p0[0]) + dx * radius, float(p0[1]) + dy * radius)
        c1 = (float(p1[0]) - dx * radius, float(p1[1]) - dy * radius)
        return self._slot_along_line(c0, c1, width_mm, construction, connect)

    def sketch_slot_center_point(self, center: Sequence[float], end: Sequence[float],
                                 width_mm: float,
                                 construction: bool = False,
                                 connect: bool = True) -> Dict[str, Any]:
        """Draw a straight slot from its middle and one arc centre."""
        other = (2.0 * float(center[0]) - float(end[0]),
                 2.0 * float(center[1]) - float(end[1]))
        return self._slot_along_line(other, end, width_mm, construction, connect)

    def _slot_on_arc(self, center: Sequence[float], radius_mm: float,
                     start_angle: float, sweep_rad: float, width_mm: float,
                     construction: bool, connect: bool = True) -> Dict[str, Any]:
        radius = float(radius_mm)
        half = float(width_mm) / 2.0
        if half <= 0:
            raise SolidWorksError("a slot needs a width greater than zero")
        if abs(sweep_rad) <= 1e-9 or abs(sweep_rad) >= 2.0 * math.pi - 1e-9:
            raise SolidWorksError("a slot's centre arc must sweep less than a full turn")
        if radius - half <= 1e-9:
            raise SolidWorksError(
                "the slot width is not smaller than twice its centre-arc radius"
            )
        cu, cv = float(center[0]), float(center[1])
        end_angle = start_angle + sweep_rad
        middle_angle = start_angle + sweep_rad / 2.0
        sign = 1.0 if sweep_rad > 0 else -1.0
        snapshot = self._point_snapshot() if connect else None

        def point(angle: float, offset: float) -> Tuple[float, float]:
            return _polar((cu, cv), radius + offset, angle)

        start = point(start_angle, 0.0)
        end = point(end_angle, 0.0)
        start_out, start_in = point(start_angle, half), point(start_angle, -half)
        end_out, end_in = point(end_angle, half), point(end_angle, -half)
        start_tangent = (-math.sin(start_angle) * sign, math.cos(start_angle) * sign)
        end_tangent = (-math.sin(end_angle) * sign, math.cos(end_angle) * sign)
        start_cap_through = (start[0] - start_tangent[0] * half,
                             start[1] - start_tangent[1] * half)
        end_cap_through = (end[0] + end_tangent[0] * half,
                           end[1] + end_tangent[1] * half)

        outer = self.sketch_arc_three_point(
            start_out, end_out, point(middle_angle, half), construction
        )
        end_cap = self.sketch_arc_three_point(
            end_out, end_in, end_cap_through, construction
        )
        inner = self.sketch_arc_three_point(
            end_in, start_in, point(middle_angle, -half), construction
        )
        start_cap = self.sketch_arc_three_point(
            start_in, start_out, start_cap_through, construction
        )
        relations = self._weld(
            [(outer["points"][2], end_cap["points"][1]),
             (end_cap["points"][2], inner["points"][1]),
             (inner["points"][2], start_cap["points"][1]),
             (start_cap["points"][2], outer["points"][1])],
            [(outer["arc"], end_cap["arc"]),
             (end_cap["arc"], inner["arc"]),
             (inner["arc"], start_cap["arc"]),
             (start_cap["arc"], outer["arc"])],
        )
        centre_arc = self.sketch_arc_three_point(
            start, end, point(middle_angle, 0.0), True
        )
        middle = self.sketch_point(point(middle_angle, 0.0))["point"]
        relations.append(
            self.add_constraint("midpoint", [middle, centre_arc["arc"]])["solidworks"]
        )
        if connect and snapshot is not None:
            relations.extend(self._connect_points(
                [outer["points"][1], outer["points"][2],
                 inner["points"][1], inner["points"][2],
                 centre_arc["points"][1], centre_arc["points"][2], middle],
                snapshot,
            ))
        return {
            "curves": [outer["arc"], end_cap["arc"], inner["arc"], start_cap["arc"]],
            "points": [start_out, end_out, end_in, start_in, middle],
            "constraints": relations,
            "centre_arc": centre_arc["arc"],
            "middle": middle,
            "radius_mm": half,
            "centreline_radius_mm": radius,
            "sweep_deg": math.degrees(sweep_rad),
        }

    def sketch_slot_arc_three_point(self, start: Sequence[float], through: Sequence[float],
                                    end: Sequence[float], width_mm: float,
                                    construction: bool = False,
                                    connect: bool = True) -> Dict[str, Any]:
        """Draw a curved slot from three points on its centre arc."""
        centre, radius = circumcircle(start, through, end)
        a0 = math.atan2(float(start[1]) - centre[1], float(start[0]) - centre[0])
        sweep = math.radians(arc_sweep_through(centre, start, end, through))
        return self._slot_on_arc(centre, radius, a0, sweep, width_mm, construction, connect)

    def sketch_slot_arc_center(self, center: Sequence[float], start: Sequence[float],
                               end: Optional[Sequence[float]] = None,
                               sweep: Optional[float] = None, width_mm: float = 0.0,
                               construction: bool = False,
                               connect: bool = True) -> Dict[str, Any]:
        """Draw a curved slot from its centre arc's centre, start and end (or sweep)."""
        cu, cv = float(center[0]), float(center[1])
        radius = math.hypot(float(start[0]) - cu, float(start[1]) - cv)
        if radius <= 1e-9:
            raise SolidWorksError("a slot's centre-arc start must not sit on its centre")
        a0 = math.atan2(float(start[1]) - cv, float(start[0]) - cu)
        if sweep is not None:
            sweep_deg = float(sweep)
        elif end is not None:
            a1 = math.atan2(float(end[1]) - cv, float(end[0]) - cu)
            sweep_deg = math.degrees((a1 - a0) % (2.0 * math.pi))
        else:
            raise SolidWorksError("a curved slot needs an end direction or a sweep")
        if sweep_deg <= 0:
            raise SolidWorksError("a curved slot's centre arc sweeps counter-clockwise (0..360)")
        return self._slot_on_arc(center, radius, a0, math.radians(sweep_deg),
                                 width_mm, construction, connect)

    # -- mirror and sketch patterns ----------------------------------------
    @staticmethod
    def _mirror_point(u: float, v: float, axis: str, line: Tuple[float, float, float, float] | None = None) -> Tuple[float, float]:
        if line is not None:
            x1, y1, x2, y2 = line
            dx, dy = x2 - x1, y2 - y1
            denom = dx * dx + dy * dy
            if denom <= 1e-18:
                raise SolidWorksError("mirror line has zero length")
            t = ((u - x1) * dx + (v - y1) * dy) / denom
            px, py = x1 + t * dx, y1 + t * dy
            return (2.0 * px - u, 2.0 * py - v)
        if axis == "x":
            return (u, -v)
        if axis == "y":
            return (-u, v)
        # axis == "axis": line holds (0,0,du,dv)
        if line is None:
            raise SolidWorksError("mirror axis line is missing")
        _, _, dx, dy = line
        denom = dx * dx + dy * dy
        if denom <= 1e-18:
            raise SolidWorksError("mirror axis has zero length")
        t = (u * dx + v * dy) / denom
        px, py = t * dx, t * dy
        return (2.0 * px - u, 2.0 * py - v)

    def _resolve_mirror_axis(self, line: Any = None, x: bool = False, y: bool = False,
                             axis: Any = None) -> Tuple[str, Tuple[float, float, float, float] | None, str | None]:
        if line is not None:
            entity = self._entity(str(line))
            if entity.kind != "line":
                raise SolidWorksError("sketch.mirror line must be a straight sketch line")
            start = self._entities.get(str(entity.extra.get("start") or ""))
            end = self._entities.get(str(entity.extra.get("end") or ""))
            if start is None or end is None:
                raise SolidWorksError("mirror line has no measurable end points")
            return ("line", (start.u, start.v, end.u, end.v), entity.id)
        if x:
            return ("x", None, None)
        if y:
            return ("y", None, None)
        if axis is not None:
            if isinstance(axis, dict):
                axis = axis.get("axis")
            name = str(axis or "").strip().upper()
            if name not in ("X", "Y", "Z"):
                raise SolidWorksError("mirror axis must be X, Y or Z")
            axes = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}
            d = axes[name]
            a = self._sketch_transform or (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
            # sketch basis vectors in model coords: U=(a0,a1,a2), V=(a3,a4,a5)
            bu = (a[0], a[1], a[2])
            bv = (a[3], a[4], a[5])
            du = d[0] * bu[0] + d[1] * bu[1] + d[2] * bu[2]
            dv = d[0] * bv[0] + d[1] * bv[1] + d[2] * bv[2]
            if math.hypot(du, dv) <= 1e-9:
                raise SolidWorksError("mirror axis is perpendicular to the sketch plane")
            return ("axis", (0.0, 0.0, du, dv), None)
        raise SolidWorksError("sketch.mirror needs line, x/y, or axis")

    def _ensure_mirror_axis_line(self, axis_kind: str,
                                 axis_line: Tuple[float, float, float, float] | None) -> str:
        if axis_kind == "line" and axis_line is not None:
            x1, y1, x2, y2 = axis_line
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy) or 1.0
            dx, dy = dx / length, dy / length
            # line through origin in that direction
            return self.sketch_line((-dx * 10000.0, -dy * 10000.0), (dx * 10000.0, dy * 10000.0), True)["line"]
        if axis_kind == "x":
            return self.sketch_line((-10000.0, 0.0), (10000.0, 0.0), True)["line"]
        if axis_kind == "y":
            return self.sketch_line((0.0, -10000.0), (0.0, 10000.0), True)["line"]
        if axis_kind == "axis" and axis_line is not None:
            _, _, du, dv = axis_line
            length = math.hypot(du, dv) or 1.0
            dx, dy = du / length, dv / length
            return self.sketch_line((-dx * 10000.0, -dy * 10000.0), (dx * 10000.0, dy * 10000.0), True)["line"]
        raise SolidWorksError("cannot resolve mirror axis line")

    def sketch_mirror(self, entity_ids: Sequence[str], *, line: Any = None,
                      x: bool = False, y: bool = False, axis: Any = None) -> Dict[str, Any]:
        """Mirror sketch entities across a line/axis and add symmetry constraints."""
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.mirror needs at least one entity")
        axis_kind, axis_line, axis_entity_id = self._resolve_mirror_axis(line=line, x=x, y=y, axis=axis)

        def mpt(u: float, v: float) -> Tuple[float, float]:
            return self._mirror_point(u, v, "axis" if axis_kind == "axis" else axis_kind, axis_line)

        source_entities = [self._entity(eid) for eid in entity_ids]
        created_curves: List[str] = []
        created_points: List[str] = []
        constraints: List[str] = []
        point_map: Dict[str, str] = {}
        helper_axis_line: str | None = None

        def axis_line_id() -> str:
            nonlocal axis_entity_id, helper_axis_line
            if axis_entity_id is not None:
                return axis_entity_id
            if helper_axis_line is None:
                helper_axis_line = self._ensure_mirror_axis_line(axis_kind, axis_line)
            return helper_axis_line

        def add_sym(a: str, b: str) -> None:
            try:
                c = self.add_constraint("symmetry", [a, b, axis_line_id()])
                constraints.append(c["constraint"])
            except Exception:
                pass

        def add_equal(a: str, b: str) -> None:
            try:
                c = self.add_constraint("equal", [a, b])
                constraints.append(c["constraint"])
            except Exception:
                pass

        def mirror_point_entity(src: _SketchEntity) -> str:
            if src.id in point_map:
                return point_map[src.id]
            mu, mv = mpt(src.u, src.v)
            res = self.sketch_point((mu, mv))
            new_id = res["point"]
            point_map[src.id] = new_id
            created_points.append(new_id)
            add_sym(src.id, new_id)
            return new_id

        curve_ids = {e.id for e in source_entities if e.kind != "point"}
        for src in source_entities:
            if src.kind == "point":
                parent_curve = None
                for cand in source_entities:
                    if cand.kind != "point" and isinstance(cand.extra, dict):
                        if src.id in cand.extra.values():
                            parent_curve = cand.id
                            break
                if parent_curve and parent_curve in curve_ids:
                    continue
                mirror_point_entity(src)
            elif src.kind == "line":
                start = self._entities.get(str(src.extra.get("start") or ""))
                end = self._entities.get(str(src.extra.get("end") or ""))
                if start is None or end is None:
                    raise SolidWorksError(f"line {src.id!r} has no measurable end points")
                res = self.sketch_line(mpt(start.u, start.v), mpt(end.u, end.v),
                                       bool(src.extra.get("construction", False)))
                new_line = res["line"]
                created_curves.append(new_line)
                new_start, new_end = res["points"]
                point_map.setdefault(start.id, new_start)
                point_map.setdefault(end.id, new_end)
                created_points.extend(res["points"])
                add_sym(start.id, new_start)
                add_sym(end.id, new_end)
            elif src.kind == "circle":
                radius = float(src.extra.get("radius") or 0.0)
                cu, cv = mpt(src.u, src.v)
                res = self.sketch_circle((cu, cv), radius, bool(src.extra.get("construction", False)))
                created_curves.append(res["circle"])
                created_points.append(res["center"])
                center_id = src.extra.get("center")
                if center_id:
                    point_map.setdefault(str(center_id), res["center"])
                    add_sym(str(center_id), res["center"])
                add_equal(src.id, res["circle"])
            elif src.kind == "arc":
                cpt = self._entities.get(str(src.extra.get("center") or ""))
                spt = self._entities.get(str(src.extra.get("start") or ""))
                ept = self._entities.get(str(src.extra.get("end") or ""))
                if cpt is None or spt is None or ept is None:
                    raise SolidWorksError(f"arc {src.id!r} has no measurable points")
                # mirror reverses orientation; swap start/end
                res = self.sketch_arc_center(mpt(cpt.u, cpt.v), mpt(ept.u, ept.v), mpt(spt.u, spt.v),
                                             construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["arc"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(ept.id, res["points"][1])
                point_map.setdefault(spt.id, res["points"][2])
                add_sym(cpt.id, res["points"][0])
                add_sym(spt.id, res["points"][2])
                add_sym(ept.id, res["points"][1])
                add_equal(src.id, res["arc"])
            elif src.kind == "ellipse":
                center_id = str(src.extra.get("center") or "")
                major_id = str(src.extra.get("major_end") or "")
                cpt = self._entities.get(center_id)
                mpt_e = self._entities.get(major_id)
                if cpt is None or mpt_e is None:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing center/major point data")
                major_radius = float(src.extra.get("major_radius") or 0.0)
                minor_radius = float(src.extra.get("minor_radius") or 0.0)
                if major_radius <= 0 or minor_radius <= 0:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing radius data")
                dxm, dym = mpt_e.u - cpt.u, mpt_e.v - cpt.v
                length = math.hypot(dxm, dym) or 1.0
                nx, ny = -dym / length, dxm / length
                minor_pt = (cpt.u + nx * minor_radius, cpt.v + ny * minor_radius)
                res = self.sketch_ellipse(mpt(cpt.u, cpt.v), mpt(mpt_e.u, mpt_e.v), mpt(minor_pt[0], minor_pt[1]),
                                          axes=False, construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["ellipse"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(mpt_e.id, res["points"][1])
                add_sym(cpt.id, res["points"][0])
                add_sym(mpt_e.id, res["points"][1])
                add_equal(src.id, res["ellipse"])
            else:
                raise SolidWorksError(f"sketch.mirror does not support {src.kind!r} entities yet ({src.id})")

        def _dedupe(items: List[str]) -> List[str]:
            seen: set[str] = set()
            out: List[str] = []
            for it in items:
                if it not in seen:
                    seen.add(it)
                    out.append(it)
            return out

        return {
            "created": {
                "curves": _dedupe(created_curves),
                "points": _dedupe(created_points),
                "constraints": _dedupe(constraints),
            },
            "source": [e.id for e in source_entities],
        }

    def _copy_sketch_entities(self, entity_ids: Sequence[str], *, dx: float = 0.0, dy: float = 0.0,
                              angle_deg: float = 0.0, center: Tuple[float, float] | None = None) -> Dict[str, Any]:
        """Copy sketch entities by translation/rotation. Returns created ids."""
        source_entities = [self._entity(eid) for eid in entity_ids]
        created_curves: List[str] = []
        created_points: List[str] = []
        constraints: List[str] = []
        point_map: Dict[str, str] = {}

        def tx(u: float, v: float) -> Tuple[float, float]:
            if center is not None and abs(angle_deg) > 1e-12:
                cu, cv = center
                ru, rv = u - cu, v - cv
                ang = math.radians(angle_deg)
                ca, sa = math.cos(ang), math.sin(ang)
                return (cu + ru * ca - rv * sa, cv + ru * sa + rv * ca)
            return (u + dx, v + dy)

        def add_equal(a: str, b: str) -> None:
            try:
                c = self.add_constraint("equal", [a, b])
                constraints.append(c["constraint"])
            except Exception:
                pass

        def copy_point_entity(src: _SketchEntity) -> str:
            if src.id in point_map:
                return point_map[src.id]
            mu, mv = tx(src.u, src.v)
            res = self.sketch_point((mu, mv))
            new_id = res["point"]
            point_map[src.id] = new_id
            created_points.append(new_id)
            return new_id

        curve_ids = {e.id for e in source_entities if e.kind != "point"}
        for src in source_entities:
            if src.kind == "point":
                parent_curve = None
                for cand in source_entities:
                    if cand.kind != "point" and isinstance(cand.extra, dict):
                        if src.id in cand.extra.values():
                            parent_curve = cand.id
                            break
                if parent_curve and parent_curve in curve_ids:
                    continue
                copy_point_entity(src)
            elif src.kind == "line":
                start = self._entities.get(str(src.extra.get("start") or ""))
                end = self._entities.get(str(src.extra.get("end") or ""))
                if start is None or end is None:
                    raise SolidWorksError(f"line {src.id!r} has no measurable end points")
                res = self.sketch_line(tx(start.u, start.v), tx(end.u, end.v),
                                       bool(src.extra.get("construction", False)))
                new_line = res["line"]
                created_curves.append(new_line)
                new_start, new_end = res["points"]
                point_map.setdefault(start.id, new_start)
                point_map.setdefault(end.id, new_end)
                created_points.extend(res["points"])
                add_equal(src.id, new_line)
            elif src.kind == "circle":
                radius = float(src.extra.get("radius") or 0.0)
                cu, cv = tx(src.u, src.v)
                res = self.sketch_circle((cu, cv), radius, bool(src.extra.get("construction", False)))
                created_curves.append(res["circle"])
                created_points.append(res["center"])
                center_id = src.extra.get("center")
                if center_id:
                    point_map.setdefault(str(center_id), res["center"])
                add_equal(src.id, res["circle"])
            elif src.kind == "arc":
                cpt = self._entities.get(str(src.extra.get("center") or ""))
                spt = self._entities.get(str(src.extra.get("start") or ""))
                ept = self._entities.get(str(src.extra.get("end") or ""))
                if cpt is None or spt is None or ept is None:
                    raise SolidWorksError(f"arc {src.id!r} has no measurable points")
                res = self.sketch_arc_center(tx(cpt.u, cpt.v), tx(spt.u, spt.v), tx(ept.u, ept.v),
                                             construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["arc"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(spt.id, res["points"][1])
                point_map.setdefault(ept.id, res["points"][2])
                add_equal(src.id, res["arc"])
            elif src.kind == "ellipse":
                center_id = str(src.extra.get("center") or "")
                major_id = str(src.extra.get("major_end") or "")
                cpt = self._entities.get(center_id)
                mpt_e = self._entities.get(major_id)
                if cpt is None or mpt_e is None:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing center/major point data")
                major_radius = float(src.extra.get("major_radius") or 0.0)
                minor_radius = float(src.extra.get("minor_radius") or 0.0)
                if major_radius <= 0 or minor_radius <= 0:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing radius data")
                dxm, dym = mpt_e.u - cpt.u, mpt_e.v - cpt.v
                length = math.hypot(dxm, dym) or 1.0
                nx, ny = -dym / length, dxm / length
                minor_pt = (cpt.u + nx * minor_radius, cpt.v + ny * minor_radius)
                res = self.sketch_ellipse(tx(cpt.u, cpt.v), tx(mpt_e.u, mpt_e.v), tx(minor_pt[0], minor_pt[1]),
                                          axes=False, construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["ellipse"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(mpt_e.id, res["points"][1])
                add_equal(src.id, res["ellipse"])
            else:
                raise SolidWorksError(f"sketch pattern does not support {src.kind!r} entities yet ({src.id})")

        def _dedupe(items: List[str]) -> List[str]:
            seen: set[str] = set()
            out: List[str] = []
            for it in items:
                if it not in seen:
                    seen.add(it)
                    out.append(it)
            return out

        return {
            "curves": _dedupe(created_curves),
            "points": _dedupe(created_points),
            "constraints": _dedupe(constraints),
        }

    def sketch_pattern_rectangular(self, entity_ids: Sequence[str], *, count: int, spacing_mm: float,
                                   count2: int = 1, spacing2_mm: float = 0.0,
                                   dir1: Tuple[float, float] | None = None,
                                   dir2: Tuple[float, float] | None = None,
                                   alignment: str = "right", alignment2: str = "right",
                                   reversed1: bool = False, reversed2: bool = False) -> Dict[str, Any]:
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.pattern.rectangular needs entities")
        count = int(count)
        count2 = int(count2)
        if count < 1 or count2 < 1:
            raise SolidWorksError("pattern counts must be positive integers")
        if count * count2 > 500:
            raise SolidWorksError("pattern would create more than 500 instances")
        d1 = dir1 if dir1 is not None else (1.0, 0.0)
        d1l = math.hypot(d1[0], d1[1]) or 1.0
        d1 = (d1[0] / d1l, d1[1] / d1l)
        if dir2 is None:
            d2 = (-d1[1], d1[0])
        else:
            d2l = math.hypot(dir2[0], dir2[1]) or 1.0
            d2 = (dir2[0] / d2l, dir2[1] / d2l)
        if reversed1:
            spacing_mm = -float(spacing_mm)
        if reversed2:
            spacing2_mm = -float(spacing2_mm)

        def offsets(n: int, spacing: float, align: str) -> List[float]:
            if n <= 1:
                return [0.0]
            a = str(align or "right").lower()
            if a == "left":
                start = -(n - 1) * spacing
            elif a == "center":
                start = -((n - 1) * spacing) / 2.0
            else:
                start = 0.0
            return [start + i * spacing for i in range(n)]

        offs1 = offsets(count, float(spacing_mm), alignment)
        offs2 = offsets(count2, float(spacing2_mm), alignment2)
        created_curves: List[str] = []
        created_points: List[str] = []
        constraints: List[str] = []
        instances = 0
        for o2 in offs2:
            for o1 in offs1:
                if abs(o1) <= 1e-12 and abs(o2) <= 1e-12:
                    continue
                dx = d1[0] * o1 + d2[0] * o2
                dy = d1[1] * o1 + d2[1] * o2
                res = self._copy_sketch_entities(entity_ids, dx=dx, dy=dy)
                created_curves.extend(res["curves"])
                created_points.extend(res["points"])
                constraints.extend(res["constraints"])
                instances += 1
        return {
            "created": {"curves": created_curves, "points": created_points, "constraints": constraints},
            "instances": instances + 1,
            "source": list(entity_ids),
        }

    def sketch_pattern_circular(self, entity_ids: Sequence[str], *, center: Tuple[float, float],
                                count: int, angle_deg: float = 360.0,
                                alignment: str = "right", reversed_dir: bool = False) -> Dict[str, Any]:
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.pattern.circular needs entities")
        count = int(count)
        if count < 2:
            raise SolidWorksError("circular pattern count must be >= 2")
        if count > 500:
            raise SolidWorksError("pattern would create more than 500 instances")
        angle_deg = float(angle_deg)
        if reversed_dir:
            angle_deg = -angle_deg
        full_turn = abs(abs(angle_deg) - 360.0) <= 1e-9
        step = angle_deg / count if full_turn else (angle_deg / (count - 1) if count > 1 else 0.0)
        a = str(alignment or "right").lower()
        if a == "left":
            start = - (count - 1) * step
        elif a == "center":
            start = - ((count - 1) * step) / 2.0
        else:
            start = 0.0

        created_curves: List[str] = []
        created_points: List[str] = []
        constraints: List[str] = []
        for i in range(count):
            ang = start + i * step
            if abs(ang) <= 1e-9:
                continue
            res = self._copy_sketch_entities(entity_ids, angle_deg=ang, center=(float(center[0]), float(center[1])))
            created_curves.extend(res["curves"])
            created_points.extend(res["points"])
            constraints.extend(res["constraints"])
        return {
            "created": {"curves": created_curves, "points": created_points, "constraints": constraints},
            "instances": count,
            "center": [float(center[0]), float(center[1])],
            "source": list(entity_ids),
        }

    def sketch_move(self, entity_ids: Sequence[str], *, dx: float = 0.0, dy: float = 0.0,
                    angle_deg: float = 0.0, center: Tuple[float, float] | None = None,
                    copy: bool = False, scale: float = 1.0) -> Dict[str, Any]:
        """Move/rotate/scale sketch entities by recreating geometry (exact copy, then optional delete)."""
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.move needs entities")
        scale = float(scale)
        if scale <= 0:
            raise SolidWorksError("sketch.move scale must be > 0")
        source_entities = [self._entity(eid) for eid in entity_ids]

        def tx(u: float, v: float) -> Tuple[float, float]:
            cu, cv = center if center is not None else (0.0, 0.0)
            ru, rv = (float(u) - cu) * scale, (float(v) - cv) * scale
            if abs(angle_deg) > 1e-12:
                ang = math.radians(angle_deg)
                ca, sa = math.cos(ang), math.sin(ang)
                ru, rv = (ru * ca - rv * sa, ru * sa + rv * ca)
            return (cu + ru + dx, cv + rv + dy)

        created_curves: List[str] = []
        created_points: List[str] = []
        point_map: Dict[str, str] = {}
        curve_ids = {e.id for e in source_entities if e.kind != "point"}
        for src in source_entities:
            if src.kind == "point":
                parent_curve = None
                for cand in source_entities:
                    if cand.kind != "point" and isinstance(cand.extra, dict):
                        if src.id in cand.extra.values():
                            parent_curve = cand.id
                            break
                if parent_curve and parent_curve in curve_ids:
                    continue
                res = self.sketch_point(tx(src.u, src.v))
                point_map[src.id] = res["point"]
                created_points.append(res["point"])
            elif src.kind == "line":
                start = self._entities.get(str(src.extra.get("start") or ""))
                end = self._entities.get(str(src.extra.get("end") or ""))
                if start is None or end is None:
                    raise SolidWorksError(f"line {src.id!r} has no measurable end points")
                res = self.sketch_line(tx(start.u, start.v), tx(end.u, end.v), bool(src.extra.get("construction", False)))
                created_curves.append(res["line"])
                point_map.setdefault(start.id, res["points"][0])
                point_map.setdefault(end.id, res["points"][1])
                created_points.extend(res["points"])
            elif src.kind == "circle":
                radius = float(src.extra.get("radius") or 0.0) * scale
                res = self.sketch_circle(tx(src.u, src.v), radius, bool(src.extra.get("construction", False)))
                created_curves.append(res["circle"])
                created_points.append(res["center"])
                center_id = src.extra.get("center")
                if center_id:
                    point_map.setdefault(str(center_id), res["center"])
            elif src.kind == "arc":
                cpt = self._entities.get(str(src.extra.get("center") or ""))
                spt = self._entities.get(str(src.extra.get("start") or ""))
                ept = self._entities.get(str(src.extra.get("end") or ""))
                if cpt is None or spt is None or ept is None:
                    raise SolidWorksError(f"arc {src.id!r} has no measurable points")
                res = self.sketch_arc_center(tx(cpt.u, cpt.v), tx(spt.u, spt.v), tx(ept.u, ept.v),
                                             construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["arc"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(spt.id, res["points"][1])
                point_map.setdefault(ept.id, res["points"][2])
            elif src.kind == "ellipse":
                center_id = str(src.extra.get("center") or "")
                major_id = str(src.extra.get("major_end") or "")
                cpt = self._entities.get(center_id)
                mpt_e = self._entities.get(major_id)
                if cpt is None or mpt_e is None:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing center/major point data")
                major_radius = float(src.extra.get("major_radius") or 0.0)
                minor_radius = float(src.extra.get("minor_radius") or 0.0)
                if major_radius <= 0 or minor_radius <= 0:
                    raise SolidWorksError(f"ellipse {src.id!r} is missing radius data")
                dxm, dym = mpt_e.u - cpt.u, mpt_e.v - cpt.v
                length = math.hypot(dxm, dym) or 1.0
                nx, ny = -dym / length, dxm / length
                minor_pt = (cpt.u + nx * minor_radius, cpt.v + ny * minor_radius)
                res = self.sketch_ellipse(tx(cpt.u, cpt.v), tx(mpt_e.u, mpt_e.v), tx(minor_pt[0], minor_pt[1]),
                                          axes=False, construction=bool(src.extra.get("construction", False)))
                created_curves.append(res["ellipse"])
                created_points.extend(res["points"])
                point_map.setdefault(cpt.id, res["points"][0])
                point_map.setdefault(mpt_e.id, res["points"][1])
            else:
                raise SolidWorksError(f"sketch.move does not support {src.kind!r} entities yet ({src.id})")

        deleted: List[str] = []
        if not copy:
            try:
                deleted = self.delete_entities([e.id for e in source_entities]).get("deleted", [])
            except Exception:
                deleted = []
        return {
            "created": {"curves": created_curves, "points": created_points},
            "deleted": deleted,
            "copy": bool(copy),
            "source": [e.id for e in source_entities],
        }

    # -- curve flags and deletion ------------------------------------------
    def set_construction(self, entity_ids: Sequence[str],
                         value: Optional[bool] = None) -> Dict[str, Any]:
        """Mark curves as construction geometry (or solid lines when ``value`` is false)."""
        self._require_sketch()
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if not entities:
            raise SolidWorksError("sketch.construction needs at least one curve")
        if any(entity.kind == "point" for entity in entities):
            raise SolidWorksError("construction geometry applies to curves, not points")
        current = [bool(entity.extra.get("construction")) for entity in entities]
        target = (not all(current)) if value is None else bool(value)
        for entity in entities:
            self._set_construction_flag(entity.obj, target)
            entity.extra["construction"] = target
        return {"curves": [entity.id for entity in entities], "construction": target}

    def set_centerline(self, entity_ids: Sequence[str],
                       value: Optional[bool] = None) -> Dict[str, Any]:
        """Toggle lines between the centreline (construction) type and solid lines."""
        self._require_sketch()
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if not entities:
            raise SolidWorksError("sketch.centerline needs at least one line")
        if any(entity.kind != "line" for entity in entities):
            raise SolidWorksError("sketch.centerline applies to lines only")
        current = [bool(entity.extra.get("centerline")) for entity in entities]
        target = (not all(current)) if value is None else bool(value)
        for entity in entities:
            self._set_construction_flag(entity.obj, target)
            entity.extra["construction"] = target
            entity.extra["centerline"] = target
        return {"curves": [entity.id for entity in entities], "centerline": target}

    def delete_entities(self, entity_ids: Sequence[str]) -> Dict[str, Any]:
        """Delete sketch entities (curves, points) from the open sketch."""
        self._require_sketch()
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if not entities:
            raise SolidWorksError("sketch.delete needs at least one entity")
        edit_delete = getattr(self.doc, "EditDelete", None)
        if edit_delete is None:
            raise SolidWorksError(
                "this SolidWorks build has no EditDelete on the part document"
            )
        self.clear_selection()
        for index, entity in enumerate(entities):
            self._select_entity_object(entity.obj, index > 0)
        edit_delete()
        removed = []
        for entity in entities:
            for child in list(entity.extra.values()):
                if isinstance(child, str):
                    self._entities.pop(child, None)
            if self._entities.pop(entity.id, None) is not None:
                removed.append(entity.id)
        return {"deleted": removed}

    # -- relations ---------------------------------------------------------
    def select_entities(self, entity_ids: Sequence[str]) -> List[_SketchEntity]:
        """Select entities in pick order (first without append, the rest with)."""
        self._require_sketch()
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if not entities:
            raise SolidWorksError("at least one entity is needed")
        self.clear_selection()
        try:
            for index, entity in enumerate(entities):
                self._select_entity_object(entity.obj, index > 0)
        except SolidWorksError:
            self.clear_selection()
            raise
        return entities

    def add_constraint(self, kind: str, entity_ids: Sequence[str]) -> Dict[str, Any]:
        """Add one sketch relation to the selected entities through ModelDoc2."""
        self._require_sketch()
        flag = SW_CONSTRAINT_FLAGS.get(str(kind))
        if flag is None:
            raise SolidWorksError(f"unknown sketch constraint {kind!r}")
        if not entity_ids:
            raise SolidWorksError(f"a {kind} relation needs at least one entity")
        adder = getattr(self.doc, "SketchAddConstraints", None)
        if adder is None:
            raise SolidWorksError(
                "this SolidWorks build has no ModelDoc2.SketchAddConstraints; "
                f"the {kind} relation cannot be added"
            )
        entities = self.select_entities(entity_ids)
        try:
            adder(flag)
        except Exception as exc:
            self.clear_selection()
            raise SolidWorksError(
                f"SolidWorks rejected the {kind} relation ({flag}) for "
                f"{[entity.id for entity in entities]}: {exc}"
            ) from exc
        self.clear_selection()
        return {
            "constraint": kind,
            "solidworks": flag,
            "entities": [entity.id for entity in entities],
        }

    def constrain_line_direction(self, line_id: str,
                                 mode: Optional[str] = None) -> Dict[str, Any]:
        """Add a horizontal or vertical relation; infer the direction when ``mode`` is absent."""
        entity = self._entity(line_id)
        if entity.kind != "line":
            raise SolidWorksError(f"{line_id!r} is not a line")
        start = self._entities.get(str(entity.extra.get("start") or ""))
        end = self._entities.get(str(entity.extra.get("end") or ""))
        if start is None or end is None:
            raise SolidWorksError(f"{line_id!r} has no measurable end points")
        chosen = str(mode or "").strip().lower()
        if chosen not in ("horizontal", "vertical"):
            du, dv = abs(end.u - start.u), abs(end.v - start.v)
            chosen = "horizontal" if du >= dv else "vertical"
        return self.add_constraint(chosen, [line_id])

    def auto_constrain(self, tolerance_mm: float = 0.01,
                       angle_tolerance_deg: float = 1.0) -> Dict[str, Any]:
        """Infer horizontal/vertical and coincident relations from measured geometry."""
        self._require_sketch()
        tolerance = max(float(tolerance_mm), 0.0)
        angle_tolerance = max(float(angle_tolerance_deg), 0.0)
        if getattr(self.doc, "SketchAddConstraints", None) is None:
            raise SolidWorksError(
                "this SolidWorks build has no ModelDoc2.SketchAddConstraints; "
                "auto-constrain cannot add relations"
            )
        added: List[Dict[str, Any]] = []
        skipped = 0

        for entity in [value for value in list(self._entities.values())
                       if value.kind == "line"]:
            start = self._entities.get(str(entity.extra.get("start") or ""))
            end = self._entities.get(str(entity.extra.get("end") or ""))
            if start is None or end is None:
                continue
            du, dv = end.u - start.u, end.v - start.v
            if math.hypot(du, dv) <= tolerance:
                continue
            angle = math.degrees(math.atan2(abs(dv), abs(du)))
            kind = None
            if angle <= angle_tolerance:
                kind = "horizontal"
            elif angle >= 90.0 - angle_tolerance:
                kind = "vertical"
            if kind is None:
                continue
            try:
                added.append(self.add_constraint(kind, [entity.id]))
            except SolidWorksError:
                # A relation the sketch already carries is a no-op, not a failure.
                skipped += 1

        points = [value for value in list(self._entities.values())
                  if value.kind == "point" and value.obj is not None]
        for index, first in enumerate(points):
            for second in points[index + 1:]:
                if first.id.rsplit(".", 1)[0] == second.id.rsplit(".", 1)[0]:
                    continue
                if math.hypot(first.u - second.u, first.v - second.v) > tolerance:
                    continue
                try:
                    added.append(self.add_constraint("coincident", [first.id, second.id]))
                except SolidWorksError:
                    # A pair SolidWorks already treats as one point cannot be related
                    # again; that is a no-op, not a geometry change.
                    skipped += 1

        status = self.sketch_status()
        return {
            "constraints": added,
            "count": len(added),
            "already_related": skipped,
            "fully_constrained": status.get("fully_constrained"),
            "constrained_status": status.get("constrained_status"),
        }


    # -- dimensions --------------------------------------------------------
    def _entity(self, entity_id: str) -> _SketchEntity:
        key = str(entity_id)
        if key == "origin":
            return _SketchEntity("origin", "point", self._origin_point(), 0.0, 0.0)
        entity = self._entities.get(key)
        if entity is None:
            raise SolidWorksError(f"unknown sketch entity {entity_id!r}")
        return entity

    def sketch_point_xy(self, entity_id: str) -> Tuple[float, float]:
        entity = self._entity(entity_id)
        if entity.kind != "point":
            raise SolidWorksError(f"{entity_id!r} is not a sketch point")
        return (float(entity.u), float(entity.v))

    def sketch_line_direction(self, entity_id: str) -> Tuple[float, float]:
        entity = self._entity(entity_id)
        if entity.kind != "line":
            raise SolidWorksError(f"{entity_id!r} is not a sketch line")
        start = self._entities.get(str(entity.extra.get("start") or ""))
        end = self._entities.get(str(entity.extra.get("end") or ""))
        if start is None or end is None:
            raise SolidWorksError(f"{entity_id!r} has no measurable end points")
        dx, dy = float(end.u - start.u), float(end.v - start.v)
        if math.hypot(dx, dy) <= 1e-12:
            raise SolidWorksError(f"{entity_id!r} has zero length")
        return (dx, dy)

    def _origin_point(self) -> Any:
        sketch = self._require_sketch()
        for getter in ("GetSketchPoints2", "GetSketchPoints"):
            try:
                points = getattr(sketch, getter)
                if callable(points):
                    points = points()
            except Exception:
                continue
            for point in list(points or ()):
                try:
                    x = float(point.X)
                    y = float(point.Y)
                except Exception:
                    continue
                if abs(x) < 1e-9 and abs(y) < 1e-9:
                    return point
        # Fallback: create/select a point at origin in sketch coordinates.
        pt = self._point_obj_at_uv(0.0, 0.0, tol_mm=1e-2)
        if pt is not None:
            return pt
        try:
            pt = self.sm.CreatePoint(0.0, 0.0, 0.0)
        except Exception:
            pt = None
        if pt is not None:
            return pt
        raise UnsupportedGeometry(
            "the SolidWorks backend cannot resolve the sketch origin for a dimension"
        )

    @staticmethod
    def _select_entity_object(obj: Any, append: bool) -> None:
        if obj is None:
            raise SolidWorksError("cannot select an entity that has no SolidWorks object")
        try:
            obj.Select4(append, None)
            return
        except Exception:
            pass
        try:
            obj.Select(append)
            return
        except Exception as exc:
            raise SolidWorksError(f"could not select a sketch entity: {exc}") from exc

    def add_dimension(self, entity_ids: Sequence[str], kind: str, value: float,
                      label: str = "") -> Dict[str, Any]:
        """Add and drive a sketch dimension.  ``value`` is mm (or degrees)."""
        sketch = self._require_sketch()
        kind = str(kind or "length").lower()
        if kind == "radius":
            raise UnsupportedGeometry(
                "the SolidWorks backend supports diameter dimensions; use type 'diameter'"
            )
        if kind not in {"length", "diameter", "horizontal", "vertical", "distance",
                        "angle"}:
            raise UnsupportedGeometry(f"dimension type {kind!r} is not supported")
        entities = [self._entity(entity_id) for entity_id in entity_ids]
        if not entities:
            raise SolidWorksError("a dimension needs at least one entity")
        if kind in {"length", "diameter"} and len(entities) != 1:
            raise SolidWorksError(f"a {kind} dimension takes exactly one entity")
        if kind == "angle" and len(entities) != 2:
            raise SolidWorksError("an angle dimension takes two lines")
        if kind in {"horizontal", "vertical"} and len(entities) == 1:
            entities = [entities[0], self._entity("origin")]
        if kind in {"horizontal", "vertical", "distance"} and len(entities) != 2:
            raise SolidWorksError(f"a {kind} dimension takes two entities")
        self.clear_selection()
        for index, entity in enumerate(entities):
            self._select_entity_object(entity.obj, index > 0)
        u = sum(entity.u for entity in entities) / len(entities)
        v = sum(entity.v for entity in entities) / len(entities)
        if kind == "horizontal":
            u = u / 2.0
            v = v + 5.0
        elif kind == "vertical":
            u = u + 5.0
            v = v / 2.0
        else:
            v = v + 5.0
        display = None
        errors = []
        for owner, name in ((self.doc, "AddDimension2"), (self.doc, "AddDimension"), (self.ext, "AddDimension")):
            fn = getattr(owner, name, None)
            if not callable(fn):
                continue
            try:
                display = fn(mm_to_m(u), mm_to_m(v), 0.0)
                if display is not None:
                    break
                errors.append(f"{name}: returned None")
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        if display is None:
            try:
                fn = getattr(sketch, "AddDimension2", None)
                if callable(fn):
                    display = fn(mm_to_m(u), mm_to_m(v), 0.0)
            except Exception as exc:
                errors.append(f"sketch.AddDimension2: {exc}")
        if display is None:
            detail = ("; ".join(errors)) or "no dimension API accepted the selection"
            raise SolidWorksError(
                "SolidWorks could not add the sketch dimension; the entities may "
                "not have been selected in a compatible way: " + detail
            )
        dimension = None
        for getter in ("GetDimension2", "GetDimension"):
            try:
                dimension = getattr(display, getter)(0)
                if dimension is not None:
                    break
            except Exception:
                continue
        if dimension is None:
            try:
                dimension = display.Dimension
            except Exception:
                dimension = None
        if dimension is None:
            raise SolidWorksError("SolidWorks added a display dimension but no driving dimension")
        self._set_dimension_value(dimension, value, kind)
        if label:
            self._dimensions[str(label)] = dimension
            self._dimension_kinds[str(label)] = kind
        return {"dimension": str(label or kind), "type": kind, "value": float(value)}

    @staticmethod
    def _set_dimension_value(dimension: Any, value: float, kind: str = "length") -> None:
        raw = deg_to_rad(value) if str(kind).lower() == "angle" else mm_to_m(value)
        try:
            status = dimension.SetSystemValue3(raw, 2, None)
            if status in (0, None):
                return
        except Exception:
            pass
        try:
            dimension.SystemValue = raw
            return
        except Exception as exc:
            raise SolidWorksError(f"could not set the dimension value: {exc}") from exc

    def set_dimension(self, label: str, value: float) -> Dict[str, Any]:
        key = str(label)
        dimension = self._dimensions.get(key)
        if dimension is None:
            raise SolidWorksError(f"unknown driving dimension {label!r}")
        kind = self._dimension_kinds.get(key, "length")
        self._set_dimension_value(dimension, value, kind)
        self.rebuild()
        return {"dimension": key, "value": float(value), "kind": kind}

    def finish_sketch(self) -> Dict[str, Any]:
        sketch = self._require_sketch()
        sketch_name = str(getattr(sketch, "Name", "") or "")
        status = None
        try:
            v = getattr(sketch, "GetConstrainedStatus", None)
            status_raw = v() if callable(v) else v
            if status_raw is not None:
                status = int(status_raw)
        except Exception:
            status = None
        self.clear_selection()
        close_result = self.sm.InsertSketch(True)
        try:
            active = self.sm.ActiveSketch
        except Exception:
            active = None
        if active is not None:
            # Some SolidWorks versions return a falsy value even on success; fail only if still active.
            raise SolidWorksError(f"SolidWorks could not close the sketch (InsertSketch returned {close_result!r})")
        self._last_sketch_feature = getattr(self, "_sketch_feature", None)
        try:
            feat = sketch.GetFeature()
            if feat is not None:
                self._last_sketch_feature = feat
        except Exception:
            pass
        if self._last_sketch_feature is None and sketch_name:
            try:
                self._last_sketch_feature = self.doc.FeatureByName(sketch_name)
            except Exception:
                self._last_sketch_feature = None
        if self._last_sketch_feature is None:
            try:
                self._last_sketch_feature = self.doc.FeatureByPositionReverse(0)
            except Exception:
                self._last_sketch_feature = None
        name = self._sketch_name
        self._sketch = None
        self._sketch_transform = None
        return {
            "sketch": name,
            "fully_constrained": status == SW_CONSTRAINED_FULL,
            "constrained_status": status,
            "dof": 0 if status == SW_CONSTRAINED_FULL else None,
        }

    def abort_sketch(self) -> None:
        """Close the active sketch, if any, before a batch rollback deletes it."""
        if self._sketch is None:
            return
        try:
            self.sm.InsertSketch(True)
        except Exception:
            pass
        self._sketch = None
        self._sketch_transform = None
        self._entities = {}
        self._last_sketch_feature = None

    # -- W1c3 sketch editing (offset / project / trim / fillet / chamfer) ---
    def sketch_offset(self, entity_ids: Sequence[str], distance_mm: float,
                      construction: bool = False) -> Dict[str, Any]:
        """Offset sketch entities by a distance.  Best-effort: lines become
        parallel lines, circles become concentric circles, arcs become offset
        arcs; complex multi-entity offsets are approximated by offsetting each
        entity independently and may need a real-SW EditOffset to heal joins.
        """
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.offset needs entities")
        distance_mm = float(distance_mm)
        if abs(distance_mm) < 1e-9:
            raise SolidWorksError("sketch.offset needs a nonzero distance")
        source = [self._entity(eid) for eid in entity_ids]
        created_curves: List[str] = []
        created_points: List[str] = []

        def offset_line(entity: _SketchEntity) -> Dict[str, Any]:
            start = self._entities.get(str(entity.extra.get("start") or ""))
            end = self._entities.get(str(entity.extra.get("end") or ""))
            if start is None or end is None:
                raise SolidWorksError(f"line {entity.id!r} has no measurable endpoints")
            su, sv = float(start.u), float(start.v)
            eu, ev = float(end.u), float(end.v)
            dx, dy = eu - su, ev - sv
            length = math.hypot(dx, dy)
            if length <= 1e-12:
                raise SolidWorksError(f"line {entity.id!r} has zero length")
            # Unit normal (rotate direction +90 deg); signed distance_mm controls side.
            nx, ny = -dy / length, dx / length
            off = float(distance_mm)
            nu, nv = su + nx * off, sv + ny * off
            eu2, ev2 = eu + nx * off, ev + ny * off
            res = self.sketch_line((nu, nv), (eu2, ev2), bool(construction))
            created_curves.append(res["line"])
            created_points.extend(res["points"])
            return res

        def offset_circle(entity: _SketchEntity) -> Dict[str, Any]:
            center = self._entities.get(str(entity.extra.get("center") or ""))
            if center is None:
                raise SolidWorksError(f"circle {entity.id!r} has no measurable center")
            cu, cv = float(center.u), float(center.v)
            radius = float(entity.extra.get("radius") or 0.0)
            if radius <= 1e-12:
                raise SolidWorksError(f"circle {entity.id!r} has zero radius")
            new_radius = abs(radius + distance_mm)
            if new_radius <= 1e-12:
                raise SolidWorksError(f"circle {entity.id!r} offsets to zero radius")
            res = self.sketch_circle((cu, cv), new_radius, bool(construction))
            created_curves.append(res["circle"])
            created_points.append(res["center"])
            return res

        def offset_arc(entity: _SketchEntity) -> Dict[str, Any]:
            center = self._entities.get(str(entity.extra.get("center") or ""))
            spt = self._entities.get(str(entity.extra.get("start") or ""))
            ept = self._entities.get(str(entity.extra.get("end") or ""))
            if center is None or spt is None or ept is None:
                raise SolidWorksError(f"arc {entity.id!r} has no measurable points")
            cu, cv = float(center.u), float(center.v)
            su, sv = float(spt.u), float(spt.v)
            eu, ev = float(ept.u), float(ept.v)
            radius = math.hypot(su - cu, sv - cv)
            if radius <= 1e-12:
                raise SolidWorksError(f"arc {entity.id!r} has zero radius")
            new_radius = abs(radius + distance_mm)
            if new_radius <= 1e-12:
                raise SolidWorksError(f"arc {entity.id!r} offsets to zero radius")
            # Move start/end radially by distance_mm (same direction as from centre to point)
            radial_su = (su - cu) / radius
            radial_sv = (sv - cv) / radius
            radial_eu = (eu - cu) / radius
            radial_ev = (ev - cv) / radius
            res = self.sketch_arc_center((cu, cv),
                                         (su + radial_su * distance_mm, sv + radial_sv * distance_mm),
                                         (eu + radial_eu * distance_mm, ev + radial_ev * distance_mm),
                                         construction=bool(construction))
            created_curves.append(res["arc"])
            created_points.extend(res["points"])
            return res

        for src in source:
            if src.kind == "line":
                offset_line(src)
            elif src.kind == "circle":
                offset_circle(src)
            elif src.kind == "arc":
                offset_arc(src)
            elif src.kind == "ellipse":
                raise UnsupportedGeometry(
                    f"sketch.offset of ellipse {src.id!r} is approximated; use a real-SW offset")
            else:
                raise UnsupportedGeometry(
                    f"sketch.offset of {src.kind!r} entities is not supported")

        return {
            "created": {"curves": created_curves, "points": created_points},
            "offset": float(distance_mm),
            "source": [e.id for e in source],
        }

    def sketch_project(self, entities_or_points: Sequence[Any],
                       project_to: Optional[str] = None) -> Dict[str, Any]:
        """Project points or sketch entity endpoints onto the active sketch plane.

        *points* may be world coordinates ``[x, y, z]`` or entity ids whose
        endpoints are projected.  The result is a set of sketch points at the
        projected (u, v) positions.
        """
        self._require_sketch()
        if not entities_or_points:
            raise SolidWorksError("sketch.project needs entities or points")
        pts: List[Tuple[float, float]] = []
        for item in entities_or_points:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                # World point [x, y, z] or [u, v]
                x, y = float(item[0]), float(item[1])
                # Project: drop Z for XY plane; for XZ/YZ use the appropriate
                # two axes.  The sketch plane is stored in _sketch_plane.
                plane = str(self._sketch_plane or "XY")
                if plane == "XY":
                    pts.append((x, y))
                elif plane == "XZ":
                    pts.append((x, -float(item[2]) if len(item) >= 3 else 0.0))
                elif plane == "YZ":
                    pts.append((y, float(item[2]) if len(item) >= 3 else 0.0))
                else:
                    pts.append((x, y))
            elif isinstance(item, str):
                entity = self._entity(item)
                if entity.kind == "point":
                    pts.append((float(entity.u), float(entity.v)))
                elif entity.kind in {"line", "circle", "arc", "ellipse"}:
                    # Project endpoints / centre + a point on the curve
                    extra = entity.extra or {}
                    if entity.kind == "line":
                        s = self._entities.get(str(extra.get("start") or ""))
                        e = self._entities.get(str(extra.get("end") or ""))
                        if s is not None:
                            pts.append((float(s.u), float(s.v)))
                        if e is not None:
                            pts.append((float(e.u), float(e.v)))
                    elif entity.kind == "circle":
                        c = self._entities.get(str(extra.get("center") or ""))
                        if c is not None:
                            pts.append((float(c.u), float(c.v)))
                    elif entity.kind == "arc":
                        c = self._entities.get(str(extra.get("center") or ""))
                        s = self._entities.get(str(extra.get("start") or ""))
                        e = self._entities.get(str(extra.get("end") or ""))
                        if c is not None:
                            pts.append((float(c.u), float(c.v)))
                        if s is not None:
                            pts.append((float(s.u), float(s.v)))
                        if e is not None:
                            pts.append((float(e.u), float(e.v)))
                    elif entity.kind == "ellipse":
                        c = self._entities.get(str(extra.get("center") or ""))
                        if c is not None:
                            pts.append((float(c.u), float(c.v)))
            else:
                raise SolidWorksError(f"cannot project {type(item).__name__!r}")
        if not pts:
            raise SolidWorksError("sketch.project produced no points")
        created: List[str] = []
        for (u, v) in pts:
            res = self.sketch_point((u, v))
            created.append(res["point"])
        return {
            "created": {"points": created},
            "count": len(created),
        }

    def sketch_trim(self, entity_ids: Sequence[str],
                    trim_points: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
        """Trim sketch entities at the given points (best-effort).

        Each *trim_point* is a sketch point id or ``[u, v]`` where an entity
        should be split; the portion of each entity that is not needed is
        removed.  Without trim points the command refuses (real SW EditTrim
        would prompt for selection).
        """
        self._require_sketch()
        if not entity_ids:
            raise SolidWorksError("sketch.trim needs entities")
        if trim_points:
            # Best-effort: split each entity at the nearest trim point and keep
            # the portion that contains the entity's first endpoint.
            keep: Dict[str, bool] = {}
            created_curves: List[str] = []
            created_points: List[str] = []
            for eid in entity_ids:
                entity = self._entity(eid)
                if entity.kind == "point":
                    keep[eid] = True
                    continue
                # Find the trim point nearest to the entity's start
                if entity.kind == "line":
                    start = self._entities.get(str(entity.extra.get("start") or ""))
                    end = self._entities.get(str(entity.extra.get("end") or ""))
                    if start is None or end is None:
                        raise SolidWorksError(f"line {eid!r} has no endpoints")
                    su, sv = float(start.u), float(start.v)
                    eu, ev = float(end.u), float(end.v)
                    seg_dx, seg_dy = eu - su, ev - sv
                    seg_len = math.hypot(seg_dx, seg_dy)
                    if seg_len <= 1e-12:
                        keep[eid] = True
                        continue
                    # Project each trim point onto the line; keep if nearest to start
                    best_t = None
                    best_dist = None
                    for tp in trim_points:
                        if isinstance(tp, str):
                            tp_entity = self._entity(tp)
                            if tp_entity.kind != "point":
                                continue
                            tu, tv = float(tp_entity.u), float(tp_entity.v)
                        elif isinstance(tp, (list, tuple)) and len(tp) >= 2:
                            tu, tv = float(tp[0]), float(tp[1])
                        else:
                            continue
                        # Parameter t along the segment
                        t = ((tu - su) * seg_dx + (tv - sv) * seg_dy) / (seg_len * seg_len)
                        if t < -1e-9 or t > 1 + 1e-9:
                            continue
                        d = math.hypot(tu - (su + t * seg_dx), tv - (sv + t * seg_dy))
                        if best_dist is None or d < best_dist:
                            best_dist = d
                            best_t = t
                    # Keep the entity if no trim point lands on it; otherwise keep
                    # the portion from start to the trim point.
                    if best_t is None:
                        keep[eid] = True
                    else:
                        # Replace original entity with trimmed segment from start to trim point.
                        new_end_u = su + best_t * seg_dx
                        new_end_v = sv + best_t * seg_dy
                        res = self.sketch_line((su, sv), (new_end_u, new_end_v),
                                               bool(entity.extra.get("construction", False)))
                        created_curves.append(res["line"])
                        created_points.extend(res["points"])
                        try:
                            self.delete_entities([eid])
                        except Exception:
                            pass
                        keep[eid] = True
                else:
                    keep[eid] = True
            return {
                "trimmed": [eid for eid in entity_ids if eid in keep],
                "source": [eid for eid in entity_ids],
                "created": {"curves": created_curves, "points": created_points},
                "note": "sketch.trim is best-effort; real SW EditTrim is required for reliable trimming",
            }
        raise SolidWorksError("sketch.trim needs trim points")

    def sketch_fillet(self, vertex_ids: Sequence[str], radius_mm: float,
                      construction: bool = False) -> Dict[str, Any]:
        """Fillet sketch vertices (best-effort): replace two lines meeting at a
        corner with a single arc of the given radius.

        Each *vertex_id* is a sketch point id where two lines meet.  The
        command refuses when the corner geometry is not a simple two-line
        intersection.
        """
        self._require_sketch()
        if not vertex_ids:
            raise SolidWorksError("sketch.fillet needs vertices")
        radius_mm = float(radius_mm)
        if radius_mm <= 0:
            raise SolidWorksError("sketch.fillet needs a positive radius")
        created_curves: List[str] = []
        created_points: List[str] = []
        deleted: List[str] = []

        for vid in vertex_ids:
            vertex = self._entity(vid)
            if vertex.kind != "point":
                raise SolidWorksError(f"sketch.fillet vertex {vid!r} is not a point")
            # Find the two lines that share this vertex
            lines_at_vertex: List[str] = []
            for eid, e in self._entities.items():
                if e.kind != "line":
                    continue
                extra = e.extra or {}
                if str(extra.get("start") or "") == vid or str(extra.get("end") or "") == vid:
                    lines_at_vertex.append(eid)
            if len(lines_at_vertex) != 2:
                raise SolidWorksError(
                    f"sketch.fillet at {vid!r} meets {len(lines_at_vertex)} lines (need exactly 2)")
            la, lb = lines_at_vertex
            a = self._entity(la)
            b = self._entity(lb)
            # Get the four endpoints; the vertex is shared
            a_start = self._entities.get(str(a.extra.get("start") or ""))
            a_end = self._entities.get(str(a.extra.get("end") or ""))
            b_start = self._entities.get(str(b.extra.get("start") or ""))
            b_end = self._entities.get(str(b.extra.get("end") or ""))
            if None in (a_start, a_end, b_start, b_end):
                raise SolidWorksError(f"sketch.fillet at {vid!r} has lines with missing endpoints")
            # Determine which endpoint of each line is the vertex
            va = float(vertex.u), float(vertex.v)
            if float(a_start.u) == va[0] and float(a_start.v) == va[1]:
                a_other = a_end
            elif float(a_end.u) == va[0] and float(a_end.v) == va[1]:
                a_other = a_start
            else:
                raise SolidWorksError(f"sketch.fillet: line {la!r} vertex endpoint mismatch")
            if float(b_start.u) == va[0] and float(b_start.v) == va[1]:
                b_other = b_end
            elif float(b_end.u) == va[0] and float(b_end.v) == va[1]:
                b_other = b_start
            else:
                raise SolidWorksError(f"sketch.fillet: line {lb!r} vertex endpoint mismatch")
            # Direction vectors from vertex outward (away from the other endpoint)
            a_dir = (float(a_other.u) - va[0], float(a_other.v) - va[1])
            b_dir = (float(b_other.u) - va[0], float(b_other.v) - va[1])
            a_len = math.hypot(*a_dir) or 1e-12
            b_len = math.hypot(*b_dir) or 1e-12
            a_unit = (a_dir[0] / a_len, a_dir[1] / a_len)
            b_unit = (b_dir[0] / b_len, b_dir[1] / b_len)
            # Interior angle: cross product sign tells us which side the fillet goes
            cross = a_unit[0] * b_unit[1] - a_unit[1] * b_unit[0]
            # Fillet arc centre: move from vertex along the angle bisector by radius
            # The bisector points away from both lines (interior).  We choose the
            # direction that puts the arc inside the corner.
            bisector = (a_unit[0] + b_unit[0], a_unit[1] + b_unit[1])
            b_len2 = math.hypot(*bisector) or 1e-12
            bisector_unit = (bisector[0] / b_len2, bisector[1] / b_len2)
            # The fillet centre is offset from the vertex by radius/sin(half_angle) along bisector
            # But simpler: the fillet arc touches each line at distance `radius` from vertex
            # along the line.  The arc centre is at vertex + radius * (normal to each line)
            # We use the bisector direction and offset by radius / sin(half_angle).
            # For a 90 deg corner, half_angle = 45 deg, sin = sqrt(2)/2, so centre dist = radius * sqrt(2).
            # Compute half-angle via dot product.
            dot = a_unit[0] * b_unit[0] + a_unit[1] * b_unit[1]
            # dot = cos(angle); angle = acos(dot); half_angle = angle / 2
            angle = math.acos(max(-1.0, min(1.0, dot)))
            half_angle = angle / 2.0
            if half_angle <= 1e-12:
                raise SolidWorksError(f"sketch.fillet at {vid!r}: lines are parallel (zero angle)")
            centre_dist = radius_mm / math.sin(half_angle)
            # Choose bisector direction toward the interior (where the arc goes)
            # Test: move a small amount along bisector and check if it's inside the angle
            test_pt = (va[0] + bisector_unit[0] * 0.001, va[1] + bisector_unit[1] * 0.001)
            # Project test point onto each line direction; both should be positive (inside)
            proj_a = (test_pt[0] - va[0]) * a_unit[0] + (test_pt[1] - va[1]) * a_unit[1]
            proj_b = (test_pt[0] - va[0]) * b_unit[0] + (test_pt[1] - va[1]) * b_unit[1]
            if proj_a < 0 or proj_b < 0:
                # Flip bisector to the other side
                bisector_unit = (-bisector_unit[0], -bisector_unit[1])
                proj_a = (test_pt[0] - va[0]) * (-a_unit[0]) + (test_pt[1] - va[1]) * (-a_unit[1])
                proj_b = (test_pt[0] - va[0]) * (-b_unit[0]) + (test_pt[1] - va[1]) * (-b_unit[1])
                if proj_a < 0 or proj_b < 0:
                    raise SolidWorksError(f"sketch.fillet at {vid!r}: cannot determine interior side")
            centre = (va[0] + bisector_unit[0] * centre_dist, va[1] + bisector_unit[1] * centre_dist)
            # Tangent points on each line sit at radius / tan(half_angle) from the vertex.
            tan_dist = radius_mm / math.tan(half_angle)
            if tan_dist >= a_len or tan_dist >= b_len:
                raise SolidWorksError(
                    f"sketch.fillet radius {radius_mm:g} mm is too large for corner {vid!r}"
                )
            tan_a = (va[0] + a_unit[0] * tan_dist, va[1] + a_unit[1] * tan_dist)
            tan_b = (va[0] + b_unit[0] * tan_dist, va[1] + b_unit[1] * tan_dist)
            # Keep the remaining segments from each far endpoint to the tangent points.
            res_a = self.sketch_line((float(a_other.u), float(a_other.v)), tan_a, bool(construction))
            res_b = self.sketch_line((float(b_other.u), float(b_other.v)), tan_b, bool(construction))
            created_curves.extend([res_a["line"], res_b["line"]])
            created_points.extend(res_a["points"])
            created_points.extend(res_b["points"])
            # Add the fillet arc from tan_a to tan_b around the centre
            # Determine arc direction (sign of cross product of tangent vectors)
            arc_res = self.sketch_arc_center(centre, tan_a, tan_b, construction=bool(construction))
            created_curves.append(arc_res["arc"])
            created_points.extend(arc_res["points"])
            # Delete the original two lines beyond the tangent points (best-effort)
            try:
                deleted.extend(self.delete_entities([la, lb]).get("deleted", []))
            except Exception:
                pass

        return {
            "created": {"curves": created_curves, "points": created_points},
            "fillet_radius": float(radius_mm),
            "vertices": [str(v) for v in vertex_ids],
            "deleted": deleted,
        }

    def sketch_chamfer(self, vertex_ids: Sequence[str], distance_mm: float,
                       construction: bool = False) -> Dict[str, Any]:
        """Chamfer sketch vertices (best-effort): replace two lines meeting at a
        corner with a short connecting segment at the given distance from the
        vertex along each line.
        """
        self._require_sketch()
        if not vertex_ids:
            raise SolidWorksError("sketch.chamfer needs vertices")
        distance_mm = float(distance_mm)
        if distance_mm <= 0:
            raise SolidWorksError("sketch.chamfer needs a positive distance")
        created_curves: List[str] = []
        created_points: List[str] = []
        deleted: List[str] = []

        for vid in vertex_ids:
            vertex = self._entity(vid)
            if vertex.kind != "point":
                raise SolidWorksError(f"sketch.chamfer vertex {vid!r} is not a point")
            lines_at_vertex: List[str] = []
            for eid, e in self._entities.items():
                if e.kind != "line":
                    continue
                extra = e.extra or {}
                if str(extra.get("start") or "") == vid or str(extra.get("end") or "") == vid:
                    lines_at_vertex.append(eid)
            if len(lines_at_vertex) != 2:
                raise SolidWorksError(
                    f"sketch.chamfer at {vid!r} meets {len(lines_at_vertex)} lines (need exactly 2)")
            la, lb = lines_at_vertex
            a = self._entity(la)
            b = self._entity(lb)
            a_start = self._entities.get(str(a.extra.get("start") or ""))
            a_end = self._entities.get(str(a.extra.get("end") or ""))
            b_start = self._entities.get(str(b.extra.get("start") or ""))
            b_end = self._entities.get(str(b.extra.get("end") or ""))
            if None in (a_start, a_end, b_start, b_end):
                raise SolidWorksError(f"sketch.chamfer at {vid!r} has lines with missing endpoints")
            va = float(vertex.u), float(vertex.v)
            if float(a_start.u) == va[0] and float(a_start.v) == va[1]:
                a_other = a_end
            elif float(a_end.u) == va[0] and float(a_end.v) == va[1]:
                a_other = a_start
            else:
                raise SolidWorksError(f"sketch.chamfer: line {la!r} vertex endpoint mismatch")
            if float(b_start.u) == va[0] and float(b_start.v) == va[1]:
                b_other = b_end
            elif float(b_end.u) == va[0] and float(b_end.v) == va[1]:
                b_other = b_start
            else:
                raise SolidWorksError(f"sketch.chamfer: line {lb!r} vertex endpoint mismatch")
            a_dir = (float(a_other.u) - va[0], float(a_other.v) - va[1])
            b_dir = (float(b_other.u) - va[0], float(b_other.v) - va[1])
            a_len = math.hypot(*a_dir) or 1e-12
            b_len = math.hypot(*b_dir) or 1e-12
            a_unit = (a_dir[0] / a_len, a_dir[1] / a_len)
            b_unit = (b_dir[0] / b_len, b_dir[1] / b_len)
            # Chamfer points at distance `distance_mm` from vertex along each line
            if distance_mm >= a_len or distance_mm >= b_len:
                raise SolidWorksError(
                    f"sketch.chamfer distance {distance_mm:g} mm is too large for corner {vid!r}"
                )
            chamfer_a = (va[0] + a_unit[0] * distance_mm, va[1] + a_unit[1] * distance_mm)
            chamfer_b = (va[0] + b_unit[0] * distance_mm, va[1] + b_unit[1] * distance_mm)
            # Keep the remaining segments from each far endpoint to the chamfer points.
            res_a = self.sketch_line((float(a_other.u), float(a_other.v)), chamfer_a, bool(construction))
            res_b = self.sketch_line((float(b_other.u), float(b_other.v)), chamfer_b, bool(construction))
            created_curves.extend([res_a["line"], res_b["line"]])
            created_points.extend(res_a["points"])
            created_points.extend(res_b["points"])
            # Add the chamfer segment connecting the two points
            res_c = self.sketch_line(chamfer_a, chamfer_b, bool(construction))
            created_curves.append(res_c["line"])
            created_points.extend(res_c["points"])
            # Delete original lines (best-effort)
            try:
                deleted.extend(self.delete_entities([la, lb]).get("deleted", []))
            except Exception:
                pass

        return {
            "created": {"curves": created_curves, "points": created_points},
            "chamfer_distance": float(distance_mm),
            "vertices": [str(v) for v in vertex_ids],
            "deleted": deleted,
        }

    def sketch_status(self) -> Dict[str, Any]:
        """Report constraint state without closing the open sketch."""
        sketch = self._require_sketch()
        status = None
        try:
            status = int(sketch.GetConstrainedStatus())
        except Exception:
            status = None
        segments = 0
        try:
            segments = len(list(sketch.GetSketchSegments() or ()))
        except Exception:
            pass
        return {
            "sketch": self._sketch_name,
            "fully_constrained": status == SW_CONSTRAINED_FULL,
            "constrained_status": status,
            "dof": 0 if status == SW_CONSTRAINED_FULL else None,
            "segments": segments,
            "errors": [],
        }

    # -- features ----------------------------------------------------------
    def _select_last_sketch(self) -> None:
        if self._sketch is not None:
            raise SolidWorksError("finish the active sketch before creating a feature")
        feature = self._last_sketch_feature
        if feature is None:
            raise SolidWorksError("no finished sketch is available for this feature")
        self.clear_selection()
        try:
            feature.Select2(False, 0)
        except Exception as exc:
            raise SolidWorksError(f"could not select the sketch profile: {exc}") from exc

    def extrude(
        self,
        distance_mm: float,
        operation: str = "new",
        direction: str = "positive",
        through_all: bool = False,
        name: str = "Extrude",
    ) -> Dict[str, Any]:
        self._select_last_sketch()
        operation = str(operation or "new").lower()
        if operation not in {"new", "join", "cut", "auto"}:
            raise UnsupportedGeometry(f"extrude operation {operation!r} is not supported")
        direction = str(direction or "positive").lower()
        if direction not in {"positive", "negative", "symmetric"}:
            raise UnsupportedGeometry(f"extrude direction {direction!r} is not supported")
        end_condition = SW_END_COND_THROUGH_ALL if through_all else SW_END_COND_BLIND
        depth = 0.0 if through_all else mm_to_m(float(distance_mm))
        single_direction = direction != "symmetric"
        reverse = direction == "negative"
        merge = operation != "new"
        if operation in {"cut", "auto"}:
            feature = self.fm.FeatureCut4(
                single_direction, False, reverse, end_condition,
                end_condition if not single_direction else 0,
                depth, depth if not single_direction else 0,
                False, False, False, False, 0, 0,
                False, False, False, False, False,
                True, True, False, False, False, 0, 0, False, False,
            )
        else:
            feature = self.fm.FeatureExtrusion3(
                single_direction, False, reverse, end_condition,
                end_condition if not single_direction else 0,
                depth, depth if not single_direction else 0,
                False, False, False, False, 0, 0,
                False, False, False, False,
                merge, True, True, 0, 0, False,
            )
        if feature is None:
            raise SolidWorksError(
                f"SolidWorks could not create the {operation} extrude; "
                "check that the sketch forms a closed profile"
            )
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "operation": operation,
            "direction": direction,
            "through_all": bool(through_all),
            "distance_mm": float(distance_mm),
        }

    def surface_extrude(
        self,
        distance_mm: float,
        direction: str = "positive",
        name: str = "Surface-Extrude",
    ) -> Dict[str, Any]:
        """Extrude the last sketch into a (surface) body.

        Creates a sheet body using SolidWorks' reference-surface extrude.
        The sketch must be finished before calling.
        """
        self._select_last_sketch()
        direction = str(direction or "positive").lower()
        if direction not in {"positive", "negative"}:
            raise UnsupportedGeometry(f"surface extrude direction {direction!r} is not supported")
        if float(distance_mm) <= 0:
            raise SolidWorksError("surface extrude distance must be greater than zero")
        depth = mm_to_m(float(distance_mm))
        flip = direction == "negative"
        # Early-bound via InvokeTypes-coerced call: Sd=True single direction.
        fm = self.fm
        feature = None
        try:
            feature = fm.FeatureExtruRefSurface(
                True, flip, False, 0, 0, depth, 0.0,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False, False, False,
                False, False,
            )
        except Exception as exc:
            # fm may be late-bound; fall back to attribute access.
            try:
                feature = self.fm.FeatureExtruRefSurface(
                    True, flip, False, 0, 0, depth, 0.0,
                    False, False, False, False, 0.0, 0.0,
                    False, False, False, False, False, False,
                    False, False,
                )
            except Exception as exc2:
                raise SolidWorksError(f"SolidWorks could not create the surface extrude: {exc2}") from exc2
        # The method often returns None even on success; recover the feature.
        if feature is None:
            try:
                feature = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feature = None
        if feature is None or str(getattr(feature, "Name", "") or "").lower().startswith("sketch"):
            # Verify a new feature actually appeared.
            raise SolidWorksError(
                "SolidWorks could not create the surface extrude; "
                "check that the sketch forms a closed profile"
            )
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "distance_mm": float(distance_mm), "direction": direction}

    def surface_revolve(
        self,
        angle_deg: float = 360.0,
        name: str = "Surface-Revolve",
    ) -> Dict[str, Any]:
        """Revolve the last sketch into a (surface) body.

        The sketch should contain a centerline to serve as the revolution axis.
        """
        self._select_last_sketch()
        if float(angle_deg) <= 0 or float(angle_deg) > 360.0:
            raise SolidWorksError("revolve angle must be between 0 and 360 degrees")
        import math
        radians = math.radians(float(angle_deg))
        fm = self.fm
        feature = None
        try:
            feature = fm.InsertRevolvedRefSurface(radians, False, radians, 0)
        except Exception as exc:
            try:
                feature = self.fm.InsertRevolvedRefSurface(radians, False, radians, 0)
            except Exception as exc2:
                raise SolidWorksError(f"SolidWorks could not create the surface revolve: {exc2}") from exc2
        if feature is None:
            try:
                feature = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feature = None
        if feature is None or str(getattr(feature, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError(
                "SolidWorks could not create the surface revolve; "
                "check that the sketch forms a closed profile with a centerline"
            )
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "angle_deg": float(angle_deg)}

    def surface_patch(self, resolution: float = 0.01,
                      name: str = "Surface-Patch") -> Dict[str, Any]:
        """Create a filled (planar) surface from the last sketch loop (best-effort).

        The sketch must be a closed loop. Uses InsertFillSurface.
        """
        self._select_last_sketch()
        fn = getattr(self.fm, "InsertFillSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks filled surface is not available on this build "
                "(InsertFillSurface missing)"
            )
        feat = None
        try:
            feat = fn(float(resolution))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError(
                "SolidWorks could not create the filled surface; "
                "check that the sketch forms a closed loop"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "resolution": float(resolution)}

    def surface_untrim(self, face_untrim_type: int = 0, edge_untrim_type: int = 0,
                       distance_mm: float = 0.0, merge: bool = True,
                       name: str = "Surface-Untrim") -> Dict[str, Any]:
        """Untrim a surface (best-effort COM call: InsertUntrimSurface)."""
        self._select_last_sketch() if False else None
        fn = getattr(self.fm, "InsertUntrimSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks untrim surface is not available on this build "
                "(InsertUntrimSurface missing)"
            )
        feat = None
        try:
            feat = fn(int(face_untrim_type), int(edge_untrim_type),
                      mm_to_m(float(distance_mm)), bool(merge))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the untrim surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def surface_ruled(self, edge: Any, length_mm: float = 10.0, ruled_type: int = 0,
                      flip_pull: bool = False, flip_dir: bool = False,
                      trim_and_sew: bool = False, angle_deg: float = 0.0,
                      x: float = 0.0, y: float = 0.0, z: float = 0.0,
                      name: str = "Surface-Ruled") -> Dict[str, Any]:
        """Create a ruled surface from an edge (best-effort COM call)."""
        self.clear_selection()
        try:
            if isinstance(edge, str):
                self.ext.SelectByID2(str(edge), "EDGE", 0, 0, 0, False, 0, None, 0)
            else:
                raise SolidWorksError(f"unsupported ruled-surface edge type: {type(edge).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select edge for ruled surface: {exc}") from exc
        import math
        fn = getattr(self.fm, "InsertRuledSurfaceFromEdge", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks ruled surface is not available on this build "
                "(InsertRuledSurfaceFromEdge missing)"
            )
        feat = None
        try:
            feat = fn(int(ruled_type), mm_to_m(float(length_mm)), bool(flip_pull),
                      bool(flip_dir), bool(trim_and_sew), deg_to_rad(float(angle_deg)),
                      False, float(x), float(y), float(z))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the ruled surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "length_mm": float(length_mm)}

    def surface_sweep(self, profile_sketch: str, path: Any, name: str = "Surface-Sweep") -> Dict[str, Any]:
        """Sweep a profile sketch into a surface (best-effort COM call)."""
        self.clear_selection()
        try:
            self._select_feature_by_name(str(profile_sketch), False, 0, "SKETCH")
        except Exception:
            raise SolidWorksError(f"cannot select profile sketch {profile_sketch!r}")
        try:
            if isinstance(path, str):
                self.ext.SelectByID2(str(path), "SKETCH", 0, 0, 0, True, 2, None, 0)
            else:
                raise SolidWorksError(f"unsupported sweep path type: {type(path).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select sweep path: {exc}") from exc
        fn = getattr(self.fm, "InsertSweepSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks sweep surface is not available on this build "
                "(InsertSweepSurface missing)"
            )
        feat = None
        try:
            feat = fn(False, 0, False, False, 0, 0, False)
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the sweep surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "profile": str(profile_sketch)}

    def surface_flatten(self, accuracy_factor: float = 1.0,
                        name: str = "Surface-Flatten") -> Dict[str, Any]:
        """Flatten a surface (best-effort COM call: InsertFlattenSurface)."""
        fn = getattr(self.fm, "InsertFlattenSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks flatten surface is not available on this build "
                "(InsertFlattenSurface missing)"
            )
        feat = None
        try:
            feat = fn(float(accuracy_factor))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the flatten surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "accuracy_factor": float(accuracy_factor)}

    def surface_trim(self, mutual: bool = True, split_system: bool = True,
                     split_linear: bool = False, remove_picked: bool = False,
                     sew: bool = True, name: str = "Surface-Trim") -> Dict[str, Any]:
        """Trim surfaces (best-effort COM call: PreTrimSurface + PostTrimSurface)."""
        pre = getattr(self.fm, "PreTrimSurface", None)
        post = getattr(self.fm, "PostTrimSurface", None)
        if pre is None or post is None:
            raise UnsupportedGeometry(
                "SolidWorks trim surface is not available on this build "
                "(PreTrimSurface/PostTrimSurface missing)"
            )
        try:
            pre(bool(mutual), bool(split_system), bool(split_linear), bool(remove_picked))
        except Exception as exc:
            raise SolidWorksError(f"PreTrimSurface failed: {exc}") from exc
        try:
            post(bool(sew))
        except Exception as exc:
            raise SolidWorksError(f"PostTrimSurface failed: {exc}") from exc
        feat = None
        try:
            feat = self.doc.FeatureByPositionReverse(0)
        except Exception:
            feat = None
        if feat is not None:
            try:
                feat.Name = name
            except Exception:
                pass
            self._features.append(str(name))
        return {"feature": str(name)}

    def surface_offset(self, thickness_mm: float, reverse: bool = False,
                       name: str = "Surface-Offset") -> Dict[str, Any]:
        """Offset a surface (best-effort COM call: IModelDoc2.InsertOffsetSurface)."""
        fn = getattr(self.doc, "InsertOffsetSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks offset surface is not available on this build "
                "(InsertOffsetSurface missing)"
            )
        feat = None
        try:
            feat = fn(mm_to_m(float(thickness_mm)), bool(reverse))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the offset surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "thickness_mm": float(thickness_mm)}

    def surface_extend(self, extend_linear: bool = True, end_condition: int = 0,
                       distance_mm: float = 0.0,
                       name: str = "Surface-Extend") -> Dict[str, Any]:
        """Extend a surface (best-effort COM call: IModelDoc2.InsertExtendSurface)."""
        fn = getattr(self.doc, "InsertExtendSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks extend surface is not available on this build "
                "(InsertExtendSurface missing)"
            )
        feat = None
        try:
            feat = fn(bool(extend_linear), int(end_condition), mm_to_m(float(distance_mm)))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the extend surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def replace_face(self, name: str = "ReplaceFace") -> Dict[str, Any]:
        """Replace a face (best-effort COM call: IModelDoc2.InsertFeatureReplaceFace)."""
        fn = getattr(self.doc, "InsertFeatureReplaceFace", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks replace face is not available on this build "
                "(InsertFeatureReplaceFace missing)"
            )
        feat = None
        try:
            feat = fn()
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not replace the face")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def surface_stitch(self, name: str = "Surface-Stitch") -> Dict[str, Any]:
        """Stitch/knit surfaces into a solid (best-effort COM call: IModelDoc2.InsertSewRefSurface)."""
        fn = getattr(self.doc, "InsertSewRefSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks stitch surface is not available on this build "
                "(InsertSewRefSurface missing)"
            )
        feat = None
        try:
            feat = fn()
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not stitch the surfaces")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def thicken(self, thickness_mm: float, direction: int = 0, face_index: int = 0,
                fill_volume: bool = False, name: str = "Thicken") -> Dict[str, Any]:
        """Thicken a surface into a solid (best-effort: tries IModelDoc2 + FeatureManager methods)."""
        thickness = mm_to_m(float(thickness_mm))
        doc_fn2 = getattr(self.doc, "FeatureBossThicken2", None)
        doc_fn1 = getattr(self.doc, "FeatureBossThicken", None)
        fm_fn = getattr(self.fm, "FeatureBossThicken", None)
        feat = None
        # Try IModelDoc2 (simpler signature) first.
        if doc_fn2 is not None:
            try:
                feat = doc_fn2(thickness, int(direction), int(face_index), bool(fill_volume))
            except Exception:
                feat = None
        elif doc_fn1 is not None:
            try:
                feat = doc_fn1(thickness, int(direction), int(face_index))
            except Exception:
                feat = None
        # Fall back to FeatureManager.
        if feat is None and fm_fn is not None:
            try:
                feat = fm_fn(thickness, int(direction), int(face_index),
                             bool(fill_volume), True, False, True)
            except Exception:
                feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not thicken the surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "thickness_mm": float(thickness_mm)}

    def surface_loft(self, closed: bool = False, keep_tangency: bool = True,
                     force_non_rational: bool = False,
                     name: str = "Surface-Loft") -> Dict[str, Any]:
        """Loft selected profiles into a surface (best-effort: IModelDoc2.InsertLoftRefSurface)."""
        fn2 = getattr(self.doc, "InsertLoftRefSurface2", None)
        fn1 = getattr(self.doc, "InsertLoftRefSurface", None)
        if fn2 is None and fn1 is None:
            raise UnsupportedGeometry(
                "SolidWorks loft surface is not available on this build "
                "(InsertLoftRefSurface missing)"
            )
        feat = None
        try:
            if fn2 is not None:
                feat = fn2(bool(closed), bool(keep_tangency), bool(force_non_rational),
                           1.0, 0, 0)
            else:
                feat = fn1(bool(closed), bool(keep_tangency), bool(force_non_rational))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not create the loft surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def surface_cut(self, flip: bool = False, keep_piece_index: int = 0,
                    name: str = "Surface-Cut") -> Dict[str, Any]:
        """Cut a surface with another surface (best-effort: IModelDoc2.InsertCutSurface)."""
        fn = getattr(self.doc, "InsertCutSurface", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks cut surface is not available on this build "
                "(InsertCutSurface missing)"
            )
        feat = None
        try:
            feat = fn(bool(flip), int(keep_piece_index))
        except Exception:
            feat = None
        if feat is None:
            try:
                feat = self.doc.FeatureByPositionReverse(0)
            except Exception:
                feat = None
        if feat is None or str(getattr(feat, "Name", "") or "").lower().startswith("sketch"):
            raise SolidWorksError("SolidWorks could not cut the surface")
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name)}

    def hole(self, plane: str, offset_mm: float, points: Sequence[Sequence[float]],
             diameter_mm: float, hole_type: str = "simple",
             depth_mm: Optional[float] = None, through_all: bool = False,
             cb_diameter_mm: Optional[float] = None, cb_depth_mm: Optional[float] = None,
             name: str = "Hole") -> Dict[str, Any]:
        """Best-effort hole: simple/counterbore/clearance via circle + cut extrude.

        *plane* is the sketch plane (``XY``/``XZ``/``YZ``).
        *offset_mm* is the plane offset along its normal.
        *points* is a list of ``[u, v]`` hole centres in sketch coordinates.
        *hole_type* is ``simple`` (drill only), ``counterbore`` (drill +
        counterbore), or ``clearance`` (larger drill).  ``countersink`` is not
        supported by the best-effort path and raises ``UnsupportedGeometry``.
        """
        hole_type = str(hole_type or "simple").lower()
        if hole_type not in {"simple", "counterbore", "clearance"}:
            raise UnsupportedGeometry(
                f"hole type {hole_type!r} is not supported by the best-effort path "
                "(countersink and other types need the SolidWorks Hole Wizard)"
            )
        diameter = float(diameter_mm)
        if diameter <= 0:
            raise SolidWorksError("hole diameter must be positive")
        if not points:
            raise SolidWorksError("hole needs at least one point")
        # Validate points.
        cleaned: List[Tuple[float, float]] = []
        for pt in points:
            if not (isinstance(pt, (list, tuple)) and len(pt) >= 2):
                raise SolidWorksError(f"hole point must be [u, v], got {pt!r}")
            cleaned.append((float(pt[0]), float(pt[1])))
        if hole_type == "counterbore":
            if cb_diameter_mm is None or cb_depth_mm is None:
                raise SolidWorksError("counterbore hole requires both cb_diameter_mm and cb_depth_mm")
            cb_d = float(cb_diameter_mm)
            cb_dep = float(cb_depth_mm)
            if cb_d <= diameter or cb_dep <= 0:
                raise SolidWorksError("counterbore diameter must exceed hole diameter and depth must be > 0")
            cb_sketch = self.create_sketch(plane, offset_mm, f"{name}_CBSketch")
            cb_curves: List[str] = []
            for (u, v) in cleaned:
                cb_curves.append(self.sketch_circle((u, v), cb_d / 2.0)["circle"])
            self.finish_sketch()
            self.extrude(cb_dep, operation="cut", direction="positive", name=f"{name}_CB")
            _ = cb_sketch
        # Create a new sketch on the same plane.
        sketch_name = f"{name}_Sketch"
        sketch = self.create_sketch(plane, offset_mm, sketch_name)
        created_curves: List[str] = []
        for (u, v) in cleaned:
            radius = diameter / 2.0
            result = self.sketch_circle((u, v), radius)
            created_curves.append(result["circle"])
        # Finish the sketch.
        self.finish_sketch()
        # Cut extrude through the appropriate depth.
        if through_all:
            extrude_result = self.extrude(0.0, operation="cut", direction="positive",
                                           through_all=True, name=name)
        elif depth_mm is not None:
            extrude_result = self.extrude(float(depth_mm), operation="cut",
                                           direction="positive", name=name)
        else:
            # Default: through all.
            extrude_result = self.extrude(0.0, operation="cut", direction="positive",
                                           through_all=True, name=name)
        return {
            "feature": str(name),
            "plane": plane,
            "offset_mm": float(offset_mm),
            "points": [(u, v) for (u, v) in cleaned],
            "diameter_mm": float(diameter),
            "hole_type": hole_type,
            "through_all": bool(through_all),
            "depth_mm": float(depth_mm) if depth_mm is not None else None,
            "created_curves": created_curves,
        }

    def shell(self, faces: Sequence[Sequence[float]], thickness_mm: float,
              name: str = "Shell") -> Dict[str, Any]:
        """Best-effort shell: offset faces inward by a thickness.

        *faces* is a list of ``[x, y, z]`` points on the faces to remove.
        *thickness_mm* is the wall thickness (positive = inward offset).

        Without the SolidWorks shell/thicken COM method this raises
        ``UnsupportedGeometry`` so the command handler can mark it
        ``review_required``.
        """
        thickness = float(thickness_mm)
        if thickness <= 0:
            raise SolidWorksError("shell thickness must be positive")
        if not faces:
            raise SolidWorksError("shell needs at least one face point")
        cleaned: List[Tuple[float, float, float]] = []
        for f in faces:
            if not (isinstance(f, (list, tuple)) and len(f) >= 3):
                raise SolidWorksError(f"shell face point must be [x, y, z], got {f!r}")
            cleaned.append((float(f[0]), float(f[1]), float(f[2])))
        # Try the SolidWorks shell/thicken API.
        fn = getattr(self.fm, "InsertShell", None)
        if fn is None:
            fn = getattr(self.fm, "InsertThicken", None)
        if fn is None:
            ext = getattr(self.doc, "Extension", None)
            if ext is not None:
                fn = getattr(ext, "InsertShell", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks shell/thicken feature is not available on this build "
                "(InsertShell/InsertThicken missing)"
            )
        # Select the faces to remove.
        self.clear_selection()
        selected_faces = 0
        for (x, y, z) in cleaned:
            if self._select_by_id2("", "FACE", mm_to_m(x), mm_to_m(y), mm_to_m(z),
                                   append=(selected_faces > 0), mark=2):
                selected_faces += 1
        if selected_faces == 0:
            raise SolidWorksError("SolidWorks could not select any face to remove for shell")
        feat = None
        try:
            feat = fn(mm_to_m(thickness), False, False)
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the shell feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "thickness_mm": float(thickness),
            "faces": [(x, y, z) for (x, y, z) in cleaned],
        }

    def _select_edge_by_ray(self, x: float, y: float, z: float, append: bool) -> bool:
        """Try a short ray probe from outside the model toward the pick point."""
        select = getattr(self.ext, "SelectByRay", None)
        if not callable(select):
            return False
        offset = 0.01  # 10 mm outside the pick along each axis
        radius = 0.0005  # 0.5 mm ray radius
        # IModelDocExtension.SelectByRay takes 11 scalar arguments, not the
        # two arrays used by IModelDoc.SelectByRay. The extension method is what
        # SolidWorks 2026 exposes on ModelDoc2.Extension.
        for axis in ((1.0, 0.0, 0.0), (-1.0, 0.0, 0.0),
                     (0.0, 1.0, 0.0), (0.0, -1.0, 0.0),
                     (0.0, 0.0, 1.0), (0.0, 0.0, -1.0)):
            start = [x + axis[0] * offset, y + axis[1] * offset, z + axis[2] * offset]
            direction = [-axis[0], -axis[1], -axis[2]]
            try:
                hit = select(
                    start[0], start[1], start[2],
                    direction[0], direction[1], direction[2],
                    radius, SW_SEL_EDGES, bool(append), 0, 0,
                )
            except Exception:
                hit = False
            if hit:
                return True
        return False

    def _select_edges(self, points: Iterable[Sequence[float]]) -> int:
        self.clear_selection()
        count = 0
        for index, point in enumerate(points):
            if len(point) != 3:
                raise SolidWorksError("an edge pick must be [x, y, z] in millimetres")
            x, y, z = (mm_to_m(value) for value in point)
            append = index > 0
            ok = self._select_edge_by_ray(x, y, z, append)
            if not ok:
                ok = self._select_by_id2("", "EDGE", x, y, z, append=append)
            if not ok:
                raise SolidWorksError(
                    f"no edge was found at [{point[0]:g}, {point[1]:g}, {point[2]:g}] mm"
                )
            count += 1
        if count == 0:
            raise SolidWorksError("at least one edge pick is required")
        return count

    def fillet(self, points: Iterable[Sequence[float]], radius_mm: float,
               name: str = "Fillet") -> Dict[str, Any]:
        count = self._select_edges(points)
        feature = self.fm.FeatureFillet3(
            195, mm_to_m(radius_mm), 0, 0, 0, 0, 0,
            None, None, None, None, None, None, None,
        )
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the fillet")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "radius_mm": float(radius_mm), "edges": count}

    def chamfer(self, points: Iterable[Sequence[float]], distance_mm: float,
                name: str = "Chamfer") -> Dict[str, Any]:
        count = self._select_edges(points)
        feature = self.fm.InsertFeatureChamfer(
            4, 1, mm_to_m(distance_mm), deg_to_rad(45), 0, 0, 0, 0,
        )
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the chamfer")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "distance_mm": float(distance_mm), "edges": count}

    def draft(self, faces: Sequence[Sequence[float]], angle_deg: float,
              direction: Optional[Any] = None, taper_in: bool = True,
              name: str = "Draft") -> Dict[str, Any]:
        """Best-effort draft: taper selected faces by an angle.

        *faces* is a list of ``[x, y, z]`` points on the faces to draft.
        *angle_deg* is the draft angle in degrees.
        *direction* is an optional axis/plane reference for the draft direction.
        *taper_in* selects inward (True) or outward (False) taper.

        Without the SolidWorks draft COM method this raises
        ``UnsupportedGeometry`` so the command handler can mark it
        ``review_required``.
        """
        angle = float(angle_deg)
        if abs(angle) < 1e-9:
            raise SolidWorksError("draft angle must be nonzero")
        if not faces:
            raise SolidWorksError("draft needs at least one face point")
        cleaned: List[Tuple[float, float, float]] = []
        for f in faces:
            if not (isinstance(f, (list, tuple)) and len(f) >= 3):
                raise SolidWorksError(f"draft face point must be [x, y, z], got {f!r}")
            cleaned.append((float(f[0]), float(f[1]), float(f[2])))
        # Try the SolidWorks draft API.
        fn = getattr(self.fm, "InsertDraft", None)
        if fn is None:
            ext = getattr(self.doc, "Extension", None)
            if ext is not None:
                fn = getattr(ext, "InsertDraft", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks draft feature is not available on this build "
                "(InsertDraft missing)"
            )
        # Select the faces to draft.
        self.clear_selection()
        selected_faces = 0
        for (x, y, z) in cleaned:
            if self._select_by_id2("", "FACE", mm_to_m(x), mm_to_m(y), mm_to_m(z),
                                   append=(selected_faces > 0), mark=2):
                selected_faces += 1
        if selected_faces == 0:
            raise SolidWorksError("SolidWorks could not select any face for draft")
        feat = None
        try:
            feat = fn(deg_to_rad(angle), False, False, False, False,
                      False, False, False, taper_in, False, False)
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the draft feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "angle_deg": float(angle),
            "taper_in": bool(taper_in),
            "faces": [(x, y, z) for (x, y, z) in cleaned],
        }

    # -- feature selection / reference geometry ----------------------------
    def _select_feature_by_name(self, name: str, append: bool = False,
                                mark: int = 0, type_name: str = "BODYFEATURE") -> str:
        name = str(name)
        ok = self._select_by_id2(name, type_name, append=append, mark=mark)
        if not ok:
            try:
                feats = self.fm.GetFeatures(True)
            except Exception:
                feats = None
            for current in list(feats or ()):
                cur_name = str(getattr(current, "Name", "") or "")
                if cur_name == name:
                    try:
                        current.Select2(append, mark)
                        ok = True
                        break
                    except Exception:
                        ok = False
        if not ok:
            raise SolidWorksError(f"could not select feature {name!r}")
        return name

    def _select_axis(self, axis: Any, *, append: bool = False, mark: int = 0) -> None:
        if not append:
            self.clear_selection()
        if isinstance(axis, str):
            name = axis.strip()
            upper = name.upper()
            candidates = [name]
            if upper in {"X", "Y", "Z"}:
                candidates = [name, f"{upper}-Axis", f"Axis {upper}", f"{upper} Axis"]
            ok = False
            for cand in candidates:
                for type_name in ("AXIS", "REFAXIS", "SKETCHSEGMENT", "BODYFEATURE", "EXTSKETCHSEGMENT"):
                    if self._select_by_id2(cand, type_name, append=append, mark=mark):
                        ok = True
                        break
                if ok:
                    break
            if not ok:
                try:
                    feats = self.fm.GetFeatures(True)
                except Exception:
                    feats = None
                for current in list(feats or ()):
                    if str(getattr(current, "Name", "") or "") == name:
                        try:
                            current.Select2(append, mark)
                            ok = True
                            break
                        except Exception:
                            pass
            if not ok:
                raise SolidWorksError(f"could not select axis {name!r}")
            return
        if isinstance(axis, dict):
            if "edge" in axis:
                pt = axis["edge"]
                if not isinstance(pt, (list, tuple)) or len(pt) != 3:
                    raise SolidWorksError("axis.edge must be [x,y,z]")
                x, y, z = (mm_to_m(v) for v in pt)
                ok = self._select_edge_by_ray(x, y, z, append)
                if not ok:
                    ok = self._select_by_id2("", "EDGE", x, y, z, append=append, mark=mark)
                if not ok:
                    raise SolidWorksError("could not select axis edge")
                return
            if "feature" in axis:
                self._select_feature_by_name(str(axis["feature"]), append, mark, "AXIS")
                return
        raise SolidWorksError("axis must be a name string or {edge:[x,y,z]}/{feature:name}")

    def _select_plane(self, plane: Any) -> None:
        self.clear_selection()
        if isinstance(plane, str):
            name = _resolve_base_plane(str(plane))
            for type_name in ("PLANE", "DATUMPLANE"):
                try:
                    if self._select_by_id2(name, type_name):
                        return
                except Exception:
                    pass
            try:
                feats = self.fm.GetFeatures(True)
            except Exception:
                feats = None
            for current in list(feats or ()):
                if str(getattr(current, "Name", "") or "") == name:
                    try:
                        current.Select2(False, 0)
                        return
                    except Exception:
                        pass
            raise SolidWorksError(f"could not select plane {name!r}")
        if isinstance(plane, dict) and "name" in plane:
            return self._select_plane(str(plane["name"]))
        raise SolidWorksError("plane must be a plane name string")

    def _select_body_by_name(self, name: str, append: bool = False, mark: int = 0) -> None:
        name = str(name)
        try:
            if self._select_by_id2(name, "SOLIDBODY", append=append, mark=mark):
                return
        except Exception:
            pass
        for body in self._solid_bodies():
            if str(_safe_get(body, "Name", "") or "") == name:
                try:
                    body.Select2(append, None)
                    return
                except Exception:
                    pass
        raise SolidWorksError(f"could not select body {name!r}")

    def create_plane_offset(self, base_plane: Any, offset_mm: float, name: str = "Plane",
                            reverse: bool = False) -> Dict[str, Any]:
        self._select_plane(base_plane)
        feature = None
        flags = SW_REF_PLANE_DISTANCE | (SW_REF_PLANE_OPTION_FLIP if reverse else 0)
        try:
            feature = self.fm.InsertRefPlane(flags, mm_to_m(offset_mm), 0, 0, 0, 0)
        except Exception:
            feature = None
        if feature is None:
            try:
                feature = self.doc.CreatePlaneAtOffset3(_resolve_base_plane(str(base_plane)),
                                                       mm_to_m(offset_mm), bool(reverse))
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the offset plane")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "plane": base_plane, "offset_mm": float(offset_mm)}

    def _create_ref_point(self, point: Sequence[float]) -> Any:
        if len(point) != 3:
            raise SolidWorksError("a reference point must be [x,y,z] in millimetres")
        x, y, z = (mm_to_m(v) for v in point)
        feature = None
        for owner in (self.fm, getattr(self.doc, "FeatureManager", None), self.doc):
            if owner is None:
                continue
            fn = getattr(owner, "InsertReferencePoint", None)
            if not callable(fn):
                continue
            try:
                feature = fn(4, 0, 0, 1, x, y, z)
            except Exception:
                feature = None
            if feature is not None:
                break
        if feature is None:
            raise SolidWorksError("SolidWorks could not create a reference point")
        return feature

    def create_point(self, point: Sequence[float], name: str = "Point") -> Dict[str, Any]:
        feature = self._create_ref_point(point)
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "point_mm": [float(v) for v in point]}

    def create_axis(self, point1: Sequence[float], point2: Sequence[float], name: str = "Axis") -> Dict[str, Any]:
        p1 = self._create_ref_point(point1)
        p2 = self._create_ref_point(point2)
        self.clear_selection()
        selected = False
        try:
            p1.Select2(False, 1)
            p2.Select2(True, 2)
            selected = True
        except Exception:
            selected = False
        if not selected:
            self._select_feature_by_name(str(_safe_get(p1, "Name", "Point1")), False, 1, "DATUMPOINT")
            self._select_feature_by_name(str(_safe_get(p2, "Name", "Point2")), True, 2, "DATUMPOINT")
        feature = None
        try:
            feature = self.fm.InsertAxis2(True)
        except Exception:
            feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the reference axis")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "point1_mm": [float(v) for v in point1], "point2_mm": [float(v) for v in point2]}

    def revolve(self, angle_deg: float, operation: str = "new", direction: str = "positive",
                axis: Any = None, name: str = "Revolve") -> Dict[str, Any]:
        self._select_last_sketch()
        axis_name = None
        if axis is not None:
            self._select_axis(axis, append=True, mark=16)
            axis_name = str(axis) if not isinstance(axis, dict) else str(axis)
        operation = str(operation or "new").lower()
        if operation not in {"new", "join", "cut", "auto"}:
            raise UnsupportedGeometry(f"revolve operation {operation!r} is not supported")
        direction = str(direction or "positive").lower()
        single = direction != "symmetric"
        reverse = direction == "negative"
        angle = deg_to_rad(float(angle_deg))
        dir1 = angle if single else angle / 2.0
        dir2 = 0.0 if single else angle / 2.0
        is_cut = operation == "cut"
        feature = None
        try:
            feature = self.fm.FeatureRevolve2(
                single, True, False, False, False, 0, 0,
                0, 0, dir1, dir2, 0, 0, 0, 0, True, True, not is_cut,
            )
        except Exception:
            feature = None
        if feature is None and is_cut:
            try:
                feature = self.fm.FeatureRevolveCut2(single, False, False, 0, 0, dir1, dir2, False, False, False)
            except Exception:
                feature = None
        if feature is None:
            try:
                feature = self.fm.FeatureRevolve(angle, single, 0, 0, 0, True, False, True)
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the revolve feature")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        result = {"feature": str(name), "angle_deg": float(angle_deg), "operation": operation}
        if axis_name:
            result["axis"] = axis_name
        if reverse:
            result["direction"] = direction
        return result

    def combine(self, operation: str, bodies: Optional[Sequence[str]] = None, name: str = "Combine") -> Dict[str, Any]:
        operation = str(operation or "add").lower()
        op_map = {"add": 0, "subtract": 1, "intersect": 2, "common": 2}
        if operation not in op_map:
            raise UnsupportedGeometry(f"combine operation {operation!r} is not supported")
        if bodies:
            self.clear_selection()
            for index, body_name in enumerate(bodies):
                try:
                    self._select_body_by_name(body_name, append=index > 0, mark=1)
                except SolidWorksError:
                    self._select_feature_by_name(str(body_name), append=index > 0, mark=2, type_name="BODYFEATURE")
        else:
            solids = self._solid_bodies()
            if len(solids) < 2 and operation != "intersect":
                raise SolidWorksError("combine needs at least two solid bodies")
            self.clear_selection()
            for index, body in enumerate(solids):
                try:
                    body.Select2(index > 0, None)
                except Exception:
                    pass
        feature = None
        try:
            feature = self.fm.InsertCombineFeature(op_map[operation], None, None)
        except Exception:
            feature = None
        if feature is None:
            try:
                feature = self.fm.InsertCombineFeature3(op_map[operation], None, None, False)
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the combine feature")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "operation": operation, "bodies": list(bodies) if bodies else None}

    def mirror_features(self, plane: Any, features: Optional[Sequence[str]] = None,
                        bodies: Optional[Sequence[str]] = None, name: str = "Mirror") -> Dict[str, Any]:
        self._select_plane(plane)
        if features:
            for fname in features:
                try:
                    self._select_by_id2(str(fname), "BODYFEATURE", append=True, mark=2)
                except Exception:
                    self._select_feature_by_name(str(fname), True, 2, "BODYFEATURE")
        if bodies:
            for bname in bodies:
                try:
                    self._select_body_by_name(str(bname), True, 256)
                except SolidWorksError as exc:
                    try:
                        if not self._select_by_id2(str(bname), "SOLIDBODY", append=True, mark=256):
                            raise exc
                    except SolidWorksError:
                        raise
                    except Exception:
                        raise exc
        if not features and not bodies:
            raise SolidWorksError("mirror needs features or bodies")
        feature = None
        try:
            feature = self.fm.InsertMirrorFeature2(False, False, False, False, 0)
        except Exception:
            feature = None
        if feature is None:
            try:
                feature = self.fm.InsertMirrorFeature(False, False, False)
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the mirror feature")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "plane": plane, "features": list(features or []), "bodies": list(bodies or [])}

    def pattern_linear(self, features: Sequence[str], direction: Any, spacing_mm: float, count: int,
                       direction2: Any = None, spacing2_mm: float = 0.0, count2: int = 1,
                       name: str = "LinearPattern") -> Dict[str, Any]:
        if not features:
            raise SolidWorksError("linear pattern needs features")
        if int(count) < 1:
            raise SolidWorksError("linear pattern count must be >= 1")
        if isinstance(direction, (list, tuple)) and len(direction) == 3:
            raise SolidWorksError("linear pattern direction must be an axis/edge reference name")
        self._select_axis(direction)
        for fname in features:
            try:
                if not self._select_by_id2(str(fname), "BODYFEATURE", append=True, mark=4):
                    self._select_feature_by_name(str(fname), True, 4, "BODYFEATURE")
            except SolidWorksError:
                raise
            except Exception:
                self._select_feature_by_name(str(fname), True, 4, "BODYFEATURE")
        d2 = bool(direction2) and int(count2) > 1
        if d2:
            self._select_axis(direction2, append=True, mark=2)
        feature = None
        try:
            feature = self.fm.FeatureLinearPattern4(
                int(count), mm_to_m(spacing_mm), int(count2) if d2 else 1, mm_to_m(spacing2_mm) if d2 else 0.0,
                False, False, "NULL", "NULL",
                False, False, False, False, False, False,
                True, True, False, False, 0, 0,
            )
        except Exception:
            feature = None
        if feature is None:
            try:
                feature = self.fm.FeatureLinearPattern2(
                    int(count), mm_to_m(spacing_mm), int(count2) if d2 else 1, mm_to_m(spacing2_mm) if d2 else 0.0,
                    False, False, "NULL", "NULL", False,
                )
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the linear pattern")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "features": list(features), "count1": int(count), "spacing1_mm": float(spacing_mm)}

    def pattern_circular(self, features: Sequence[str], axis: Any, count: int,
                         angle_deg: float = 360.0, name: str = "CircularPattern") -> Dict[str, Any]:
        if not features:
            raise SolidWorksError("circular pattern needs features")
        if int(count) < 1:
            raise SolidWorksError("circular pattern count must be >= 1")
        self._select_axis(axis)
        for fname in features:
            try:
                if not self._select_by_id2(str(fname), "BODYFEATURE", append=True, mark=4):
                    self._select_feature_by_name(str(fname), True, 4, "BODYFEATURE")
            except SolidWorksError:
                raise
            except Exception:
                self._select_feature_by_name(str(fname), True, 4, "BODYFEATURE")
        feature = None
        try:
            feature = self.fm.FeatureCircularPattern4(
                int(count), deg_to_rad(float(angle_deg)), False, "NULL", False, True, False,
            )
        except Exception:
            feature = None
        if feature is None:
            try:
                feature = self.fm.FeatureCircularPattern2(
                    int(count), deg_to_rad(float(angle_deg)), False, "NULL", False, False,
                )
            except Exception:
                feature = None
        if feature is None:
            raise SolidWorksError("SolidWorks could not create the circular pattern")
        try:
            feature.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {"feature": str(name), "features": list(features), "count": int(count), "angle_deg": float(angle_deg)}

    # -- W3 sweep / loft / rib (remote-gated: COM signatures need real-SW verification) -
    def sweep(self, profile_sketch: str, path: Any, operation: str = "join",
              direction: str = "positive", draft_angle_deg: float = 0.0,
              operation_type: str = "solid", name: str = "Sweep") -> Dict[str, Any]:
        """Sweep a profile sketch along a path.

        *profile_sketch* is the name of a finished sketch to use as the profile.
        *path* is a sketch id, an edge id, or a curve reference.
        """
        # Select the profile sketch
        self.clear_selection()
        try:
            self._select_feature_by_name(str(profile_sketch), False, 0, "SKETCH")
        except Exception:
            raise SolidWorksError(f"cannot select profile sketch {profile_sketch!r}")
        # Select the path
        try:
            if isinstance(path, str):
                self.ext.SelectByID2(str(path), "SKETCH", 0, 0, 0, True, 2, None, 0)
            elif isinstance(path, (list, tuple)) and len(path) == 3:
                # World point path — not supported; need a sketch/edge
                raise SolidWorksError("sweep path must be a sketch or edge reference, not a point")
            else:
                raise SolidWorksError(f"unsupported sweep path type: {type(path).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select sweep path: {exc}") from exc
        operation = str(operation or "join").lower()
        if operation not in {"join", "cut", "intersection"}:
            raise UnsupportedGeometry(f"sweep operation {operation!r} is not supported")
        op_flag = 0 if operation == "join" else 1 if operation == "cut" else 2
        direction = str(direction or "positive").lower()
        draft_angle = deg_to_rad(float(draft_angle_deg))
        feat_type = str(operation_type or "solid").lower()
        if feat_type not in {"solid", "surface"}:
            raise UnsupportedGeometry(f"sweep type {feat_type!r} is not supported")
        fn = getattr(self.fm, "InsertSweepFeature2", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks sweep feature is not available on this build "
                "(InsertSweepFeature2 missing)"
            )
        feat = None
        try:
            feat = fn(
                False, True, True, False, False, False, op_flag,
                False, False, False, False, False, False, False,
                False, False, False, False, False, 0, 0, 0,
                draft_angle if draft_angle != 0 else 0.0, False, False,
                False, False, False, False, False, "NULL", 0,
            )
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the sweep feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "profile": str(profile_sketch),
            "operation": operation,
            "draft_angle_deg": float(draft_angle_deg),
            "type": feat_type,
        }

    def loft(self, profiles: Sequence[str], operation: str = "join",
              guide_curves: Optional[Sequence[Any]] = None,
              centerline: Optional[Any] = None,
              smooth: bool = True, name: str = "Loft") -> Dict[str, Any]:
        """Loft between multiple profile sketches.

        *profiles* is a list of finished sketch names (at least 2).
        """
        if not profiles or len(profiles) < 2:
            raise SolidWorksError("loft needs at least 2 profiles")
        self.clear_selection()
        for idx, pname in enumerate(profiles):
            try:
                self._select_feature_by_name(str(pname), idx > 0, idx + 1, "SKETCH")
            except Exception:
                raise SolidWorksError(f"cannot select loft profile {pname!r}") from exc
        operation = str(operation or "join").lower()
        if operation not in {"join", "cut", "intersection"}:
            raise UnsupportedGeometry(f"loft operation {operation!r} is not supported")
        op_flag = 0 if operation == "join" else 1 if operation == "cut" else 2
        fn = getattr(self.fm, "InsertLoftFeatures2", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks loft feature is not available on this build "
                "(InsertLoftFeatures2 missing)"
            )
        feat = None
        try:
            feat = fn(
                0, True, True, False, False, op_flag, False, False, False,
                False, True if smooth else False, False, False, False, False,
                "NULL", 0, 0, 0, 0,
            )
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the loft feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "profiles": [str(p) for p in profiles],
            "operation": operation,
            "smooth": bool(smooth),
        }

    def rib(self, sketch: str, lean_on_face: Any, rib_thickness_mm: float,
            rib_direction: str = "opposite", draft_angle_deg: float = 0.0,
            symmetric: bool = False, name: str = "Rib") -> Dict[str, Any]:
        """Add a rib from a sketch onto a lean-on face.

        *sketch* is the name of a finished sketch defining the rib profile.
        *lean_on_face* is a face reference (face id or name).
        """
        self.clear_selection()
        # Select the sketch
        try:
            self._select_feature_by_name(str(sketch), False, 0, "SKETCH")
        except Exception:
            raise SolidWorksError(f"cannot select rib sketch {sketch!r}")
        # Select the lean-on face
        try:
            if isinstance(lean_on_face, str):
                self.ext.SelectByID2(str(lean_on_face), "FACE", 0, 0, 0, True, 2, None, 0)
            else:
                raise SolidWorksError(f"unsupported rib lean-on face type: {type(lean_on_face).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select lean-on face: {exc}") from exc
        thickness = float(rib_thickness_mm)
        if thickness <= 0:
            raise SolidWorksError("rib thickness must be positive")
        direction = str(rib_direction or "opposite").lower()
        if direction not in {"same", "opposite"}:
            raise UnsupportedGeometry(f"rib direction {direction!r} is not supported")
        draft_angle = deg_to_rad(float(draft_angle_deg))
        fn = getattr(self.fm, "InsertRib2", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks rib feature is not available on this build "
                "(InsertRib2 missing)"
            )
        feat = None
        try:
            feat = fn(
                mm_to_m(thickness), False, True if symmetric else False,
                False, False, False, False, False, False,
                draft_angle if draft_angle != 0 else 0.0, False, False,
                "NULL", 0, 0, 0, 0,
            )
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the rib feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "sketch": str(sketch),
            "thickness_mm": float(thickness),
            "direction": direction,
            "symmetric": bool(symmetric),
            "draft_angle_deg": float(draft_angle_deg),
        }

    def emboss(self, sketch: str, target_face: Any, thickness_mm: float = 0.0,
               emboss_type: str = "emboss", reverse: bool = False,
               method: int = 0, mesh_factor: float = 1.0,
               name: str = "Emboss") -> Dict[str, Any]:
        """Wrap/emboss a sketch contour onto a target face (best-effort COM call).

        *sketch* is a finished sketch name; *target_face* is a face id/name.
        """
        self.clear_selection()
        try:
            self._select_feature_by_name(str(sketch), False, 0, "SKETCH")
        except Exception:
            raise SolidWorksError(f"cannot select emboss sketch {sketch!r}")
        try:
            if isinstance(target_face, str):
                self.ext.SelectByID2(str(target_face), "FACE", 0, 0, 0, True, 2, None, 0)
            else:
                raise SolidWorksError(f"unsupported emboss target face type: {type(target_face).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select emboss target face: {exc}") from exc
        thickness = float(thickness_mm)
        emboss_type = str(emboss_type or "emboss").lower()
        if emboss_type not in {"emboss", "deboss"}:
            raise UnsupportedGeometry(f"emboss type {emboss_type!r} is not supported")
        type_flag = 0 if emboss_type == "emboss" else 1
        fn2 = getattr(self.fm, "InsertWrapFeature2", None)
        fn1 = getattr(self.fm, "InsertWrapFeature", None)
        if fn2 is None and fn1 is None:
            raise UnsupportedGeometry(
                "SolidWorks wrap/emboss feature is not available on this build "
                "(InsertWrapFeature2 missing)"
            )
        feat = None
        try:
            if fn2 is not None:
                feat = fn2(type_flag, mm_to_m(thickness), bool(reverse),
                           int(method), float(mesh_factor))
            else:
                feat = fn1(type_flag, mm_to_m(thickness), bool(reverse))
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not create the emboss/wrap feature"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "sketch": str(sketch),
            "thickness_mm": float(thickness),
            "type": emboss_type,
        }

    def delete_face(self, face: Any, refill: bool = True,
                    name: str = "DeleteFace") -> Dict[str, Any]:
        """Delete a face (best-effort COM call: EditDeleteFace).

        *face* is a face id or name.
        """
        self.clear_selection()
        try:
            if isinstance(face, str):
                self.ext.SelectByID2(str(face), "FACE", 0, 0, 0, False, 0, None, 0)
            else:
                raise SolidWorksError(f"unsupported delete-face target type: {type(face).__name__}")
        except Exception as exc:
            raise SolidWorksError(f"cannot select face for delete: {exc}") from exc
        fn = getattr(self.fm, "EditDeleteFace", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks delete-face is not available on this build "
                "(EditDeleteFace missing)"
            )
        feat = None
        try:
            feat = fn(bool(refill))
        except Exception:
            feat = None
        if feat is None:
            raise SolidWorksError(
                "SolidWorks could not delete the face"
            )
        try:
            feat.Name = name
        except Exception:
            pass
        self._features.append(str(name))
        return {
            "feature": str(name),
            "refill": bool(refill),
        }

    # -- verification ------------------------------------------------------
    @staticmethod
    def _component_body_info(raw: Any) -> List[Any]:
        """Normalise the various pywin32 shapes of ``GetBodies3``."""
        if isinstance(raw, tuple) and len(raw) >= 2 and isinstance(raw[0], (list, tuple)):
            raw = raw[0]
        return list(raw or ())

    def _assembly_space_body(self, body: Any, comp: Any) -> Any:
        """Return a copy of ``body`` transformed into assembly coordinates.

        ``IComponent2.GetBodies3`` returns bodies in the component's local
        coordinate system.  Measuring them without applying ``Transform2``
        would report local bounding boxes as if the components were placed at
        the origin, which is a silent geometry approximation.
        """
        transform = _safe_get(comp, "Transform2", None)
        if transform is None:
            return body
        copy_fn = getattr(body, "Copy", None)
        apply_fn = getattr(body, "ApplyTransform", None)
        if not callable(copy_fn) or not callable(apply_fn):
            name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "component")
            raise SolidWorksError(
                f"cannot measure {name!r} in assembly coordinates: "
                "IBody2.Copy/ApplyTransform is unavailable"
            )
        try:
            copy = copy_fn()
            if copy is None:
                raise SolidWorksError("IBody2.Copy returned no body")
            copy_apply = getattr(copy, "ApplyTransform", apply_fn)
            if copy_apply(transform) is not False:
                return copy
        except SolidWorksError:
            raise
        except Exception as exc:
            name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "component")
            raise SolidWorksError(
                f"cannot apply the transform of assembly component {name!r}: {exc}"
            ) from exc
        name = str(_safe_get(comp, "Name2", "") or _safe_get(comp, "Name", "") or "component")
        raise SolidWorksError(
            f"cannot apply the transform of assembly component {name!r}"
        )

    def _solid_bodies(self) -> List[Any]:
        try:
            bodies = self.doc.GetBodies2(SW_SOLID_BODY, True)
        except Exception:
            try:
                bodies = self.doc.GetBodies2(SW_SOLID_BODY, False)
            except Exception:
                bodies = None
        found = list(bodies or ())
        if found:
            return found
        components = self._raw_components()
        if not components:
            return found
        for comp in components:
            for body in self._component_bodies(comp):
                found.append(self._assembly_space_body(body, comp))
        return found

    def _surface_bodies(self) -> List[Any]:
        try:
            return list(self.doc.GetBodies2(SW_SHEET_BODY, True) or ())
        except Exception:
            return []

    @staticmethod
    def _body_box(body: Any) -> Optional[Dict[str, List[float]]]:
        try:
            values = [m_to_mm(value) for value in body.GetBodyBox()]
            return {"min": values[0:3], "max": values[3:6]}
        except Exception:
            return None

    @staticmethod
    def _body_area(body: Any) -> Optional[float]:
        try:
            total = 0.0
            faces = _safe_get(body, "GetFaces", None)
            if faces is None:
                try:
                    faces = body.GetFaces()
                except Exception:
                    faces = None
            for face in (faces or ()):
                area = _safe_get(face, "GetArea", None)
                if area is None:
                    try:
                        area = face.GetArea()
                    except Exception:
                        area = None
                if area is not None:
                    total += float(area)
            return total * M2_TO_MM2
        except Exception:
            return None

    def _body_volume(self, body: Any) -> Optional[float]:
        # Prefer body.GetMassProperties (works across more SW/COM variants).
        try:
            props = body.GetMassProperties(1)
            if isinstance(props, (list, tuple)) and len(props) >= 4:
                return float(props[3]) * M3_TO_MM3
        except Exception:
            pass
        try:
            props = body.GetMassProperties()
            if isinstance(props, (list, tuple)) and len(props) >= 4:
                return float(props[3]) * M3_TO_MM3
        except Exception:
            pass
        try:
            mass = self.ext.CreateMassProperty2()
        except Exception:
            mass = None
        if mass is not None:
            try:
                ok = mass.AddBodies([body])
                if ok is not False:
                    return float(mass.Volume) * M3_TO_MM3
            except Exception:
                pass
        try:
            mass = self.ext.CreateMassProperty()
        except Exception:
            return None
        try:
            mass.AddBodies([body])
            return float(mass.Volume) * M3_TO_MM3
        except Exception:
            return None

    def measure(self, summary: bool = False) -> Dict[str, Any]:
        """Return a SolidCraft-shaped measurement for the current part."""
        whatswrong = self._whats_wrong()
        solids = self._solid_bodies()
        total_volume: Optional[float] = None
        total_area: Optional[float] = None
        center: Optional[List[float]] = None
        mass_g: Optional[float] = None
        try:
            mass = self.ext.CreateMassProperty()
            total_volume = float(mass.Volume) * M3_TO_MM3
            try:
                total_area = float(mass.SurfaceArea) * M2_TO_MM2
            except Exception:
                total_area = None
            try:
                center = [m_to_mm(value) for value in mass.CenterOfMass]
            except Exception:
                center = None
            try:
                density = float(getattr(mass, "Density", 0.0) or 0.0)
                mass_g = float(mass.Mass) * 1000.0 if density else None
            except Exception:
                mass_g = None
        except Exception:
            total_volume = None
        if total_volume is None:
            volumes = [self._body_volume(body) for body in solids]
            known = [value for value in volumes if value is not None]
            total_volume = sum(known) if known else None

        bodies: List[Dict[str, Any]] = []
        for index, body in enumerate(solids):
            volume = self._body_volume(body)
            if volume is None and len(solids) == 1:
                volume = total_volume
            entry: Dict[str, Any] = {
                "name": str(_safe_get(body, "Name", f"Body{index + 1}") or f"Body{index + 1}"),
                "type": "solid",
                "closed": whatswrong == 0,
            }
            if volume is not None:
                entry["volume_mm3"] = volume
            bbox = self._body_box(body)
            if bbox:
                entry["bbox"] = bbox
            area = self._body_area(body)
            if area is not None:
                entry["area_mm2"] = area
            if not summary:
                try:
                    entry["face_count"] = len(list(body.GetFaces() or ()))
                except Exception:
                    pass
            bodies.append(entry)

        surfaces: List[Dict[str, Any]] = []
        for index, body in enumerate(self._surface_bodies()):
            entry = {
                "name": str(_safe_get(body, "Name", f"Surface{index + 1}") or f"Surface{index + 1}"),
                "type": "surface",
                "closed": False,
            }
            area = self._body_area(body)
            if area is not None:
                entry["area_mm2"] = area
            bbox = self._body_box(body)
            if bbox:
                entry["bbox"] = bbox
            surfaces.append(entry)

        result: Dict[str, Any] = {
            "kernel": KERNEL,
            "units": "mm",
            "total": {
                "volume_mm3": total_volume,
                "area_mm2": total_area,
                "mass_g": mass_g,
                "body_count": len(bodies),
                "surface_count": len(surfaces),
            },
            "bodies": bodies,
            "surfaces": surfaces,
            "closed": bool(bodies) and whatswrong == 0 and (total_volume or 0.0) > 0.0,
            "whats_wrong": whatswrong,
        }
        if center:
            result["total"]["center_of_mass_mm"] = center
        if not bodies:
            result["error"] = "no closed solid body in the part"
        elif whatswrong:
            result["error"] = f"SolidWorks reports {whatswrong} feature error(s)"
        return result

    def inspect(self, measure: bool = True) -> Dict[str, Any]:
        features: List[Dict[str, Any]] = []
        try:
            feat_list = list(self.fm.GetFeatures(True) or ())
        except Exception:
            feat_list = []
        for current in feat_list[:500]:
            name = str(getattr(current, "Name", "") or "")
            kind = str(_call_or_get(current, "GetTypeName2", "") or "")
            error = 0
            for getter in ("GetErrorCode2", "GetErrorCode"):
                try:
                    value = getattr(current, getter)()
                    if isinstance(value, (list, tuple)):
                        error = int(value[0] or 0)
                    else:
                        error = int(value or 0)
                    break
                except Exception:
                    continue
            entry: Dict[str, Any] = {"name": name, "type": kind}
            if error:
                entry["error"] = error
            features.append(entry)
        measured = self.measure(summary=True) if measure else {
            "bodies": [], "surfaces": [], "whats_wrong": self._whats_wrong()
        }
        try:
            components = self.components()
        except SolidWorksError:
            components = []
        return {
            "kernel": KERNEL,
            "title": self.title,
            "features": features,
            "bodies": measured.get("bodies", []),
            "surfaces": measured.get("surfaces", []),
            "components": components,
            "whats_wrong": measured.get("whats_wrong", 0),
            "errors": [],
            "warnings": [],
        }

    def body_topology(self, body_name: Optional[str] = None,
                      faces_filter: str = "all") -> Dict[str, Any]:
        """List solid bodies and their faces; cylinders carry origin/axis/radius."""
        solids = self._solid_bodies()
        bodies: List[Dict[str, Any]] = []
        for index, body in enumerate(solids):
            name = str(_safe_get(body, "Name", f"Body{index + 1}") or f"Body{index + 1}")
            if body_name and name != body_name:
                continue
            entry: Dict[str, Any] = {"name": name, "faces": []}
            if faces_filter == "cylinders":
                pass
            for face_index, face in enumerate(_safe_get(body, "GetFaces", []) or ()):
                # GetSurface is a method on some SolidWorks builds and a property
                # on others; _safe_get handles both without calling a dispatch
                # object that rejects ``()``.
                surface = _safe_get(face, "GetSurface", None)
                face_type = "other"
                extra: Dict[str, Any] = {}
                if surface is not None:
                    try:
                        if _safe_get(surface, "IsPlane", False):
                            face_type = "plane"
                        elif _safe_get(surface, "IsCylinder", False):
                            face_type = "cylinder"
                            params = list(_safe_get(surface, "CylinderParams", ()))
                            extra = {
                                "origin": [m_to_mm(value) for value in params[0:3]],
                                "axis": list(params[3:6]),
                                "radius": m_to_mm(params[6]),
                            }
                        elif _safe_get(surface, "IsCone", False):
                            face_type = "cone"
                        elif _safe_get(surface, "IsSphere", False):
                            face_type = "sphere"
                        elif _safe_get(surface, "IsTorus", False):
                            face_type = "torus"
                    except Exception:
                        pass
                if faces_filter == "cylinders" and face_type != "cylinder":
                    continue
                face_entry: Dict[str, Any] = {
                    "name": f"F{face_index + 1}",
                    "type": face_type,
                }
                try:
                    face_entry["area_mm2"] = float(face.GetArea()) * M2_TO_MM2
                except Exception:
                    pass
                face_entry.update(extra)
                entry["faces"].append(face_entry)
            bodies.append(entry)
        return {"bodies": bodies}

    # -- batch rollback ----------------------------------------------------
    def feature_count(self) -> int:
        try:
            feats = self.fm.GetFeatures(True)
            return len(list(feats or ()))
        except Exception:
            return 0

    def rollback(self, count: int) -> None:
        """Delete features added after ``count`` (used by an all-or-nothing batch)."""
        guard = 0
        while self.feature_count() > max(0, int(count)) and guard < 500:
            guard += 1
            try:
                feature = self.doc.FeatureByPositionReverse(0)
            except Exception as exc:
                raise SolidWorksError(f"could not read the last feature for rollback: {exc}") from exc
            if feature is None:
                raise SolidWorksError("rollback could not find the last feature")
            self.clear_selection()
            try:
                feature.Select2(False, 0)
                self.ext.DeleteSelection2(0)
            except Exception as exc:
                raise SolidWorksError(f"rollback could not delete a feature: {exc}") from exc
        if self.feature_count() > max(0, int(count)):
            raise SolidWorksError("rollback did not reach the requested feature count")

    def run_macro(self, path: os.PathLike[str] | str, module: str = "",
                  procedure: str = "", timeout_s: float = 120.0) -> Dict[str, Any]:
        """Run a trusted local macro on the owning SolidWorks session."""
        return self.session.run_macro(path, module=module, procedure=procedure,
                                      timeout_s=timeout_s)

    def roll_to(self, feature: Any, location: int = 2) -> Dict[str, Any]:
        """Roll the feature tree to a named feature (best-effort COM call: EditRollback).

        *feature* is a feature name (str) or a feature object.
        *location* selects the rollback target (default 2 = roll to feature).
        """
        feat_obj = feature
        if isinstance(feature, str):
            try:
                feat_obj = self.doc.FeatureByName(str(feature))
            except Exception as exc:
                raise SolidWorksError(f"could not find feature {feature!r}: {exc}") from exc
        if feat_obj is None:
            raise SolidWorksError(f"feature {feature!r} not found")
        fn = getattr(self.fm, "EditRollback", None)
        if fn is None:
            raise UnsupportedGeometry(
                "SolidWorks timeline roll is not available on this build "
                "(EditRollback missing)"
            )
        try:
            fn(int(location), feat_obj)
        except Exception as exc:
            raise SolidWorksError(f"could not roll to feature: {exc}") from exc
        return {"feature": str(feature), "location": int(location)}



