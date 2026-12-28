"""Deterministic drawing evidence extraction for the Codex ACP CAD workflow.

This module turns a PDF or image into a small, reviewable evidence bundle:

  * document type (raster / vector / mixed)
  * text lines with their page bounding boxes
  * dimension tokens with units, tolerances, counts, and radius/diameter kinds
  * assembly items and referenced drawings
  * high-resolution overview/tile crops for visual inspection

It deliberately does not decide the final CAD geometry.  The model/agent still
does that; this layer makes the source data explicit and repeatable.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

try:  # PyMuPDF renamed its import in newer releases.
    import pymupdf as fitz
except ImportError:  # pragma: no cover - fallback for older installs
    try:
        import fitz
    except ImportError:  # pragma: no cover
        fitz = None


DIMENSION_RE = re.compile(
    r"(?<![\w./:])"
    r"(?:(?P<count>\d+)\s*[xX]\s*)?"
    r"(?P<kind>Ø|⌀|R(?=\s*[.\d]))?\s*"
    r"(?P<value>\d*\.\d+|\d+)"
    r"(?:\s*(?:±|\+/-)\s*(?P<tolerance>\d*\.\d+|\d+))?"
    r"(?:\s*(?P<unit>mm|cm|inches|inch|in|\"))?"
    r"(?![\w./:])",
    re.IGNORECASE,
)

REFERENCE_RE = re.compile(r"(?:PER|REFERENCE|REF\.?|DRAWING)\s+([A-Z]\d{6,})", re.IGNORECASE)
DRAWING_NUMBER_RE = re.compile(r"\b(A\d{7,})\b", re.IGNORECASE)
ITEM_RE = re.compile(r"ITEM\s*\(?(\d+)\)?\s*[:\-]\s*(.+)", re.IGNORECASE)
DATE_RE = re.compile(r"\d{1,2}-[A-Za-z]{3}-\d{4}")
NON_GEOMETRY_MARKERS = (
    "FINISHES ",
    "ANGLES ",
    "FRACTION ",
    "LIMITS UNLESS",
    "INSIDE CORNERS",
    "VERSION ",
    "ECO ",
    "PER SPECIFICATION",
    "HIGH CHARACTERS",
    "HIGH FONT",
    "DO NOT SCALE",
    "ASME Y14",
    "DIMENSIONS ARE",
    "PACKER,",
    "PACKER ,",
    "MOLDED",
    "MARKED SIZE",
)

UNIT_TO_MM = {
    "mm": 1.0,
    "cm": 10.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    '"': 25.4,
}

NOTE_MARKERS = (
    "BOND",
    "MARK ",
    "MARKED",
    "MATERIAL",
    "FINISH",
    "TOLERANCE",
    "BURR",
    "THIRD ANGLE",
    "DO NOT SCALE",
    "DIMENSIONS ARE IN",
    "NOTES:",
    "REQUIRED DOCUMENTS",
    "APPROVED SOURCE",
    "SOURCE CONTROL",
    "MOLDED",
    "CHARACTERS",
)


def _classify_assembly_constraint(text: str) -> dict | None:
    """Turn assembly notes into explicit, reviewable constraints."""
    upper = text.upper()
    if "BOND" in upper and "SIDE" in upper:
        return {
            "kind": "bond_exclusion",
            "text": text,
            "detail": "Rubber must not bond to side surfaces.",
        }
    if "BOND" in upper:
        return {
            "kind": "bond_surface",
            "text": text,
            "detail": "Rubber is bonded only to the flat surface shown.",
        }
    if "MARKED SIZE" in upper or "MARK SIZE" in upper:
        match = re.search(r"(?:MARKED|MARK)\s+SIZE\s*\(([^)]+)\)", text, re.IGNORECASE)
        return {
            "kind": "marking",
            "text": text,
            "marked_size": match.group(1).strip() if match else None,
            "detail": "Elastomer marking/size must be preserved in the model report.",
        }
    return None


def _clean_number(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    text = str(value).strip().replace("±", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _unit_factor(unit: str | None) -> float | None:
    if not unit:
        return None
    return UNIT_TO_MM.get(unit.lower())


def detect_units(text: str) -> str | None:
    """Return the drawing's declared unit system, if one can be identified."""
    upper = (text or "").upper()
    if re.search(r"DIMENSIONS\s+ARE\s+IN\s+INCH|\bINCH(?:ES)?\b|\bIPS\b", upper):
        return "inch"
    if re.search(r"DIMENSIONS\s+ARE\s+IN\s+MILLIMET|\bMILLIMET|\bMMGS\b|\bMM\b", upper):
        return "mm"
    if re.search(r"DIMENSIONS\s+ARE\s+IN\s+CENTIMET|\bCENTIMET|\bCM\b", upper):
        return "cm"
    return None


def detect_projection(text: str) -> str | None:
    upper = (text or "").upper()
    if "THIRD ANGLE" in upper:
        return "third_angle"
    if "FIRST ANGLE" in upper:
        return "first_angle"
    return None


def parse_dimensions(
    text: str,
    default_unit: str | None = None,
    *,
    page: int | None = None,
    bbox: Sequence[float] | None = None,
) -> list[dict]:
    """Extract dimension-like tokens from one text line.

    This is intentionally conservative: it keeps engineering notation such as
    ``4X R1.90`` and ``10.94±.03`` but rejects fractions, ratios, and most
    four-digit years.
    """
    results: list[dict] = []
    seen: set[tuple] = set()
    if not text:
        return results

    # Item rows, dates, title-block descriptions, and bare note numbers are
    # labels, not dimensions.
    upper_text = text.upper()
    if "ITEM" in upper_text or DATE_RE.search(text):
        return results
    if any(marker in upper_text for marker in NON_GEOMETRY_MARKERS):
        return results
    bare_label = re.fullmatch(r"\d+", text.strip())

    for match in DIMENSION_RE.finditer(text):
        value = _clean_number(match.group("value"))
        if value is None or value <= 0 or value > 100000:
            continue
        if (
            bare_label
            and value < 10
            and not match.group("count")
            and not match.group("kind")
            and match.group("tolerance") is None
            and not match.group("unit")
        ):
            continue

        count = int(match.group("count")) if match.group("count") else 1
        kind_text = (match.group("kind") or "").strip()
        if kind_text in ("Ø", "⌀"):
            kind = "diameter"
        elif kind_text.upper() == "R":
            kind = "radius"
        else:
            kind = "linear"

        tolerance = _clean_number(match.group("tolerance"))
        explicit_unit = match.group("unit")
        unit = explicit_unit or default_unit
        if explicit_unit:
            unit = explicit_unit.lower()

        # Reject bare 1900-2100 numbers unless the token clearly carries
        # engineering syntax.  This removes most revision/date noise.
        if (
            1900 <= value <= 2100
            and not match.group("count")
            and not kind_text
            and tolerance is None
            and not explicit_unit
        ):
            continue

        factor = _unit_factor(unit)
        nominal_mm = round(value * factor, 6) if factor else None
        tolerance_mm = round(tolerance * factor, 6) if tolerance is not None and factor else None
        token = match.group(0).strip()
        key = (
            round(value, 6),
            kind,
            count,
            None if tolerance is None else round(tolerance, 6),
            unit,
            token,
        )
        if key in seen:
            continue
        seen.add(key)

        results.append(
            {
                "text": token,
                "nominal": value,
                "unit": unit,
                "unit_source": "explicit" if explicit_unit else ("document" if default_unit else None),
                "nominal_mm": nominal_mm,
                "tolerance": tolerance,
                "tolerance_mm": tolerance_mm,
                "count": count,
                "kind": kind,
                "page": page,
                "bbox": list(bbox) if bbox else None,
            }
        )
    return results


def extract_references(text: str, self_stem: str | None = None) -> list[str]:
    """Find drawing numbers referenced by the text, excluding the drawing itself."""
    refs: list[str] = []
    explicit_refs: set[str] = set()
    for match in REFERENCE_RE.finditer(text or ""):
        value = match.group(1).upper()
        explicit_refs.add(value)
        if value not in refs:
            refs.append(value)

    self_upper = (self_stem or "").upper()
    stem_clean = re.sub(r"_[0-9A-F]{6,12}$", "", self_upper)
    base_family = re.sub(r"[-_]?TAB$", "", stem_clean) if stem_clean else ""
    tab_families = {base_family} if len(base_family) >= 6 else set()
    for tab_match in re.finditer(r"\b(A\d{6,})TAB\b", text or "", re.IGNORECASE):
        tab_families.add(tab_match.group(1).upper())
    for match in DRAWING_NUMBER_RE.finditer(text or ""):
        value = match.group(1).upper()
        if value not in explicit_refs and any(
            value.startswith(fam) for fam in tab_families
        ):
            continue
        if value not in refs:
            refs.append(value)
    return refs


def extract_assembly_items(lines: Iterable[dict]) -> list[dict]:
    """Extract ``ITEM (n): ...`` rows from text lines."""
    items: list[dict] = []
    for line in lines:
        text = str(line.get("text") or "").strip()
        match = ITEM_RE.search(text)
        if not match:
            continue
        item_no = int(match.group(1))
        description = match.group(2).strip()
        drawing = None
        ref_match = REFERENCE_RE.search(description)
        if ref_match:
            drawing = ref_match.group(1).upper()
        name = re.split(r",|\s+PER\s+", description, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        items.append(
            {
                "item": item_no,
                "name": name,
                "description": description,
                "drawing": drawing,
                "page": line.get("page"),
                "bbox": line.get("bbox"),
            }
        )
    return items


def _text_lines(page) -> list[dict]:
    lines: list[dict] = []
    try:
        data = page.get_text("dict")
    except Exception:
        data = {}

    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = "".join(str(span.get("text") or "") for span in spans).strip()
            if not text:
                continue
            boxes = [span.get("bbox") for span in spans if span.get("bbox")]
            if boxes:
                bbox = [
                    min(box[0] for box in boxes),
                    min(box[1] for box in boxes),
                    max(box[2] for box in boxes),
                    max(box[3] for box in boxes),
                ]
            else:
                bbox = list(line.get("bbox") or [])
            lines.append(
                {
                    "text": text,
                    "page": page.number + 1,
                    "bbox": [round(float(v), 3) for v in bbox] if bbox else None,
                }
            )

    if lines:
        return lines

    # Fallback for unusual PDFs: use words and group by line number.
    grouped: dict[tuple[int, int], list] = {}
    try:
        for word in page.get_text("words"):
            x0, y0, x1, y1, text, block_no, line_no, _word_no = word
            key = (int(block_no), int(line_no))
            grouped.setdefault(key, []).append((x0, y0, x1, y1, str(text)))
    except Exception:
        return lines

    for (block_no, line_no), words in grouped.items():
        words.sort(key=lambda item: item[0])
        text = " ".join(item[4] for item in words).strip()
        if not text:
            continue
        bbox = [
            min(item[0] for item in words),
            min(item[1] for item in words),
            max(item[2] for item in words),
            max(item[3] for item in words),
        ]
        lines.append(
            {
                "text": text,
                "page": page.number + 1,
                "bbox": [round(float(v), 3) for v in bbox],
            }
        )
    return lines


def _vector_summary(page) -> dict:
    try:
        drawings = page.get_drawings()
    except Exception:
        return {"path_count": 0, "rects": []}

    rects: list[list[float]] = []
    for drawing in drawings:
        rect = drawing.get("rect")
        if rect is not None:
            rects.append([round(float(rect.x0), 3), round(float(rect.y0), 3),
                          round(float(rect.x1), 3), round(float(rect.y1), 3)])
    return {"path_count": len(drawings), "rects": rects[:250], "rect_count": len(rects)}


def _render_page(page, dpi: int):
    """Render a page to a BGR numpy array."""
    import cv2
    import numpy as np

    pix = page.get_pixmap(dpi=dpi, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4:
        return cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
    if pix.n == 3:
        return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    return cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)


def _write_image(path: Path, image) -> bool:
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    return bool(cv2.imwrite(str(path), image))


def _make_crops(image, output_dir: Path, document_stem: str, page_number: int,
                max_overview: int = 2200, max_tile: int = 2800, overlap: int = 120) -> list[dict]:
    """Write an overview, tiles, and a title-block crop for one page."""
    import cv2

    crops: list[dict] = []
    crops_dir = output_dir / "crops"
    crops_dir.mkdir(parents=True, exist_ok=True)

    h, w = image.shape[:2]
    scale = min(1.0, float(max_overview) / max(1, h, w))
    overview = image
    if scale < 1.0:
        overview = cv2.resize(image, (max(1, int(w * scale)), max(1, int(h * scale))),
                              interpolation=cv2.INTER_AREA)
    overview_path = crops_dir / f"{document_stem}_p{page_number}_overview.png"
    if _write_image(overview_path, overview):
        crops.append(
            {
                "kind": "overview",
                "path": overview_path.relative_to(output_dir).as_posix(),
                "page": page_number,
                "width": int(overview.shape[1]),
                "height": int(overview.shape[0]),
            }
        )

    cols = max(1, math.ceil(w / max_tile))
    rows = max(1, math.ceil(h / max_tile))
    tile_w = math.ceil(w / cols)
    tile_h = math.ceil(h / rows)
    for row in range(rows):
        for col in range(cols):
            x0 = max(0, col * tile_w - overlap)
            y0 = max(0, row * tile_h - overlap)
            x1 = min(w, (col + 1) * tile_w + overlap)
            y1 = min(h, (row + 1) * tile_h + overlap)
            tile = image[y0:y1, x0:x1]
            if tile.size == 0:
                continue
            tile_path = crops_dir / f"{document_stem}_p{page_number}_r{row}_c{col}.png"
            if _write_image(tile_path, tile):
                crops.append(
                    {
                        "kind": "tile",
                        "path": tile_path.relative_to(output_dir).as_posix(),
                        "page": page_number,
                        "pixel_bbox": [int(x0), int(y0), int(x1), int(y1)],
                        "width": int(tile.shape[1]),
                        "height": int(tile.shape[0]),
                    }
                )

    # Title block is usually bottom-right.  Keep this crop at native resolution.
    tb_x0 = int(w * 0.55)
    tb_y0 = int(h * 0.68)
    title_block = image[tb_y0:h, tb_x0:w]
    if title_block.size:
        tb_path = crops_dir / f"{document_stem}_p{page_number}_title_block.png"
        if _write_image(tb_path, title_block):
            crops.append(
                {
                    "kind": "title_block",
                    "path": tb_path.relative_to(output_dir).as_posix(),
                    "page": page_number,
                    "pixel_bbox": [tb_x0, tb_y0, w, h],
                    "width": int(title_block.shape[1]),
                    "height": int(title_block.shape[0]),
                }
            )
    return crops


def _classify_notes(lines: Iterable[dict]) -> list[dict]:
    notes: list[dict] = []
    for line in lines:
        text = str(line.get("text") or "").strip()
        upper = text.upper()
        if not text:
            continue
        if any(marker in upper for marker in NOTE_MARKERS):
            notes.append(
                {
                    "text": text,
                    "page": line.get("page"),
                    "bbox": line.get("bbox"),
                }
            )
    return notes


def _assembly_constraints(lines: Iterable[dict]) -> list[dict]:
    constraints: list[dict] = []
    seen: set[tuple] = set()
    for line in lines:
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        constraint = _classify_assembly_constraint(text)
        if not constraint:
            continue
        key = (constraint["kind"], constraint["text"])
        if key in seen:
            continue
        seen.add(key)
        constraint["page"] = line.get("page")
        constraint["bbox"] = line.get("bbox")
        constraints.append(constraint)
    return constraints


def _document_stem(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", path.stem).strip("_") or "drawing"


def _extract_pdf(path: Path, output_dir: Path | None, dpi: int, render_crops: bool) -> dict:
    if fitz is None:
        raise RuntimeError("PyMuPDF is required to extract PDF drawing evidence.")
    document = fitz.open(str(path))
    pages: list[dict] = []
    all_lines: list[dict] = []
    text_chunks: list[str] = []

    try:
        for page in document:
            lines = _text_lines(page)
            page_text = "\n".join(line["text"] for line in lines)
            text_chunks.append(page_text)
            all_lines.extend(lines)
            pages.append(
                {
                    "page": page.number + 1,
                    "width_pt": round(float(page.rect.width), 3),
                    "height_pt": round(float(page.rect.height), 3),
                    "images": [
                        {"xref": int(img[0]), "width": int(img[2]), "height": int(img[3])}
                        for img in page.get_images(full=True)
                    ],
                    "vector": _vector_summary(page),
                    "line_count": len(lines),
                }
            )
    finally:
        document.close()

    text = "\n".join(text_chunks).strip()
    units = detect_units(text)
    dimensions: list[dict] = []
    for line in all_lines:
        if ITEM_RE.search(line["text"]):
            continue
        dimensions.extend(
            parse_dimensions(
                line["text"],
                units,
                page=line.get("page"),
                bbox=line.get("bbox"),
            )
        )

    image_count = sum(len(page["images"]) for page in pages)
    path_count = sum(page["vector"]["path_count"] for page in pages)
    if not text and image_count:
        document_type = "raster"
    elif image_count and (path_count or text):
        document_type = "mixed"
    elif path_count or text:
        document_type = "vector"
    elif image_count:
        document_type = "raster"
    else:
        document_type = "unknown"

    crops: list[dict] = []
    if render_crops and output_dir is not None:
        try:
            document = fitz.open(str(path))
            for page in document:
                crops.extend(
                    _make_crops(
                        _render_page(page, dpi),
                        output_dir,
                        _document_stem(path),
                        page.number + 1,
                    )
                )
        finally:
            document.close()

    return {
        "name": path.name,
        "path": str(path),
        "type": document_type,
        "page_count": len(pages),
        "units": units,
        "projection": detect_projection(text),
        "text": text,
        "text_length": len(text),
        "needs_ocr": document_type == "raster" and not text,
        "pages": pages,
        "dimensions": dimensions,
        "notes": _classify_notes(all_lines),
        "assembly_constraints": _assembly_constraints(all_lines),
        "references": [
            ref for ref in extract_references(text, self_stem=path.stem)
            if ref.lower() != path.stem.lower()
        ],
        "assembly_items": extract_assembly_items(all_lines),
        "crops": crops,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size_bytes": path.stat().st_size,
    }


def _extract_image(path: Path, output_dir: Path | None, render_crops: bool) -> dict:
    import cv2

    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Could not read drawing image: {path}")
    crops: list[dict] = []
    if render_crops and output_dir is not None:
        crops = _make_crops(image, output_dir, _document_stem(path), 1)
    return {
        "name": path.name,
        "path": str(path),
        "type": "raster",
        "page_count": 1,
        "units": None,
        "projection": None,
        "text": "",
        "text_length": 0,
        "needs_ocr": True,
        "pages": [
            {
                "page": 1,
                "width_px": int(image.shape[1]),
                "height_px": int(image.shape[0]),
                "images": [],
                "vector": {"path_count": 0, "rects": []},
                "line_count": 0,
            }
        ],
        "dimensions": [],
        "notes": [],
        "assembly_constraints": [],
        "references": [],
        "assembly_items": [],
        "crops": crops,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size_bytes": path.stat().st_size,
    }


def extract_evidence(
    path: str | Path,
    output_dir: str | Path | None = None,
    *,
    dpi: int = 240,
    render_crops: bool = True,
) -> dict:
    """Extract evidence from one PDF or image."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Drawing file not found: {path}")
    output_dir = Path(output_dir) if output_dir is not None else None
    if path.suffix.lower() == ".pdf":
        return _extract_pdf(path, output_dir, dpi, render_crops)
    return _extract_image(path, output_dir, render_crops)


def _strip_upload_hash(stem: str) -> str:
    return re.sub(r"_[0-9a-f]{6,12}$", "", str(stem or "").lower())


def _resolve_documents(
    documents: list[dict],
    paths: Sequence[Path],
    search_dirs: Sequence[Path] | None,
) -> None:
    """Attach resolved file names to references and load referenced drawings once."""
    search_roots = [Path(p) for p in (search_dirs or [])]
    search_roots.extend(path.parent for path in paths)
    # Deduplicate search dirs while preserving order; avoid scanning cwd or scripts/.
    dedup_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for d in search_roots:
        try:
            rd = d.resolve()
        except OSError:
            continue
        if rd not in seen_dirs:
            seen_dirs.add(rd)
            dedup_dirs.append(rd)

    by_stem: dict[str, dict] = {}
    visited_paths: set[Path] = set()
    visited_hashes: set[str] = set()
    for doc in documents:
        stem_low = Path(doc["name"]).stem.lower()
        by_stem[stem_low] = doc
        by_stem[_strip_upload_hash(stem_low)] = doc
        if doc.get("path"):
            try:
                visited_paths.add(Path(doc["path"]).resolve())
            except OSError:
                pass
        if doc.get("sha256"):
            visited_hashes.add(str(doc["sha256"]))

    queue = list(documents)
    while queue:
        doc = queue.pop(0)
        resolved: list[dict] = []
        for reference in doc.get("references", []):
            key = reference.lower()
            target = by_stem.get(key)
            if target is None:
                for directory in dedup_dirs:
                    if not directory.is_dir():
                        continue
                    try:
                        candidates = list(directory.iterdir())
                    except OSError:
                        continue
                    matches = [
                        candidate
                        for candidate in candidates
                        if candidate.is_file()
                        and candidate.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg")
                        and (
                            candidate.stem.lower() == key
                            or _strip_upload_hash(candidate.stem) == key
                        )
                    ]
                    if matches:
                        cand_path = matches[0].resolve()
                        if cand_path in visited_paths:
                            target = next(
                                (d for d in documents if d.get("path") and Path(d["path"]).resolve() == cand_path),
                                None,
                            )
                            if target is not None:
                                by_stem[key] = target
                            break
                        visited_paths.add(cand_path)
                        cand_doc = extract_evidence(cand_path, output_dir=None, render_crops=False)
                        cand_hash = str(cand_doc.get("sha256") or "")
                        if cand_hash and cand_hash in visited_hashes:
                            target = next((d for d in documents if str(d.get("sha256") or "") == cand_hash), None)
                            if target is not None:
                                by_stem[key] = target
                            break
                        if cand_hash:
                            visited_hashes.add(cand_hash)
                        cand_doc["resolved_from"] = str(cand_path)
                        documents.append(cand_doc)
                        by_stem[key] = cand_doc
                        cand_stem = Path(cand_doc["name"]).stem.lower()
                        by_stem[cand_stem] = cand_doc
                        by_stem[_strip_upload_hash(cand_stem)] = cand_doc
                        queue.append(cand_doc)
                        target = cand_doc
                        break
            resolved.append(
                {
                    "reference": reference,
                    "resolved": bool(target),
                    "document": target["name"] if target else None,
                }
            )
        doc["resolved_references"] = resolved

        for item in doc.get("assembly_items", []):
            drawing = item.get("drawing")
            if not drawing:
                item["resolved_document"] = None
                continue
            target = by_stem.get(drawing.lower())
            item["resolved_document"] = target["name"] if target else None


def _manifest_markdown(manifest: dict) -> str:
    lines = ["# Drawing evidence", ""]
    lines.append(f"- Document type: **{manifest.get('document_type')}**")
    lines.append(f"- Units: **{manifest.get('units') or 'unknown'}**")
    lines.append(f"- Needs OCR: **{bool(manifest.get('needs_ocr'))}**")
    lines.append("")
    for doc in manifest.get("documents", []):
        lines.append(f"## {doc['name']}")
        lines.append("")
        lines.append(f"- Type: `{doc.get('type')}`")
        lines.append(f"- Pages: {doc.get('page_count')}")
        lines.append(f"- Units: `{doc.get('units')}`")
        lines.append(f"- Projection: `{doc.get('projection')}`")
        lines.append(f"- Text characters: {doc.get('text_length')}")
        lines.append(f"- Dimensions: {len(doc.get('dimensions', []))}")
        refs = doc.get("resolved_references") or []
        if refs:
            lines.append("- References: " + ", ".join(
                f"{ref['reference']} -> {ref.get('document') or 'MISSING'}" for ref in refs
            ))
        if doc.get("assembly_items"):
            lines.append("- Assembly items:")
            for item in doc["assembly_items"]:
                lines.append(
                    f"  - {item.get('item')}: {item.get('name')} "
                    f"({item.get('resolved_document') or item.get('drawing') or 'no drawing'})"
                )
        if doc.get("assembly_constraints"):
            lines.append("- Assembly constraints:")
            for constraint in doc["assembly_constraints"]:
                lines.append(f"  - {constraint.get('kind')}: {constraint.get('text')}")
        if doc.get("dimensions"):
            lines.append("- Dimension tokens:")
            for dim in doc["dimensions"][:40]:
                lines.append(
                    f"  - `{dim.get('text')}` -> {dim.get('nominal')} {dim.get('unit') or ''}"
                    f" ({dim.get('kind')}, count={dim.get('count')})"
                )
        if doc.get("crops"):
            lines.append(f"- Crops: {len(doc['crops'])} file(s) under `crops/`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_evidence_manifest(
    paths: Sequence[str | Path],
    output_dir: str | Path,
    *,
    dpi: int = 240,
    render_crops: bool = True,
    search_dirs: Sequence[str | Path] | None = None,
) -> dict:
    """Extract all supplied drawings and write ``evidence.json`` and ``evidence.md``."""
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_paths: list[Path] = []
    for item in paths:
        path = Path(item)
        if path not in resolved_paths:
            resolved_paths.append(path)

    documents = [
        extract_evidence(path, output_dir, dpi=dpi, render_crops=render_crops)
        for path in resolved_paths
    ]
    _resolve_documents(
        documents,
        resolved_paths,
        [Path(p) for p in (search_dirs or [])],
    )

    references = [
        ref
        for doc in documents
        for ref in doc.get("references", [])
    ]
    assembly_items = [
        item
        for doc in documents
        for item in doc.get("assembly_items", [])
    ]
    assembly_constraints = [
        constraint
        for doc in documents
        for constraint in doc.get("assembly_constraints", [])
    ]
    document_type = "assembly" if (assembly_items or assembly_constraints or len(documents) > 1) else "single_part"

    units = next((doc.get("units") for doc in documents if doc.get("units")), None)
    missing = [
        ref["reference"]
        for doc in documents
        for ref in doc.get("resolved_references", [])
        if not ref.get("resolved")
    ]
    warnings: list[str] = []
    if missing:
        warnings.append("Missing referenced drawing(s): " + ", ".join(sorted(set(missing))))
    if any(doc.get("needs_ocr") for doc in documents):
        warnings.append("One or more raster pages have no extractable text; use the high-resolution crops/OCR.")

    manifest = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "document_type": document_type,
        "root_document": next(
            (doc["name"] for doc in documents if doc.get("assembly_items")),
            documents[0]["name"] if documents else None,
        ),
        "units": units,
        "needs_ocr": any(doc.get("needs_ocr") for doc in documents),
        "documents": documents,
        "references": sorted(set(references)),
        "assembly_items": assembly_items,
        "components": assembly_items,
        "assembly_constraints": assembly_constraints,
        "warnings": warnings,
        "missing_references": sorted(set(missing)),
    }

    (output_dir / "evidence.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (output_dir / "evidence.md").write_text(_manifest_markdown(manifest), encoding="utf-8")
    return manifest


def load_evidence(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
