"""Parsers for the markup the real sites actually return (captured 2026-11-10).

Each parser returns ``(records, skipped)``: malformed or incomplete entries are skipped and counted,
never allowed to abort the run.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

_TAG = re.compile(r"<[^>]+>")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub(" ", fragment))).strip()


# ---------------------------------------------------------------- PTT
_PTT_ENTRY = re.compile(r'<div class="r-ent">(.*?)(?=<div class="r-ent">|<div class="r-list-sep">|$)', re.S)
_PTT_HREF = re.compile(r'<div class="title">\s*<a href="([^"]+)">(.*?)</a>', re.S)
_PTT_AUTHOR = re.compile(r'<div class="author">([^<]*)</div>')
_PTT_PUSH = re.compile(r'<div class="nrec">(?:<span[^>]*>([^<]*)</span>)?</div>')
_PTT_DATE = re.compile(r'<div class="date">\s*([^<]*?)\s*</div>')


def parse_ptt_index(page: str) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    skipped = 0
    seen_ids: set[str] = set()
    for match in _PTT_ENTRY.finditer(page):
        block = match.group(1)
        href = _PTT_HREF.search(block)
        author = _PTT_AUTHOR.search(block)
        author_id = author.group(1).strip() if author else ""
        if not href or not author_id or author_id == "-":
            skipped += 1  # deleted post or missing author
            continue
        article_id = href.group(1).rsplit("/", 1)[-1].removesuffix(".html")
        if article_id in seen_ids:
            continue  # the real index lists pinned posts twice; keep the first occurrence
        seen_ids.add(article_id)
        push_raw = (_PTT_PUSH.search(block) or [None, ""])[1] or ""
        push = int(push_raw) if push_raw.isdigit() else (100 if push_raw == "爆" else 0)
        date = _PTT_DATE.search(block)
        records.append(
            {
                "article_id": article_id,
                "href": href.group(1),
                "title": _text(href.group(2)),
                "author": author_id,
                "push_count": push,
                "date": date.group(1) if date else "",
            }
        )
    return records, skipped


# Official capital-event reports. These parsers are independent of networking
# so the collector host does not import any product service.
class CorporateActionParseError(ValueError):
    """Changed or incomplete official report; never silently invent an action."""


def corporate_action_date(value: str) -> str:
    from datetime import date
    parts = re.findall(r"\d+", str(value))
    if len(parts) == 1 and len(parts[0]) in (7, 8):
        raw = parts[0]
        parts = [raw[:-4], raw[-4:-2], raw[-2:]]
    if len(parts) != 3:
        raise CorporateActionParseError(f"invalid official date: {value!r}")
    year, month, day = map(int, parts)
    return date(year + (1911 if year < 1911 else 0), month, day).isoformat()


def corporate_action_number(value: str | float | int | None) -> float | None:
    import math
    text = str(value if value is not None else "").replace(",", "").strip()
    if text in {"", "-", "--", "---", "NA", "N/A"}:
        return None
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(?:股|元(?:[/／]股)?)?", text)
    if not match or not math.isfinite(float(match[1])):
        raise CorporateActionParseError(f"invalid official number: {value!r}")
    return float(match[1])


def corporate_action_table(payload: dict, venue: str) -> tuple[list[str], list[list]]:
    if str(payload.get("stat", "")).lower() != "ok":
        raise CorporateActionParseError(f"{venue} report is not stat=OK")
    table = payload
    if venue == "TPEx":
        tables = payload.get("tables")
        if not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict):
            raise CorporateActionParseError("TPEx expected exactly one report table")
        table = tables[0]
    fields, rows = table.get("fields"), table.get("data")
    if (not isinstance(fields, list) or not fields or not all(isinstance(f, str) for f in fields)
            or len(set(fields)) != len(fields) or not isinstance(rows, list)
            or any(not isinstance(r, list) or len(r) != len(fields) for r in rows)):
        raise CorporateActionParseError("changed official report shape")
    if "totalCount" in table and table["totalCount"] != len(rows):
        raise CorporateActionParseError("truncated official report")
    return fields, rows


def corporate_action_detail_html(value: str) -> dict[str, str]:
    import html
    pairs = re.findall(r"<tr[^>]*>\s*<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>\s*</tr>", value, re.S | re.I)
    return {re.sub(r"[\s:：]+", "", html.unescape(re.sub(r"<[^>]*>", "", k))):
            html.unescape(re.sub(r"<[^>]*>", "", v)).strip() for k, v in pairs}


def parse_corporate_action_report(payload: dict, *, venue: str, report: str) -> list[dict]:
    """Reference tables only; quantity ratios require explicit official details.

    A rounded reference-price quotient is never used to infer new share counts.
    Missing source details stay null and adjustment_eligible stays false.
    """
    fields, rows = corporate_action_table(payload, venue)
    symbol_key = next((k for k in ("股票代號", "ETF代號", "證券代號", "代號") if k in fields), None)
    name_key = next((k for k in ("股票名稱", "證券名稱", "名稱") if k in fields), None)
    effective_key = ("資料日期" if venue == "TWSE" else "除權息日期") if report == "dividend" else "恢復買賣日期"
    previous_key = next((k for k in ("除權息前收盤價", "停止買賣前收盤價格", "最後交易日之收盤價格") if k in fields), None)
    reference_key = next((k for k in ("除權息參考價", "恢復買賣參考價", "恢復買賣開始參考價", "減資恢復買賣開始日參考價格") if k in fields), None)
    if not all((symbol_key, name_key, previous_key, reference_key)) or effective_key not in fields:
        raise CorporateActionParseError(f"{venue} {report}: changed column names")
    out = []
    for raw in rows:
        src = dict(zip(fields, raw))
        kind = {"par": "par_value_change", "reduction": "capital_reduction", "etf_reverse": "reverse_split", "etf_split": "split"}.get(report)
        if report == "etf":
            kind = {"分割": "split", "反分割": "reverse_split", "": "unclassified"}.get(str(src.get("分割(反分割)", "")).strip())
        if report == "dividend":
            flag = str(src.get("權/息", "")).replace("除", "")
            if flag not in {"息", "權", "權息"}:
                raise CorporateActionParseError("unknown ex-right/dividend classification")
            kind = "cash_dividend" if flag == "息" else "stock_dividend"
        if kind is None:
            raise CorporateActionParseError("unrecognized capital-event type")
        detail = corporate_action_detail_html(str(src.get("詳細資料", "")))
        halt = detail.get("停止買賣日期")
        # TWSE result links carry the final pre-halt session, NOT the first halt
        # session; do not infer the next day (weekends/holidays are possible).
        ratio = (detail.get("變更股票面額換股率") or detail.get("ETF分割率")
                 or detail.get("分割比率") or detail.get("反分割比率"))
        shares = detail.get("每壹仟股換發新股票")
        cash = detail.get("原股每股配發現金股利")
        if report == "dividend":
            cash = src.get("現金股利") if venue == "TPEx" else (src.get("權值+息值") if kind == "cash_dividend" else None)
            if venue == "TPEx" and corporate_action_number(src.get("每仟股無償配股")):
                shares = src["每仟股無償配股"]
        quantity = corporate_action_number(ratio) if ratio else None
        if shares:
            quantity = corporate_action_number(shares) / 1000 + (1 if report == "dividend" else 0)
        if report == "dividend" and venue == "TPEx" and corporate_action_number(src.get("按持股比例仟股認購")):
            kind = "rights_issue"
        row = {"dataset": "tw_corporate_action", "venue": venue,
               "symbol": str(src[symbol_key]).strip(), "security_name": str(src[name_key]).strip(),
               "action_type": kind, "effective_date": corporate_action_date(str(src[effective_key])),
               "halt_start": corporate_action_date(halt) if halt else None,
               "resume_date": corporate_action_date(str(src[effective_key])) if report != "dividend" else None,
               "previous_close": corporate_action_number(src[previous_key]),
               "reference_price": corporate_action_number(src[reference_key]),
               "ratio_as_published": ratio or shares, "quantity_factor": quantity,
               "cash_dividend": corporate_action_number(cash) if cash else None,
               "capital_return": corporate_action_number(detail.get("每股退還股款")),
               "raw_fields": src, "price_factor": None, "adjustment_eligible": False}
        finalize_corporate_action(row)
        out.append(row)
    return out


def finalize_corporate_action(row: dict) -> None:
    """Cash dividends are preserved but excluded from the price adjustment.

    A combined stock dividend neutralizes its cash leg using the published
    quantity factor. Rights subscriptions require separate consumer authority.
    """
    kind, previous, reference = row["action_type"], row.get("previous_close"), row.get("reference_price")
    quantity = row.get("quantity_factor")
    if kind == "cash_dividend":
        row.update(price_factor=1.0, quantity_factor=1.0, adjustment_eligible=False)
        return
    if previous and reference and previous > 0 and reference > 0:
        cash = row.get("cash_dividend") or 0
        if not cash or quantity:
            row["price_factor"] = (reference + (cash / quantity if cash else 0)) / previous
    row["adjustment_eligible"] = bool(kind not in {"unclassified", "rights_issue"}
                                       and row.get("price_factor") and quantity and quantity > 0)


def parse_twse_etf_split_announcement(page: str, symbol: str) -> dict:
    """Official ETF e添富 archived issuer notice, never a NAV-only announcement."""
    import html
    article = re.search(r"<article[^>]*>(.*?)</article>", page, re.S | re.I)
    if not article:
        raise CorporateActionParseError("ETF announcement has no article")
    text = re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]*>", "", article[1])))
    if symbol not in text or "每受益權單位參考價" not in text:
        raise CorporateActionParseError("not a split-reference-price announcement for this fund")
    ratio = re.search(r"分割比率[（(]分割後受益權單位數/分割前受益權單位數[）)][:：]([\d,.]+)", text)
    halt = re.search(r"受益憑證停止交易期間[:：](\d+年\d+月\d+日)至(\d+年\d+月\d+日)", text)
    resume = re.search(r"新受益憑證上市[（(]櫃[）)]買賣日[:：](\d+年\d+月\d+日)", text)
    if not all((ratio, halt, resume)):
        raise CorporateActionParseError("ETF reference notice lacks published ratio/halt/resume")
    return {"ratio_as_published": ratio[1], "quantity_factor": corporate_action_number(ratio[1]),
            "halt_start": corporate_action_date(halt[1]), "halt_end_inclusive": corporate_action_date(halt[2]),
            "resume_date": corporate_action_date(resume[1]),
            "action_type": "reverse_split" if "辦理受益憑證：反分割" in text else "split"}


# ---------------------------------------------------------------- Threads
_THREADS_POST = re.compile(r'href="/@([A-Za-z0-9._]+)/post/([A-Za-z0-9_-]+)"[^>]*>\s*<time[^>]*datetime="([^"]+)"')
_THREADS_TEXT = re.compile(r'<div lang="[^"]*"[^>]*>(.*?)</div></div>', re.S)


def parse_threads_search(page: str) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    skipped = 0
    matches = list(_THREADS_POST.finditer(page))
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(page)
        seg = page[m.end() : end]
        tm = _THREADS_TEXT.search(seg)
        body = _text(tm.group(1)) if tm else ""
        if not body:
            skipped += 1
            continue
        records.append(
            {"post_id": m.group(2), "handle": m.group(1), "published_at": m.group(3), "text": body}
        )
    return records, skipped


# ---------------------------------------------------------------- Instagram
_IG_MARKER = '"xig_logged_out_popular_search_media_info":'


def parse_instagram_tag(page: str) -> tuple[list[dict[str, Any]], int]:
    start = page.find(_IG_MARKER)
    if start < 0:
        return [], 0
    try:
        blob, _ = json.JSONDecoder().raw_decode(page[start + len(_IG_MARKER) :])
    except ValueError:
        return [], 1
    records: list[dict[str, Any]] = []
    skipped = 0
    for edge in blob.get("edges") or []:
        node = (edge or {}).get("node") or {}
        code = node.get("code")
        username = (node.get("user") or {}).get("username")
        caption = (node.get("caption") or {}).get("text")
        if not (code and username and caption):
            skipped += 1
            continue
        records.append(
            {
                "post_id": str(code),
                "handle": str(username),
                "text": str(caption),
                "play_count": int(node.get("play_count") or 0),
            }
        )
    return records, skipped


# ---------------------------------------------------------------- CMoney
_CM_ARTICLE = re.compile(r'<article[^>]*\bid="art(\d+)"[^>]*class="articleContent"[^>]*>(.*?)(?=<article[^>]*\bid="art|$)', re.S)
_CM_USER = re.compile(r'href="/forum/user/(\d+)"[^>]*normal__text[^>]*>\s*<span[^>]*>(.*?)</span>', re.S)
_CM_LINE = re.compile(r'class="textRule__line"[^>]*><span[^>]*>(.*?)</span>', re.S)
_CM_STANCE = re.compile(r"stockTagLabel__stance--(bull|bear)")


def parse_cmoney_forum(page: str) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    skipped = 0
    for m in _CM_ARTICLE.finditer(page):
        art_id, block = m.group(1), m.group(2)
        user = _CM_USER.search(block)
        lines = [_text(x) for x in _CM_LINE.findall(block)]
        body = "\n".join(x for x in lines if x)
        if not user or not body:
            skipped += 1
            continue
        stance = _CM_STANCE.search(block)
        records.append(
            {
                "article_id": art_id,
                "member_id": user.group(1),
                "display_name": _text(user.group(2)),
                "text": body,
                "sentiment": {"bull": "bullish", "bear": "bearish"}.get(stance.group(1), "neutral") if stance else "neutral",
            }
        )
    return records, skipped
