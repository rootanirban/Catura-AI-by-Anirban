"""services.files (split from the original main.py)."""

from fastapi import FastAPI
import requests
from urllib.parse import urlparse
import base64
import io
from PIL import Image
from app.utils.url_safety import (
    HARD_DOWNLOAD_CEILING_BYTES,
    MAX_BINARY_DOC_BYTES,
    MAX_IMAGE_B64_BYTES,
    MAX_IMAGE_RAW_BYTES,
    MAX_TEXT_FILE_BYTES,
    _CODE_EXTENSIONS,
    _IMAGE_EXTENSIONS,
    _PDF_EXTENSION,
    _client_safe_error,
    _ext,
    _is_safe_public_url,
    _read_capped,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)


def fetch_file_content_for_ai(url: str, want_pdf_b64: bool = False) -> dict:
    """
    Download a file from `url` and return a structured dict:

      For text/code files:
        { "kind": "text", "ext": str, "content": str, "truncated": bool }

      For images (sent as base64 to vision-capable models):
        { "kind": "image", "ext": str, "mime": str, "b64": str }

      For PDFs / Word docs (extract text where possible):
        { "kind": "text", "ext": str, "content": str, "truncated": bool }

      On failure:
        { "kind": "error", "reason": str }
    """
    ok, reason = _is_safe_public_url(url)
    if not ok:
        return {"kind": "error", "reason": f"URL not allowed: {reason}"}

    ext = _ext(url)

    try:
        # allow_redirects=False: we never blindly follow a 3xx. If the trusted
        # storage host redirects us somewhere, we re-validate that target
        # against the same allow-list/private-IP checks before following it
        # manually, so an attacker can't use a redirect to pivot us onto an
        # internal address.
        resp = _http.get(url, timeout=12, stream=True, allow_redirects=False)

        redirect_hops = 0
        while resp.is_redirect and redirect_hops < 5:
            location = resp.headers.get("Location")
            if not location:
                return {"kind": "error", "reason": "Redirect with no Location header"}
            next_url = requests.compat.urljoin(url, location)
            ok, reason = _is_safe_public_url(next_url)
            if not ok:
                return {
                    "kind": "error",
                    "reason": f"Redirect target not allowed: {reason}",
                }
            url = next_url
            resp = _http.get(url, timeout=12, stream=True, allow_redirects=False)
            redirect_hops += 1

        if resp.status_code != 200:
            return {"kind": "error", "reason": f"HTTP {resp.status_code}"}

        # Bail before downloading anything if the server tells us up front
        # that the file is absurdly large. (Content-Length can be absent or
        # lied about, which is exactly why every branch below also uses a
        # capped streaming read instead of trusting this alone.)
        content_length = resp.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > HARD_DOWNLOAD_CEILING_BYTES:
                    return {"kind": "error", "reason": "File too large"}
            except ValueError:
                pass

        content_type = (
            resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        )

        # ── Images ──────────────────────────────────────────────────────────
        is_image = ext in _IMAGE_EXTENSIONS or content_type.startswith("image/")
        if is_image:
            raw, _truncated = _read_capped(resp, MAX_IMAGE_RAW_BYTES)
            if len(raw) > MAX_IMAGE_B64_BYTES:
                # Compress via Pillow before encoding
                try:
                    img = Image.open(io.BytesIO(raw))
                    img.thumbnail((1280, 1280), Image.LANCZOS)
                    buf = io.BytesIO()
                    fmt = "JPEG" if ext in ("jpg", "jpeg") else "PNG"
                    img.save(buf, format=fmt, quality=82)
                    raw = buf.getvalue()
                except (OSError, ValueError) as e:
                    logger.info(
                        f"[fetch_file_content_for_ai] image resize skipped: {e}"
                    )
                    # send original if resize fails
            mime = content_type if content_type.startswith("image/") else f"image/{ext}"
            return {
                "kind": "image",
                "ext": ext,
                "mime": mime,
                "b64": base64.b64encode(raw).decode("utf-8"),
            }

        # ── PDF — extract text ───────────────────────────────────────────────
        if ext in _PDF_EXTENSION or content_type == "application/pdf":
            raw, doc_truncated = _read_capped(resp, MAX_BINARY_DOC_BYTES)
            if doc_truncated:
                return {"kind": "error", "reason": "PDF exceeds maximum allowed size"}
            # Native-PDF models (Claude Fable 5.2) get the PDF itself so they can
            # read scanned pages, charts and layout — not just extracted text.
            if want_pdf_b64:
                return {
                    "kind": "pdf",
                    "ext": "pdf",
                    "pdf_b64": base64.b64encode(raw).decode("utf-8"),
                }
            text = _extract_pdf_text(raw)
            if not text:
                return {
                    "kind": "error",
                    "reason": "PDF has no extractable text (scanned/image-only)",
                }
            truncated = len(text) > MAX_TEXT_FILE_BYTES
            return {
                "kind": "text",
                "ext": "pdf",
                "content": text[:MAX_TEXT_FILE_BYTES],
                "truncated": truncated,
            }

        # ── Word docx — extract text ─────────────────────────────────────────
        if ext == "docx" or "wordprocessingml" in content_type:
            raw, doc_truncated = _read_capped(resp, MAX_BINARY_DOC_BYTES)
            if doc_truncated:
                return {
                    "kind": "error",
                    "reason": "Document exceeds maximum allowed size",
                }
            text = _extract_docx_text(raw)
            if not text:
                return {"kind": "error", "reason": "Could not extract text from .docx"}
            truncated = len(text) > MAX_TEXT_FILE_BYTES
            return {
                "kind": "text",
                "ext": "docx",
                "content": text[:MAX_TEXT_FILE_BYTES],
                "truncated": truncated,
            }

        # ── Text / code files ────────────────────────────────────────────────
        is_text = (
            ext in _CODE_EXTENSIONS
            or content_type.startswith("text/")
            or content_type
            in (
                "application/json",
                "application/xml",
                "application/javascript",
                "application/x-yaml",
            )
        )
        if is_text:
            raw, truncated = _read_capped(resp, MAX_TEXT_FILE_BYTES)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = raw.decode("latin-1")
                except UnicodeDecodeError:
                    return {"kind": "error", "reason": "File is binary (not text)"}
            return {
                "kind": "text",
                "ext": ext or "txt",
                "content": text,
                "truncated": truncated,
            }

        # ── Unknown type — try reading as text anyway ────────────────────────
        raw, truncated = _read_capped(resp, MAX_TEXT_FILE_BYTES)
        try:
            text = raw.decode("utf-8")
            return {
                "kind": "text",
                "ext": ext or "bin",
                "content": text,
                "truncated": truncated,
            }
        except UnicodeDecodeError:
            return {
                "kind": "error",
                "reason": f"Unsupported binary file type: {ext or content_type}",
            }

    except requests.exceptions.Timeout:
        return {"kind": "error", "reason": "Timeout downloading file"}
    except requests.exceptions.RequestException as exc:
        logger.warning(f"⚠️ [fetch_file_content_for_ai] network error: {exc}")
        return {
            "kind": "error",
            "reason": _client_safe_error(exc, "fetch_file_content_for_ai"),
        }
    except Exception as exc:
        _log_unexpected("fetch_file_content_for_ai", exc)
        return {
            "kind": "error",
            "reason": _client_safe_error(exc, "fetch_file_content_for_ai"),
        }


def _extract_pdf_text(raw: bytes) -> str:
    """Extract plain text from a PDF binary using pypdf (falls back to pdfminer)."""
    # Try pypdf first (fast, no extra deps beyond what's usually installed)
    try:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(raw))
        parts = []
        for page in reader.pages:
            t = page.extract_text()
            if t:
                parts.append(t)
        return "\n\n".join(parts).strip()
    except ImportError:
        pass
    except Exception as e:
        # pypdf can raise many different internal errors on malformed PDFs
        # (PdfReadError and friends aren't consistently exported across
        # versions), so this stays broad — but we still log it as an
        # unexpected event rather than swallowing it silently, since a
        # working PDF failing to parse here is worth knowing about.
        _log_unexpected("_extract_pdf_text (pypdf)", e)

    # Fallback: try pdfminer.six
    try:
        from pdfminer.high_level import extract_text as pm_extract

        return pm_extract(io.BytesIO(raw)).strip()
    except ImportError:
        pass
    except Exception as e:
        _log_unexpected("_extract_pdf_text (pdfminer)", e)

    return ""


def _extract_docx_text(raw: bytes) -> str:
    """Extract plain text from a .docx binary using python-docx."""
    try:
        import docx

        doc = docx.Document(io.BytesIO(raw))
        lines = [p.text for p in doc.paragraphs if p.text.strip()]
        return "\n".join(lines).strip()
    except ImportError:
        pass
    except Exception as e:
        # python-docx doesn't export a single consistent exception type for
        # malformed .docx files either — keep this broad, but logged.
        _log_unexpected("_extract_docx_text", e)
    return ""


def _file_title_from_url(url: str, fallback: str = "document.pdf") -> str:
    """Best-effort human file name from a storage URL (used as the PDF title)."""
    try:
        from urllib.parse import unquote

        name = unquote(urlparse(url).path.rsplit("/", 1)[-1]).strip()
        return name[:200] or fallback
    except (ValueError, AttributeError):
        return fallback


def build_file_context_for_prompt_ex(
    file_urls: list, native_pdf: bool = False
) -> tuple:
    """
    Like build_file_context_for_prompt, but also returns PDFs that should be
    handed to the model natively (only when `native_pdf` is True).

    Returns (text_context: str, vision_images: list, pdf_docs: list)
      pdf_docs: list of {"b64": str, "title": str}
    """
    if not file_urls:
        return "", [], []

    text_parts = []
    vision_images = []
    pdf_docs = []

    for url in file_urls:
        if not url:
            continue
        result = fetch_file_content_for_ai(url, want_pdf_b64=native_pdf)
        kind = result.get("kind")
        ext = result.get("ext", "")

        if kind == "image":
            vision_images.append({"mime": result["mime"], "b64": result["b64"]})
            text_parts.append(f"[Image attached: {ext.upper()} — analysed via vision]")

        elif kind == "pdf":
            title = _file_title_from_url(url)
            pdf_docs.append({"b64": result["pdf_b64"], "title": title})
            text_parts.append(f"[PDF attached: {title} — provided to you directly]")

        elif kind == "text":
            content = result["content"]
            truncated = result.get("truncated", False)
            label = ext.upper() if ext else "FILE"
            header = f"=== ATTACHED FILE ({label}) ==="
            footer = (
                "[...file truncated — showing first 200 KB...]"
                if truncated
                else f"=== END OF {label} ==="
            )
            text_parts.append(f"{header}\n{content}\n{footer}")

        elif kind == "error":
            reason = result.get("reason", "unknown error")
            text_parts.append(f"[File could not be read: {reason}]")

    return "\n\n".join(text_parts), vision_images, pdf_docs


def build_file_context_for_prompt(file_urls: list) -> tuple:
    """
    For each URL in file_urls, fetch content and build:
      - `text_context`  : str  injected into system / user prompt
      - `vision_images` : list of {"mime":…, "b64":…} for vision-capable models

    Returns (text_context: str, vision_images: list)
    """
    text_context, vision_images, _pdfs = build_file_context_for_prompt_ex(
        file_urls, native_pdf=False
    )
    return text_context, vision_images


app = FastAPI()
