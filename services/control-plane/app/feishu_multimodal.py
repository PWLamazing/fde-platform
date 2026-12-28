"""FR-007: Feishu Cloud Doc / Wiki PRD Reader & Multimodal Screenshot Vision Loader.

Capabilities:
1. Detect Feishu Doc / Wiki URLs (`feishu.cn/docx/...`, `feishu.cn/wiki/...`, `larkoffice.com/...`) inside
   requirement descriptions, Feishu chat messages, defect descriptions, or Q&A queries.
2. Fetch clean raw document title + text via Feishu Open API using the configured `feishu_app_id` /
   `feishu_app_secret`, with 5-minute TTL caching and non-blocking permission hints.
3. Extract local FDE image attachments (`/api/product/attachments/<hex>.<ext>`) and convert them into
   OpenAI-compatible `data:image/...;base64,...` Vision payloads (capped cleanly by count & byte budget).
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from . import product_runtime


FEISHU_DOC_URL_RE = re.compile(
    r"https?://[A-Za-z0-9._-]+\.(?:feishu\.cn|larkoffice\.com|larksuite\.com)/(docx|docs|wiki)/([A-Za-z0-9_-]{8,64})",
    re.IGNORECASE,
)
LOCAL_ATTACHMENT_RE = re.compile(r"/api/product/attachments/([0-9a-f]{32}\.(?:png|jpg|webp|gif))")

MAX_DOCS_PER_CALL = 3
MAX_DOC_CHARS = 14_000
MAX_IMAGES_PER_CALL = 4
MAX_IMAGE_BYTES_FOR_VISION = 4 * 1024 * 1024

_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}  # app_id -> (expires_at, token)
_DOC_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}  # (kind, token) -> (expires_at, doc_info)


def _attachments_dir() -> Path:
    if product_runtime.enabled():
        return Path("/etc/fde/console/attachments")
    return Path(__file__).resolve().parents[1] / "attachments"


def extract_feishu_doc_refs(text: str) -> list[dict[str, str]]:
    """Extract unique Feishu Doc/Wiki links from freeform text."""
    if not text:
        return []
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for m in FEISHU_DOC_URL_RE.finditer(str(text)):
        kind = m.group(1).lower()
        token = m.group(2).strip()
        key = (kind, token)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "token": token, "url": m.group(0)})
        if len(out) >= MAX_DOCS_PER_CALL:
            break
    return out


def extract_local_attachment_names(text: str) -> list[str]:
    """Extract unique FDE attachment filenames referenced in text or Markdown image tags."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in LOCAL_ATTACHMENT_RE.finditer(str(text)):
        name = m.group(1)
        if name not in seen:
            seen.add(name)
            out.append(name)
            if len(out) >= MAX_IMAGES_PER_CALL:
                break
    return out


def _get_feishu_tenant_token(settings: dict[str, Any]) -> tuple[str, str]:
    """Return (tenant_access_token, error_message)."""
    app_id = str(settings.get("feishu_app_id") or "").strip()
    app_secret = str(settings.get("feishu_app_secret") or "").strip()
    if not app_id or not app_secret:
        return "", "未配置飞书 App ID / App Secret，无法读取云文档"
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _TOKEN_CACHE.get(app_id)
        if hit and hit[0] > now:
            return hit[1], ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        tok = str(data.get("tenant_access_token") or "").strip()
        if not tok:
            return "", f"获取飞书 tenant_access_token 失败：{data.get('msg') or '空令牌'}"
        ttl = max(60, min(6000, int(data.get("expire") or 3600) - 120))
        with _CACHE_LOCK:
            _TOKEN_CACHE[app_id] = (now + ttl, tok)
        return tok, ""
    except Exception as exc:
        return "", f"连接飞书认证接口失败：{exc}"


def _feishu_get_json(path: str, token: str, *, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        "https://open.feishu.cn" + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return resp.status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"msg": raw[:200]}
        return exc.code, body if isinstance(body, dict) else {}
    except Exception as exc:
        return 0, {"msg": str(exc)}


def _format_feishu_error(status: int, body: dict[str, Any], kind: str) -> str:
    code = body.get("code")
    msg = str(body.get("msg") or "").strip()
    if status in (401, 403) or code in (99991672, 1770032, 131006):
        scope_hint = "wiki:wiki:readonly 与 docx:document:readonly" if kind == "wiki" else "docx:document:readonly"
        return (
            f"无权限读取该飞书文档（HTTP {status} / code={code}）。"
            f"请在飞书开放平台为应用开通 {scope_hint} 权限，并确保将该文档阅读权限分享给 FDE 机器人。"
        )
    return f"读取飞书文档失败（HTTP {status} / code={code}）：{msg[:160]}"


def fetch_feishu_doc(ref: dict[str, str], settings: dict[str, Any]) -> dict[str, Any]:
    """Fetch a single Feishu Doc/Wiki node cleanly with 5-min caching and safe error reporting."""
    kind = str(ref.get("kind") or "docx").lower()
    token_id = str(ref.get("token") or "").strip()
    url = str(ref.get("url") or "")
    cache_key = (kind, token_id)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _DOC_CACHE.get(cache_key)
        if hit and hit[0] > now:
            return dict(hit[1])

    tenant_tok, tok_err = _get_feishu_tenant_token(settings)
    if not tenant_tok:
        return {"url": url, "kind": kind, "ok": False, "title": "", "content": "", "error": tok_err}

    doc_id = token_id
    doc_title = ""
    if kind == "wiki":
        st_w, w_body = _feishu_get_json(
            f"/open-apis/wiki/v2/spaces/get_node?token={urllib.parse.quote(token_id, safe='')}",
            tenant_tok,
        )
        if st_w != 200 or w_body.get("code") not in (0, None):
            return {"url": url, "kind": kind, "ok": False, "title": "", "content": "", "error": _format_feishu_error(st_w, w_body, "wiki")}
        node = (w_body.get("data") or {}).get("node") or {}
        obj_type = str(node.get("obj_type") or "").lower()
        doc_title = str(node.get("title") or "").strip()
        doc_id = str(node.get("obj_token") or "").strip()
        if not doc_id or obj_type not in ("docx", "doc"):
            return {
                "url": url,
                "kind": kind,
                "ok": False,
                "title": doc_title,
                "content": "",
                "error": f"该知识库节点类型为 {obj_type or 'unknown'}，目前仅支持读取新版文档（docx）",
            }

    # Fetch document metadata (title)
    if not doc_title:
        st_meta, meta_body = _feishu_get_json(f"/open-apis/docx/v1/documents/{urllib.parse.quote(doc_id, safe='')}", tenant_tok)
        if st_meta == 200 and meta_body.get("code") in (0, None):
            doc_title = str(((meta_body.get("data") or {}).get("document") or {}).get("title") or "").strip()

    # Fetch raw text content
    st_raw, raw_body = _feishu_get_json(
        f"/open-apis/docx/v1/documents/{urllib.parse.quote(doc_id, safe='')}/raw_content",
        tenant_tok,
    )
    if st_raw != 200 or raw_body.get("code") not in (0, None):
        return {"url": url, "kind": kind, "ok": False, "title": doc_title, "content": "", "error": _format_feishu_error(st_raw, raw_body, kind)}

    content = str((raw_body.get("data") or {}).get("content") or "").strip()
    truncated = False
    if len(content) > MAX_DOC_CHARS:
        content = content[:MAX_DOC_CHARS] + "\n...<飞书文档正文过长，已按 14,000 字符安全截断>"
        truncated = True

    res = {
        "url": url,
        "kind": kind,
        "doc_id": doc_id,
        "ok": True,
        "title": doc_title or f"飞书文档 ({doc_id[:8]})",
        "content": content,
        "chars": len(content),
        "truncated": truncated,
        "error": "",
    }
    with _CACHE_LOCK:
        _DOC_CACHE[cache_key] = (now + 300.0, res)
        if len(_DOC_CACHE) > 64:
            _DOC_CACHE.clear()
    return dict(res)


def load_image_data_urls(text: str, *, base_dir: Path | None = None) -> list[dict[str, Any]]:
    """Load referenced local FDE attachment images as base64 data URLs for Vision-capable LLMs."""
    names = extract_local_attachment_names(text)
    if not names:
        return []
    att_dir = base_dir or _attachments_dir()
    media_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
    loaded: list[dict[str, Any]] = []
    for name in names:
        fp = att_dir / name
        if not fp.is_file():
            continue
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        if not raw or len(raw) > MAX_IMAGE_BYTES_FOR_VISION:
            continue
        ext = name.rsplit(".", 1)[-1].lower()
        mime = media_map.get(ext, "image/png")
        b64 = base64.b64encode(raw).decode("ascii")
        loaded.append({
            "name": name,
            "mime": mime,
            "size": len(raw),
            "data_url": f"data:{mime};base64,{b64}",
        })
    return loaded


def build_multimodal_user_content(user_prompt: str, images: list[str] | None) -> str | list[dict[str, Any]]:
    """Return plain string when no images exist, or OpenAI-compatible multimodal content array."""
    valid_urls = [str(u).strip() for u in (images or []) if isinstance(u, str) and str(u).strip().startswith("data:image/")]
    if not valid_urls:
        return user_prompt
    parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
    for url in valid_urls[:MAX_IMAGES_PER_CALL]:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def enrich_context(text: str, settings: dict[str, Any], *, attachments_dir: Path | None = None) -> dict[str, Any]:
    """Extract and load both Feishu Cloud Doc PRDs and local screenshot Vision data URLs from text."""
    doc_refs = extract_feishu_doc_refs(text)
    docs = [fetch_feishu_doc(ref, settings) for ref in doc_refs]
    images = load_image_data_urls(text, base_dir=attachments_dir)
    return {
        "docs": docs,
        "ok_docs": [d for d in docs if d.get("ok") and d.get("content")],
        "doc_warnings": [f"{d['url']}: {d['error']}" for d in docs if not d.get("ok") and d.get("error")],
        "images": images,
        "image_data_urls": [img["data_url"] for img in images],
        "summary_badge": (
            f"飞书文档 {len([d for d in docs if d.get('ok')])}/{len(docs)}" if docs else ""
        )
        + ((" · " if docs and images else "") + (f"视觉截图 {len(images)} 张" if images else "")),
    }
