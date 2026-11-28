"""fxi_kb_client — 上层写作项目直连 fxi-knowledge 的最小客户端。

只依赖标准库（urllib），无需安装 httpx/requests：

    from fxi_kb_client import FanficKBClient

    kb = FanficKBClient("http://127.0.0.1:8766", api_key=os.environ["FXI_KB_API_KEY"])
    plans = kb.timeline_map("斗罗大陆", q="冰火两仪眼")   # 选分叉点
    kb.create_fanfic("斗罗同人_小舞不死线", parent_work_id="斗罗大陆",
                     divergence_chapter=500, protagonist_name="唐三")
    pack = kb.fanfic_pack("斗罗同人_小舞不死线", chapter=1, focus_entities=["唐三", "小舞"])
    prompt = pack["markdown_prompt"]                      # 直接喂给写作模型
    result = kb.fanfic_commit("斗罗同人_小舞不死线", 1, "第1章 改命", draft_text)
    for warning in result["audit_warnings"]:
        print("吃书风险:", warning)

设计要点
- 读接口无需鉴权，写接口自动带 `X-API-Key`。
- 所有方法统一重试：连接错误、超时、5xx、429 指数退避重试（默认 3 次）。
- `fanfic_commit` 内含一次 LLM 解析（7–10 秒，长章可达 60 秒），单次超时默认 240 秒。
- 中文参数自动 URL 编码；返回值就是接口原始 JSON 的 dict，不做二次包装。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable

__all__ = ["FanficKBClient", "KBError", "KBConnectionError", "KBAuthError"]
__version__ = "1.0.0"

DEFAULT_BASE_URL = "http://127.0.0.1:8766"
DEFAULT_TIMEOUT = 60.0
COMMIT_TIMEOUT = 240.0
RETRY_STATUS = {429, 500, 502, 503, 504}


class KBError(RuntimeError):
    """服务端返回了业务错误（4xx 且非 401）。"""

    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        super().__init__(f"[{status}] {message}")
        self.status = status
        self.payload = payload


class KBConnectionError(RuntimeError):
    """网络层失败且重试耗尽。"""


class KBAuthError(KBError):
    """API Key 缺失或错误（401）。"""


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


class FanficKBClient:
    """fxi-knowledge HTTP 客户端。

    :param base_url: 服务地址，默认取环境变量 ``FXI_KB_BASE_URL``
    :param api_key: 写接口密钥，默认取环境变量 ``FXI_KB_API_KEY``
    :param timeout: 读接口超时（秒）
    :param retries: 失败重试次数（不含首次）
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = 3,
        backoff: float = 0.8,
    ) -> None:
        self.base_url = (base_url or os.environ.get("FXI_KB_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key or os.environ.get("FXI_KB_API_KEY") or ""
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.backoff = float(backoff)

    # ---------------------------------------------------------------- 底层

    def _request(
        self, method: str, path: str, *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
        write: bool = False,
    ) -> dict:
        query = {
            key: value for key, value in (params or {}).items()
            if value is not None and value != ""
        }
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query, doseq=True)

        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if write:
            if not self.api_key:
                raise KBAuthError(401, "写接口需要 api_key（或设置 FXI_KB_API_KEY）")
            headers["X-API-Key"] = self.api_key

        attempt = 0
        last_error: Exception | None = None
        while attempt <= self.retries:
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout or self.timeout,
                ) as response:
                    raw = response.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="ignore")
                try:
                    payload = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    payload = {"error": _one_line(raw)}
                message = _one_line(payload.get("error") or exc.reason)
                if exc.code == 401:
                    raise KBAuthError(401, message, payload) from None
                if exc.code in RETRY_STATUS and attempt < self.retries:
                    last_error = KBError(exc.code, message, payload)
                else:
                    raise KBError(exc.code, message, payload) from None
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                # 传输层问题（含读超时、响应被截断）都值得重试。
                last_error = KBConnectionError(f"{type(exc).__name__}: {exc}")
                if attempt >= self.retries:
                    raise last_error from None
            attempt += 1
            if attempt <= self.retries:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
        raise last_error or KBConnectionError("request failed")

    def _get(self, path: str, **kwargs: Any) -> dict:
        return self._request("GET", path, **kwargs)

    def _post(self, path: str, body: dict[str, Any], **kwargs: Any) -> dict:
        return self._request("POST", path, body=body, write=True, **kwargs)

    # ------------------------------------------------------- 作品与同人配置

    def health(self) -> dict:
        """`GET /health` —— 存活检查与作品列表。"""
        return self._get("/health")

    def create_work(self, title: str, description: str = "") -> dict:
        """`POST /api/works` —— 创建作品（同人或原创）。"""
        return self._post("/api/works", {"title": title, "description": description})

    def set_profile(self, work: str, **fields: Any) -> dict:
        """`POST /api/work_profile` —— 更新作品配置（分叉、主角名、读取层）。"""
        return self._post("/api/work_profile", {"work": work, **fields})

    def create_fanfic(
        self,
        title: str,
        *,
        parent_work_id: str,
        divergence_chapter: int,
        protagonist_name: str | None = None,
        description: str = "",
        create_if_exists: bool = False,
    ) -> dict:
        """建同人作品并绑定分叉点（原著该章之后的剧情对同人不可见）。

        已存在同名作品时默认直接复用（幂等），只有 ``create_if_exists=True``
        才会抛错，便于脚本反复调用。
        """
        created = True
        try:
            self.create_work(title, description)
        except KBError as exc:
            if exc.status == 400 and not create_if_exists:
                created = False  # 已存在同名作品，直接复用
            else:
                raise
        profile_fields: dict[str, Any] = {
            "parent_work_id": parent_work_id,
            "divergence_chapter": int(divergence_chapter),
        }
        if protagonist_name:
            profile_fields["protagonist_name"] = protagonist_name
        profile = self.set_profile(title, **profile_fields)
        return {
            "work": title,
            "created": created,
            "parent_work_id": profile.get("parent_work_id"),
            "divergence_chapter": profile.get("divergence_chapter"),
            "profile": profile,
        }

    # ------------------------------------------------------------- 读接口

    def timeline_map(
        self,
        work: str,
        *,
        from_chapter: int | None = None,
        to_chapter: int | None = None,
        q: str | None = None,
    ) -> dict:
        """`GET /api/timeline_map` —— 章节时间轴；带 ``q`` 时返回命中章号。"""
        return self._get("/api/timeline_map", params={
            "work": work, "from_chapter": from_chapter,
            "to_chapter": to_chapter, "q": q,
        })

    def find_divergence(self, work: str, keyword: str) -> list[int]:
        """按关键词返回候选分叉章号（`timeline_map?q=` 的便捷封装）。"""
        report = self.timeline_map(work, q=keyword)
        return list(report.get("matches") or report.get("match_chapters") or [])

    def fanfic_pack(
        self,
        work: str,
        chapter: int,
        *,
        window: int = 10,
        focus_entities: Iterable[str] | None = None,
    ) -> dict:
        """`GET /api/fanfic_pack` —— 写前一站式上下文包。"""
        focus = ",".join(str(name).strip() for name in (focus_entities or []) if str(name).strip())
        return self._get("/api/fanfic_pack", params={
            "work": work, "chapter": chapter, "window": window,
            "focus_entities": focus or None,
        })

    def fanfic_prompt(self, work: str, chapter: int, **kwargs: Any) -> str:
        """只要拼好的 markdown prompt（等价于 ``fanfic_pack(...)["markdown_prompt"]``）。"""
        return str(self.fanfic_pack(work, chapter, **kwargs).get("markdown_prompt") or "")

    def deconstruct(
        self,
        work: str,
        *,
        from_chapter: int = 1,
        to_chapter: int | None = None,
        mask_entities: bool = True,
        include_network: bool = False,
    ) -> dict:
        """`GET /api/deconstruct` —— 脱敏节拍骨架。

        ``include_network=True`` 时附带线网：库中已有该批次 active
        `storyline_network` 文档则直接读缓存，没有才按需生成（首次约 2–4 分钟，
        因为要跑两轮 LLM）。默认关闭，保持轻量。
        """
        return self._get("/api/deconstruct", params={
            "work": work,
            "from_chapter": from_chapter,
            "to_chapter": to_chapter if to_chapter is not None else from_chapter,
            "mask_entities": 1 if mask_entities else 0,
            "include_network": 1 if include_network else 0,
        }, timeout=self.timeout * 6 if include_network else None)

    def entity(
        self,
        work: str,
        name: str,
        *,
        at_chapter: int | None = None,
        limit: int = 20,
    ) -> dict:
        """`GET /api/entity` —— 实体档案（含 canonical / 事件 / 关系 / 认知 / 线程）。"""
        return self._get("/api/entity", params={
            "work": work, "name": name, "at_chapter": at_chapter, "limit": limit,
        })

    def relations(
        self, work: str, *, from_name: str | None = None,
        to_name: str | None = None, limit: int = 100,
    ) -> dict:
        """`GET /api/relations` —— 关系列表。"""
        return self._get("/api/relations", params={
            "work": work, "from_name": from_name, "to_name": to_name, "limit": limit,
        })

    def knowledge(
        self, work: str, *, holder: str | None = None,
        max_chapter: int | None = None, limit: int = 100,
    ) -> dict:
        """`GET /api/knowledge` —— 认知/信息差（known_secret / false_belief）。"""
        return self._get("/api/knowledge", params={
            "work": work, "holder": holder,
            "max_chapter": max_chapter, "limit": limit,
        })

    def context(
        self, work: str, chapter: int, *,
        max_chars: int = 60_000, funnel: bool = True,
        include_kinds: str | None = None,
        ref_work: str | None = None, ref_scope_key: str | None = None,
    ) -> dict:
        """`GET /api/context` —— 组装下一章上下文。

        include_kinds 用逗号分隔白名单（如 ``long_term_archive,storyline_network``）；
        ref_work + ref_scope_key 只读挂载另一部作品已审核的线网批次。
        """
        params: dict[str, Any] = {
            "work": work, "chapter": chapter, "max_chars": max_chars,
            "funnel": 1 if funnel else 0,
        }
        if include_kinds:
            params["include_kinds"] = include_kinds
        if ref_work and ref_scope_key:
            params["ref_work"] = ref_work
            params["ref_scope_key"] = ref_scope_key
        return self._get("/api/context", params=params)
    def canon_horizon(self, work: str, *, window: int = 10) -> dict:
        """`GET /api/canon_horizon` —— 原著先知窗口（分叉之后 N 章的事件/机缘）。"""
        return self._get("/api/canon_horizon", params={"work": work, "window": window})

    def search(
        self, q: str, *, work: str | None = None, top_k: int = 10,
    ) -> dict:
        """`GET /api/search` —— 原文词法检索。"""
        return self._get("/api/search", params={"q": q, "work": work, "top_k": top_k})

    def events(self, work: str, chapter: int) -> dict:
        """`GET /api/events` —— 某章的场景事件。"""
        return self._get("/api/events", params={"work": work, "chapter": chapter})

    # ------------------------------------------------------------- 写接口

    def fanfic_commit(
        self,
        work: str,
        chapter_index: int,
        title: str,
        content: str,
        *,
        timeout: float = COMMIT_TIMEOUT,
    ) -> dict:
        """`POST /api/fanfic_commit` —— 写后一键入库 + 吃书审计。

        返回 ``{status, applied_deltas, deltas, scenes, failed_chapters, audit_warnings}``。
        ``audit_warnings`` 非空时建议先改稿再继续下一章。
        """
        if not str(content or "").strip():
            raise ValueError("content 不能为空")
        return self._post("/api/fanfic_commit", {
            "work": work,
            "chapter_index": int(chapter_index),
            "title": title,
            "content": content,
        }, timeout=timeout)

    # ------------------------------------------------------- 工件直入与回滚

    def save_document(
        self, work: str, kind: str, scope_key: str, content: dict[str, Any], *,
        markdown: str | None = None,
        source_chapters: list[int] | None = None,
        status: str = "draft", **fields: Any,
    ) -> dict:
        """`POST /api/documents` —— 外部强模型产出的工件直接入库。

        ``kind=archive_update`` 会被归一为 review_draft / module_diffs /
        updated_archive_markdown 三块，并强制停在待审状态。
        """
        body: dict[str, Any] = {
            "work": work, "kind": kind, "scope_key": scope_key,
            "content": content, "status": status,
        }
        if markdown is not None:
            body["markdown"] = markdown
        if source_chapters is not None:
            body["source_chapters"] = source_chapters
        body.update(fields)
        return self._post("/api/documents", body)

    def review_document(
        self, work: str, document_id: str, *,
        action: str = "accept", note: str | None = None,
        base_version: int | None = None,
    ) -> dict:
        """`POST /api/documents/review` —— accept 后自动 supersede 旧 active 并投影。"""
        body: dict[str, Any] = {
            "work": work, "document_id": document_id, "action": action,
        }
        if note is not None:
            body["note"] = note
        if base_version is not None:
            body["base_version"] = base_version
        return self._post("/api/documents/review", body)

    def rollback_work(self, work: str, from_chapter: int) -> dict:
        """`POST /api/works/{id}/rollback` —— 契约 I8 单章回滚。"""
        from urllib.parse import quote

        return self._post(
            f"/api/works/{quote(str(work), safe='')}/rollback",
            {"work": work, "from_chapter": int(from_chapter)},
        )

    def commit_and_check(self, work: str, chapter_index: int, title: str, content: str) -> dict:
        """提交并给出可直接判断的结论（便于上层自动重试或人工介入）。"""
        result = self.fanfic_commit(work, chapter_index, title, content)
        warnings = list(result.get("audit_warnings") or [])
        return {
            **result,
            "ok": result.get("status") == "completed" and not warnings,
            "needs_revision": bool(warnings) or bool(result.get("failed_chapters")),
        }


if __name__ == "__main__":  # 手动冒烟：python fxi_kb_client.py
    client = FanficKBClient()
    print(json.dumps(client.health(), ensure_ascii=False, indent=2))
