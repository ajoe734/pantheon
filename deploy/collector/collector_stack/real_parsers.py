"""Parsers for the markup the real sites actually return (captured 2026-11-10).

Each parser returns ``(records, skipped)``: malformed or incomplete entries are skipped and counted,
never allowed to abort the run.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping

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


_TWSE_DIV_CASH = "(每股配發現金股利)除息"
_TWSE_DIV_COMMON = ("A. 按普通股股東持股比例每千股無償配股", "按股東持股比例每千股認購")
_TWSE_DIV_PREFERRED = ("F. 按特別股股東持股比例每千股無償配股", "G. 按特別股股東持股比例每千股有償認股", "每股認購金額")


def parse_twse_stock_dividend_detail(src: Mapping[str, Any], symbol: str, effective_date: str) -> dict[str, Any]:
    """Read a TWSE TWT49UDetail row by its published labels.

    Two layouts are known: the common-share layout (A. ... and the per-thousand
    subscription) and the preferred-share layout (F./G. and the subscription
    price). Anything else fails closed with the symbol, date and missing label.
    """
    def need(label: str) -> Any:
        if label not in src:
            raise CorporateActionParseError(
                f"TWSE TWT49UDetail {symbol} {effective_date}: missing label {label!r}; unknown detail layout")
        return src[label]

    cash = corporate_action_number(need(_TWSE_DIV_CASH))
    if _TWSE_DIV_COMMON[0] in src:
        shares = str(src[_TWSE_DIV_COMMON[0]])
        out = {"ratio_as_published": shares, "quantity_factor": 1 + corporate_action_number(shares) / 1000,
               "cash_dividend": cash, "rights": bool(corporate_action_number(need(_TWSE_DIV_COMMON[1])))}
        return out
    if _TWSE_DIV_PREFERRED[0] in src:
        shares = str(src[_TWSE_DIV_PREFERRED[0]])
        rights_text = str(need(_TWSE_DIV_PREFERRED[1]))
        price_text = str(need(_TWSE_DIV_PREFERRED[2]))
        return {"ratio_as_published": shares, "quantity_factor": 1 + corporate_action_number(shares) / 1000,
                "cash_dividend": cash, "rights": bool(corporate_action_number(rights_text)),
                "rights_subscription_per_thousand_as_published": rights_text,
                "subscription_price_as_published": price_text}
    raise CorporateActionParseError(
        f"TWSE TWT49UDetail {symbol} {effective_date}: missing label {_TWSE_DIV_COMMON[0]!r} "
        f"or {_TWSE_DIV_PREFERRED[0]!r}; unknown detail layout")


def _payload_confirms_no_data(payload: Mapping[str, Any]) -> bool:
    """True when an exchange page positively says there is no data for the date (holiday / closure)."""
    stat = str(payload.get("stat") or "")
    if "沒有符合條件" in stat or "no data" in stat.lower():
        return True
    if stat.lower() != "ok":
        return False
    tables = payload.get("tables")
    if isinstance(tables, list):
        return not any(isinstance(t, Mapping) and t.get("data") for t in tables)
    return not payload.get("data")


class TpexInstitutionalParseError(ValueError):
    """The TPEx daily three-institution page is not the known official page for the date."""


# The JSON page repeats the same three headers for every investor group, so a column is known only by
# its position. Group order as printed in the page's own CSV and HTML headers (read 2026-12-22).
TPEX_INSTITUTIONAL_GROUPS = (
    "外資及陸資(不含外資自營商)", "外資自營商", "外資及陸資", "投信", "自營商(自行買賣)", "自營商(避險)", "自營商",
)
TPEX_INSTITUTIONAL_FIELDS = (
    ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * len(TPEX_INSTITUTIONAL_GROUPS) + ["三大法人買賣超股數合計"]
)
_TPEX_SHARES = re.compile(r"-?(?:\d{1,3}(?:,\d{3})+|\d+)")


def tpex_institutional_table(payload: Any) -> tuple[list[str], list[list[str]]]:
    """Return ``(dates printed on the page, rows)`` after checking the exact official layout.

    An official empty page gives no rows. Any other shape raises, including the older 17-column layout (seen for 2017-06-01).
    """
    def fail(reason: str) -> TpexInstitutionalParseError:
        return TpexInstitutionalParseError(f"TPEx institutional page: {reason}")

    if not isinstance(payload, Mapping) or str(payload.get("stat") or "").lower() != "ok":
        raise fail("stat is not ok")
    tables = payload.get("tables")
    if not isinstance(tables, list) or not all(isinstance(t, Mapping) for t in tables):
        raise fail("missing tables")
    tables = [t for t in tables if t]  # the official page carries one trailing empty object
    if len(tables) != 1:
        raise fail(f"expected one table, got {len(tables)}")
    table = tables[0]
    if table.get("fields") != TPEX_INSTITUTIONAL_FIELDS:
        raise fail("column headers changed")
    dates, rows = [payload.get("date"), table.get("date")], table.get("data")
    if not all(isinstance(d, str) and d for d in dates):
        raise fail("missing page date")
    if not isinstance(rows, list) or table.get("totalCount") != len(rows):
        raise fail("row count differs from totalCount")
    if not rows and not _payload_confirms_no_data(payload):
        raise fail("empty page without an official no-data answer")
    seen: set[str] = set()
    for row in rows:
        if (not isinstance(row, list) or len(row) != len(TPEX_INSTITUTIONAL_FIELDS)
                or not all(isinstance(c, str) for c in row)):
            raise fail("row shape changed")
        symbol = row[0].strip()
        if not re.fullmatch(r"[0-9A-Za-z]{4,6}", symbol) or symbol in seen:
            raise fail(f"invalid or repeated symbol {row[0]!r}")
        seen.add(symbol)
        if not all(_TPEX_SHARES.fullmatch(c.strip()) for c in row[2:]):
            raise fail(f"{symbol} has a missing or non-integer share count")
        v = [int(c.replace(",", "")) for c in row[2:]]
        nets = v[2:21:3]
        # With identical headers, only the page's own sums reveal moved columns. The page note states
        # that foreign-dealer shares are excluded from the three-institution total.
        if (any(v[i] - v[i + 1] != v[i + 2] for i in range(0, 21, 3)) or nets[0] + nets[1] != nets[2]
                or nets[4] + nets[5] != nets[6] or nets[0] + nets[3] + nets[6] != v[21]):
            raise fail(f"{symbol} columns do not add up")
    return dates, rows


def corporate_action_table(payload: dict, venue: str) -> tuple[list[str], list[list]]:
    # Reuse the exchange no-data rule, restricted to the exact recorded TWSE
    # answer. Its stat-only shape is distinct from an ordinary empty table.
    explicit_empty = (venue == "TWSE" and _payload_confirms_no_data(payload)
                      and payload.get("stat") == "很抱歉，沒有符合條件的資料!")
    if explicit_empty and set(payload) == {"stat"}:
        return [], []
    if str(payload.get("stat", "")).lower() != "ok" and not explicit_empty:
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
    if explicit_empty and (rows or "tables" in payload or "aaData" in payload):
        raise CorporateActionParseError("contradictory TWSE no-data report")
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
    if not fields and not rows:
        return []  # validated stat-only TWSE response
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


def parse_twse_etf_split_announcement(
    page: str,
    symbol: str,
    *,
    notice_url: str | None = None,
) -> dict:
    """Official ETF e添富 archived issuer notice, never a NAV-only announcement.

    Derives quantity_factor, halt window, resume date, and action_type strictly
    from published text for both split and reverse-split wording; fails closed
    when any required field is absent, malformed, or internally contradictory.
    """
    import html
    from urllib.parse import parse_qs, urlsplit

    article = re.search(r"<article[^>]*>(.*?)</article>", page, re.S | re.I)
    if not article:
        raise CorporateActionParseError("ETF announcement has no article")
    text = re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]*>", "", article[1])))
    if "每受益權單位參考價" not in text:
        raise CorporateActionParseError("not a split-reference-price announcement for this fund")

    declared_codes = re.findall(r"證券代[碼號][:：]?([0-9A-Za-z]{4,6})", text)
    if declared_codes and any(code != symbol for code in declared_codes):
        raise CorporateActionParseError("not a split-reference-price announcement for this fund")
    url_fund: str | None = None
    if notice_url is not None:
        parsed_url = urlsplit(notice_url)
        url_fund = (parse_qs(parsed_url.query).get("fund") or [""])[0].strip()
        if parsed_url.netloc and parsed_url.netloc.lower() != "www.twse.com.tw":
            raise CorporateActionParseError("ETF notice URL is not on official TWSE host")
        if "/ETFortune/announcement" not in parsed_url.path or url_fund != symbol:
            raise CorporateActionParseError("ETF notice URL does not match symbol")
    if symbol not in text and url_fund != symbol:
        raise CorporateActionParseError("not a split-reference-price announcement for this fund")

    kind_match = re.search(r"辦理受益憑證[:：](反?分割)", text)
    if not kind_match:
        raise CorporateActionParseError("ETF reference notice lacks published split/reverse-split type")
    action_type = "reverse_split" if kind_match[1] == "反分割" else "split"

    ratio = re.search(
        r"(反?分割)比率[（(](反?分割)後受益權單位數[/／](反?分割)前受益權單位數[）)][:：為]([\d,.]+)",
        text,
    )
    halt = re.search(
        r"受益憑證停止交易期間[:：](?:民國)?(\d+年\d+月\d+日)至(?:民國)?(\d+年\d+月\d+日)",
        text,
    )
    resume_matches = re.findall(
        r"新受益憑證上市(?:[（(]櫃[）)])?買賣日期?[:：](?:民國)?(\d+年\d+月\d+日|\d{2,4}/\d{2}/\d{2})",
        text,
    )
    if not (ratio and halt and resume_matches):
        raise CorporateActionParseError("ETF reference notice lacks published ratio/halt/resume")

    expected_word = "反分割" if action_type == "reverse_split" else "分割"
    if any(word != expected_word for word in (ratio[1], ratio[2], ratio[3])):
        raise CorporateActionParseError("ETF reference notice ratio wording conflicts with action_type")

    quantity_factor = corporate_action_number(ratio[4])
    if quantity_factor is None or quantity_factor <= 0:
        raise CorporateActionParseError("ETF reference notice has non-positive ratio")
    if (action_type == "reverse_split" and quantity_factor >= 1) or (action_type == "split" and quantity_factor <= 1):
        raise CorporateActionParseError("ETF reference notice ratio direction conflicts with action_type")

    unit_ratio = re.search(
        r"(反?分割)後受益權單位數[:：](反?分割)前受益權單位數[=＝](\d+)[:：](\d+)",
        text,
    )
    if unit_ratio:
        if unit_ratio[1] != expected_word or unit_ratio[2] != expected_word:
            raise CorporateActionParseError("ETF reference notice unit-ratio wording conflicts with action_type")
        after_units, before_units = int(unit_ratio[3]), int(unit_ratio[4])
        if after_units <= 0 or before_units <= 0:
            raise CorporateActionParseError("ETF reference notice has invalid unit ratio")
        if abs((after_units / before_units) - quantity_factor) > 1e-6:
            raise CorporateActionParseError("ETF reference notice unit ratio conflicts with published decimal ratio")

    halt_start = corporate_action_date(halt[1])
    halt_end = corporate_action_date(halt[2])
    resume_dates = {corporate_action_date(match) for match in resume_matches}
    if len(resume_dates) != 1:
        raise CorporateActionParseError("ETF reference notice contains conflicting resume dates")
    resume_date = next(iter(resume_dates))
    if not halt_start <= halt_end < resume_date:
        raise CorporateActionParseError("ETF reference notice has inconsistent halt/resume dates")

    return {
        "ratio_as_published": ratio[4],
        "quantity_factor": quantity_factor,
        "halt_start": halt_start,
        "halt_end_inclusive": halt_end,
        "resume_date": resume_date,
        "action_type": action_type,
    }


def parse_twse_par_announcement_ids(payload: dict, symbol: str) -> list[dict[str, str]]:
    """Extract par-value official letter IDs from TWSE公文公告 search JSON."""
    fields, rows = corporate_action_table(payload, "TWSE")
    if not fields and not rows:
        return []  # validated stat-only TWSE response; unresolved par rows still fail
    if "total" in payload and payload["total"] != len(rows):
        raise CorporateActionParseError("truncated TWSE announcement search result")
    required = ("發文日期", "發文字號", "主旨", "id")
    if not all(k in fields for k in required):
        raise CorporateActionParseError("changed TWSE announcement search columns")
    sym_re = re.compile(rf"(?:代號[:：]\s*|(?<![0-9A-Za-z])){re.escape(symbol)}(?![0-9A-Za-z])")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in rows:
        src = dict(zip(fields, raw))
        subject = str(src["主旨"]).strip()
        detail_id = str(src["id"]).strip()
        if not sym_re.search(subject):
            continue
        if not ("面額變更" in subject or "變更股票面額" in subject):
            continue
        if not re.fullmatch(r"[0-9A-Za-z]{8,64}", detail_id):
            raise CorporateActionParseError(f"invalid TWSE announcement detail id: {detail_id!r}")
        if detail_id in seen:
            continue
        seen.add(detail_id)
        out.append({
            "id": detail_id,
            "notice_date": corporate_action_date(str(src["發文日期"])),
            "notice_no": str(src["發文字號"]).strip(),
            "subject": subject,
        })
    return out


def parse_twse_par_value_announcement(payload: dict, symbol: str) -> dict[str, Any]:
    """Parse official TWSE公文公告 par-value letter for face values and market stop.

    Derives quantity_factor strictly from disclosed old/new face values and
    extracts the explicit market trading suspension clause only; never
    substitutes shareholder-register closure dates or rounded price ratios.
    """
    from decimal import Decimal

    fields, rows = corporate_action_table(payload, "TWSE")
    required = ("發文日期", "發文字號", "主旨", "公告事項")
    if len(rows) != 1 or not all(k in fields for k in required):
        raise CorporateActionParseError("invalid TWSE par-value announcement detail shape")
    src = dict(zip(fields, rows[0]))
    subject = str(src["主旨"]).strip()
    body = str(src["公告事項"]).strip()
    combined = f"{subject}\n{body}"
    if not re.search(rf"(?:公司)?代號[:：]\s*{re.escape(symbol)}(?![0-9A-Za-z])", combined):
        raise CorporateActionParseError(f"TWSE announcement detail does not match symbol {symbol}")
    if "面額" not in combined:
        raise CorporateActionParseError("TWSE announcement detail is not a par-value change letter")

    face_patterns = (
        r"(?:股票面額|變更股票面額[（(]?)由每股(?:新[臺台]幣)?(\d+(?:\.\d+)?)元變更為(?:每股)?(?:新[臺台]幣)?(\d+(?:\.\d+)?)元",
        r"變更前股票每股面額(?:新[臺台]幣)?(\d+(?:\.\d+)?)元[^。\n]*?變更後股票面額為每股(?:新[臺台]幣)?(\d+(?:\.\d+)?)元",
    )
    face_pairs: list[tuple[Decimal, Decimal, str, str]] = []
    for pat in face_patterns:
        for m in re.finditer(pat, combined):
            old_s, new_s = m.group(1), m.group(2)
            face_pairs.append((Decimal(old_s), Decimal(new_s), old_s, new_s))
    if not face_pairs:
        raise CorporateActionParseError("TWSE par-value letter lacks explicit old/new face values")
    old_par, new_par, old_s, new_s = face_pairs[0]
    if any((o, n) != (old_par, new_par) for o, n, _, _ in face_pairs):
        raise CorporateActionParseError("TWSE par-value letter contains conflicting face values")
    if old_par <= 0 or new_par <= 0 or old_par == new_par:
        raise CorporateActionParseError("TWSE par-value letter has invalid face values")

    # Match explicit market trading halt ONLY; never substitute 停止股東名簿記載變更.
    halt = (
        re.search(r"停止股票市場買賣日期[:：]\s*(?:民國)?(\d+年\d+月\d+日)起至(?:民國)?(\d+年\d+月\d+日)止", body)
        or re.search(r"自(?:民國)?(\d+年\d+月\d+日)起至(?:民國)?(\d+年\d+月\d+日)止[，,]?\s*停止該股票市場買賣交易", body)
    )
    if not halt:
        raise CorporateActionParseError("TWSE par-value letter lacks explicit market trading suspension clause")
    halt_start = corporate_action_date(halt.group(1))
    halt_end = corporate_action_date(halt.group(2))
    if halt_start > halt_end:
        raise CorporateActionParseError("TWSE par-value letter has inverted market halt range")

    resume = re.search(r"上市開始買賣[，,]?(?:暨|日期及)舊股票終止上市日期[:：]\s*(?:民國)?(\d+年\d+月\d+日)", body)
    if not resume:
        raise CorporateActionParseError("TWSE par-value letter lacks resumption listing date")
    resume_date = corporate_action_date(resume.group(1))
    if not halt_end < resume_date:
        raise CorporateActionParseError("TWSE par-value letter resumption date must follow market halt")

    return {
        "old_par_value": float(old_par),
        "new_par_value": float(new_par),
        "ratio_as_published": f"{old_s}->{new_s}",
        "quantity_factor": float(old_par / new_par),
        "halt_start": halt_start,
        "halt_end_inclusive": halt_end,
        "resume_date": resume_date,
        "official_notice_no": str(src["發文字號"]).strip(),
        "official_notice_date": corporate_action_date(str(src["發文日期"])),
    }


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
