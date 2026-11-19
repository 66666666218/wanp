"""AI 洗稿器 (OpenAI 协议兼容: DeepSeek / 通义 / 智谱 / OpenAI 均可)

输入: 抓取到的原文 + 已换成占位符的网盘链接
输出: 结构化稿件 {title, digest, sections}
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

import requests

from config.settings import settings
from core import metrics
from core.log import log as _log
from pipeline import skeleton
from prompts.rewrite import (DEAI_POLISH_SYSTEM, DEAI_POLISH_USER, SYSTEM,
                             build_user_prompt)


@dataclass
class Section:
    type: str
    text: str = ""
    level: int = 2
    items: list[str] = field(default_factory=list)
    index: int = 0
    caption: str = ""


@dataclass
class RewriteOutput:
    title: str
    digest: str
    sections: list[Section] = field(default_factory=list)
    raw: str = ""
    model: str = ""
    tokens: int = 0


class RewriteError(Exception):
    pass


def _strip_fence(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _extract_json(text: str) -> dict:
    """容错解析: 模型偶尔会在 JSON 前后加废话。"""
    try:
        return json.loads(_strip_fence(text))
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        raise RewriteError(f"模型未返回 JSON: {text[:200]}")
    try:
        return json.loads(m.group(0))
    except Exception as e:  # noqa: BLE001
        raise RewriteError(f"JSON 解析失败: {e}; 原文: {text[:200]}") from e


def call_llm(system: str, user: str, temperature: float | None = None) -> tuple[str, str, int]:
    """返回 (content, model, total_tokens)。

    发行版(license_enforce)强制走云端代理 —— 即使 .env 被改成
    LLM_VIA_LICENSE_SERVER=0 也绕不过去, 收费统一云端。
    """
    if settings.llm_via_license_server or settings.license_enforce:
        from core import cloud_license

        try:
            base, api_key = cloud_license.llm_credentials()
        except cloud_license.CloudLicenseError as exc:
            raise RewriteError(f"云端 AI 未授权: {exc}") from exc
        url = f"{base}/llm/chat/completions"
    else:
        if not settings.llm_api_key:
            raise RewriteError(
                "未配置 LLM API Key。请在 .env 设置 DEEPSEEK_API_KEY，"
                "或开启 LLM_VIA_LICENSE_SERVER=1 走云端代理"
            )
        base = settings.llm_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        api_key = settings.llm_api_key
    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": settings.llm_temperature if temperature is None else temperature,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    # 退避重试: 429(限流)/5xx(服务端抖动)/网络异常都可能偶发, 一次失败就丢一篇稿太脆
    last = ""
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=settings.llm_timeout)
            metrics.bump("llm")
        except requests.RequestException as e:
            metrics.bump("llm", ok=False)
            last = f"网络异常: {e}"
            time.sleep(2 ** attempt)
            continue

        if r.status_code == 200:
            break
        # 4xx 里除 429 外都是请求本身有问题(如 key 错), 重试无用
        if r.status_code != 429 and r.status_code < 500:
            raise RewriteError(f"LLM 请求失败 {r.status_code}: {r.text[:300]}")
        last = f"{r.status_code}: {r.text[:200]}"
        time.sleep(2 ** attempt)
    else:
        raise RewriteError(f"LLM 请求连续失败(已重试 3 次): {last}")

    data = r.json()
    try:
        content = data["choices"][0]["message"]["content"]
    except Exception as e:  # noqa: BLE001
        raise RewriteError(f"LLM 返回结构异常: {str(data)[:300]}") from e
    usage = data.get("usage", {}) or {}
    return content or "", data.get("model", settings.llm_model), int(usage.get("total_tokens", 0))


def _skeleton_brief(title: str, content: str, mode: str) -> tuple[str, int]:
    """把原文压成"没有原句的要点", 返回 (brief, 压缩消耗的 token)。

    只在 expand 且原文够长时启用 —— 短推文本来就不会照搬, 多压一次纯浪费 token。
    ★ 任何一步失败都返回空 brief, 调用方自动回退到"原文全文"老路:
      宁可出一篇可能偏像的稿, 也不能因为压缩失败整篇作废。
    """
    if not settings.skeleton_enabled:
        return "", 0
    if mode != "expand" or len(content or "") < settings.skeleton_min_chars:
        return "", 0

    skel = skeleton.extract(content)
    key = skeleton.cache_key(title, content)
    pts = skeleton.cached(key)
    spent = 0
    if pts is None:
        try:
            from prompts.rewrite import COMPRESS_SYSTEM, build_compress_prompt

            raw, _model, spent = call_llm(
                COMPRESS_SYSTEM, build_compress_prompt(title, content), temperature=0.2)
            data = _extract_json(raw)
            pts = [str(x).strip() for x in (data.get("points") or []) if str(x).strip()]
        except Exception as e:  # noqa: BLE001
            _log(f"    · 骨架压缩失败({type(e).__name__}), 回退原文全文出稿")
            return "", spent
        if not pts:
            _log("    · 骨架压缩返回空要点, 回退原文全文出稿")
            return "", spent
        skeleton.remember(key, pts)
    return skeleton.render_brief(skel, pts, title), spent


# ---- 公众号硬限制 -----------------------------------------------------------
#: 微信草稿标题上限(后台会直接拒 >64)
TITLE_MAX = 64
#: 超过这个长度就提示 —— 公众号标题在列表页会被截断, 20-30 字最好读
TITLE_WARN = 30
#: 微信摘要上限(超出会被截断, 分享卡片上看不全)
DIGEST_MAX = 120


def fit_wechat(title: str, digest: str) -> tuple[str, str, list[str]]:
    """把标题/摘要收进公众号硬限制, 返回 (title, digest, 提示列表)。

    ★ 以前只在 mp 后台的 `_precheck` 里"警告"超长, 但草稿照样带着超长标题
      去请求, 由微信侧截断 —— 用户看到的是"标题被砍了一半"。
      在出稿阶段就收口, 长度问题在本地就解决。
    """
    t = (title or "").strip()
    d = (digest or "").strip()
    notes: list[str] = []
    if len(t) > TITLE_MAX:
        notes.append(f"标题 {len(t)} 字超过微信上限 {TITLE_MAX}, 已截断")
        t = t[:TITLE_MAX]
    elif len(t) > TITLE_WARN:
        notes.append(f"标题 {len(t)} 字偏长(建议 ≤{TITLE_WARN}), 列表页可能被截断")
    if len(d) > DIGEST_MAX:
        notes.append(f"摘要 {len(d)} 字超过微信上限 {DIGEST_MAX}, 已截断")
        d = d[:DIGEST_MAX]
    return t, d, notes


def rewrite(
    title: str,
    content: str,
    placeholders: dict[str, str],
    image_count: int = 0,
    mode: str = "auto",
    style: str = "auto",
    extra_instruction: str = "",
    temperature: float | None = None,
    min_images: int = 2,
    bench_note: str = "",
    origin: str = "redian",
    no_source: bool = False,
    ref_note: str = "",
) -> RewriteOutput:
    """执行洗稿。

    mode: auto(按字数自动选) / rewrite / expand
    style: auto / practical(干货) / hype(种草) / deep(深度) —— 用于同一篇出多版
    origin: 素材来源。非 "redian"(如抖音) 时提示词会显式声明"没有原文",
            防止模型把素材卡当成原文、自行编造视频内容。
    no_source: 抓取失败/降级后仍然没有正文。与 origin 是两回事:
            公众号源也可能抓不到全文, 这时同样必须禁止模型编造。
    """
    if mode == "auto":
        mode = "rewrite" if len(content) >= 800 else "expand"

    brief, skel_tokens = _skeleton_brief(title, content, mode)

    # 长度目标只对 expand 生效(改写模式的目标长度另算, 见 prompts/rewrite.py);
    # 用配置传进去, 别再写死在提示词里 —— 那样每次想调都得改代码。
    # 云端模式：prompt 由 license-server 组装，客户端只发素材/参数；
    # 本地模式：仍用本仓库的 prompts/rewrite.py（开发/离线调试）。
    # 发行版(license_enforce)强制云端 —— 与 call_llm 一致，内容判定也一起走云端。
    if settings.llm_via_license_server or settings.license_enforce:
        from core import cloud_license

        try:
            verdict, reasons, decision_token = cloud_license.policy_check(
                title, content, action="generate")
        except cloud_license.CloudLicenseError as exc:
            raise RewriteError(f"云端内容判定失败: {exc}") from exc
        if verdict == "deny":
            raise RewriteError("云端内容判定拒绝: " + "；".join(reasons))
        if verdict == "hold" and reasons:
            _log(f"    ! 云端判定需复核: {'；'.join(reasons)}")

        payload = {
            "mode": mode,
            "title": title,
            "content": content,
            "placeholders": placeholders,
            "image_count": image_count,
            "style": style,
            "min_images": min_images,
            "bench_note": bench_note,
            "len_range": [settings.expand_min_chars, settings.expand_max_chars],
            "skeleton_brief": brief,
            "origin": origin,
            "no_source": no_source,
            "ref_note": ref_note,
            "extra_instruction": extra_instruction,
            "temperature": temperature,
        }
        try:
            raw, model, tokens = cloud_license.generate_rewrite(
                payload, decision_token=decision_token)
        except cloud_license.CloudLicenseError as exc:
            raise RewriteError(f"云端生成失败: {exc}") from exc
    else:
        user = build_user_prompt(mode, title, content, placeholders, image_count,
                                 style=style, min_images=min_images, bench_note=bench_note,
                                 len_range=(settings.expand_min_chars,
                                            settings.expand_max_chars),
                                 skeleton_brief=brief, origin=origin,
                                 no_source=no_source, ref_note=ref_note)
        if extra_instruction:
            user += f"\n\n【本次附加要求】{extra_instruction}"

        raw, model, tokens = call_llm(SYSTEM, user, temperature=temperature)
    tokens += skel_tokens          # 压缩调用也花 token, 不能漏记
    data = _extract_json(raw)

    sections: list[Section] = []
    for s in data.get("sections", []) or []:
        if not isinstance(s, dict):
            continue
        sections.append(
            Section(
                type=str(s.get("type", "paragraph")),
                text=str(s.get("text", "") or ""),
                level=int(s.get("level", 2) or 2),
                items=[str(x) for x in (s.get("items") or [])],
                index=int(s.get("index", 0) or 0),
                caption=str(s.get("caption", "") or ""),
            )
        )

    # 安全兜底: 模型若把占位符弄丢了, 至少把第一个链接补到文末
    body = " ".join([s.text for s in sections] + [i for s in sections for i in s.items])
    if placeholders and not re.search(r"\[\[LINK:\s*\d+\s*\]\]", body):
        first = next(iter(placeholders))
        sections.append(Section(type="paragraph", text=f"资源获取：{first}"))

    title, digest, fit_notes = fit_wechat(
        str(data.get("title", "") or title), str(data.get("digest", "") or ""))
    for n in fit_notes:
        _log(f"    · {n}")

    return RewriteOutput(
        title=title,
        digest=digest,
        sections=sections,
        raw=raw,
        model=model,
        tokens=tokens,
    )


def deai_polish(spans: list, temperature: float = 0.7) -> tuple[dict[str, str], int]:
    """定点去 AI 味: 只把命中的那几句交给模型改写。

    比整篇重写省 token, 也不会把已经写好的段落改坏。
    返回 (原句 → 新句, 消耗 tokens)。失败返回 ({}, 0), 绝不抛(润色是锦上添花, 不该毁稿)。
    """
    if not spans:
        return {}, 0
    hits = "\n".join(f"- {s.name}(命中「{s.snippet}」)" for s in spans)
    sents = "\n".join(f"{i+1}. {s.sentence}" for i, s in enumerate(spans))
    user = DEAI_POLISH_USER.format(n=len(spans), hits=hits, sentences=sents)
    try:
        raw, _, tokens = call_llm(DEAI_POLISH_SYSTEM, user, temperature=temperature)
        data = _extract_json(raw)
    except Exception:  # noqa: BLE001
        return {}, 0

    mapping: dict[str, str] = {}
    for r in data.get("rewrites", []) or []:
        if not isinstance(r, dict):
            continue
        old, new = str(r.get("原句", "")).strip(), str(r.get("新句", "")).strip()
        if not old or not new or old == new:
            continue
        # 长度差太远多半是模型跑偏(扩写/缩写), 宁可不改
        if len(new) > len(old) * 1.8 or len(new) < len(old) * 0.5:
            continue
        mapping[old] = new
    return mapping, tokens


# 多版出稿时的风格序列(与 prompts.STYLES 对应)
VARIANT_STYLES = ["practical", "hype", "deep"]


def variant_plan(n: int, lead: str = "") -> list[tuple[str, float]]:
    """生成 n 个版本的 (style, temperature) 计划。

    版本差异靠「风格指令 + 温度」双重拉开, 避免三版长得几乎一样。

    lead: 决策引擎按选题类目推荐的风格(如课程类 → practical), 作为**第一版**风格。
    以前 variants>1 时外面传进来的 style 会被完全忽略 —— 决策说了"这类适合
    practical", 结果三版还是固定的 practical/hype/deep 顺序, 建议等于没落地。
    """
    order = list(VARIANT_STYLES)
    if lead in order and order.index(lead) != 0:
        i = order.index(lead)
        order = order[i:] + order[:i]
    plan: list[tuple[str, float]] = []
    for i in range(n):
        style = order[i % len(order)]
        # 同一风格重复时抬高温度制造差异
        temp = 0.75 + 0.12 * (i // len(order))
        plan.append((style, round(min(temp, 1.1), 2)))
    return plan
