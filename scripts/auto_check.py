#!/usr/bin/env python3
"""AI検索の自動定点観測。

環境変数にAPIキーが設定されているエンジンだけを実行し、
結果を data/observations/<日付>-auto.yml に保存する。

対応エンジン（config.yml の engines.auto で有効化するものを指定）:
  - google_ai_mode  : SERPAPI_KEY（Google AIモードの回答本文＋引用元。スクショ不要）
  - gemini          : GEMINI_API_KEY（Google検索グラウンディング＝AIモードの近似）
  - claude          : ANTHROPIC_API_KEY（Claude + web search。引用付き）
  - chatgpt         : OPENAI_API_KEY（ChatGPT + web search。引用付き）
  - perplexity      : PERPLEXITY_API_KEY（引用付きAI回答）
  - serpapi_google  : SERPAPI_KEY（Google AI Overview + オーガニック順位）

使い方:
  python scripts/auto_check.py            # 今日の日付で実行
  python scripts/auto_check.py 2026-07-22 # 日付を指定して実行
"""
from __future__ import annotations

import datetime
import os
import sys
import time

from urllib.parse import urlparse

import requests
import yaml

from lib_common import (
    OBS_DIR,
    is_ask_back,
    list_rank,
    brand_position,
    classify_citations,
    find_brand_mention,
    find_competitors,
    load_config,
)

TIMEOUT = 120


def check_perplexity(query: str, api_key: str) -> dict:
    resp = requests.post(
        "https://api.perplexity.ai/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "sonar",
            "messages": [{"role": "user", "content": query}],
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    text = data["choices"][0]["message"]["content"]
    citations = data.get("citations", []) or [
        r.get("url", "") for r in data.get("search_results", [])
    ]
    return {"text": text, "citations": citations}


GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
# 優先順。キーで利用可能なものを自動選択する
GEMINI_MODEL_CANDIDATES = [
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-1.5-flash",
]
_gemini_models: list[str] | None = None  # キーで利用可能なモデル（優先順）
_gemini_exhausted: set[str] = set()  # クォータ切れ(429)になったモデル


def gemini_model_candidates(api_key: str) -> list[str]:
    """このAPIキーで使えるflash系モデルをListModelsから優先順で列挙する。"""
    global _gemini_models
    if _gemini_models is None:
        resp = requests.get(
            f"{GEMINI_BASE}/models",
            headers={"x-goog-api-key": api_key},
            params={"pageSize": 1000},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        available = {
            m["name"].removeprefix("models/")
            for m in resp.json().get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        }
        preferred = [c for c in GEMINI_MODEL_CANDIDATES if c in available]
        others = sorted(
            m for m in available
            if "flash" in m and m not in preferred
            and not any(x in m for x in ("image", "live", "tts", "audio", "lite"))
        )
        _gemini_models = preferred + others
        print(f"  (Gemini候補モデル: {_gemini_models[:6]})")
    return [m for m in _gemini_models if m not in _gemini_exhausted]


def check_gemini(query: str, api_key: str) -> dict:
    """429(クォータ切れ)のモデルは除外しつつ、使えるモデルで検索グラウンディング付き回答を得る。"""
    candidates = gemini_model_candidates(api_key)
    if not candidates:
        raise RuntimeError("全Geminiモデルがクォータ切れ(429)です。課金設定または翌日の回復を確認してください。")
    last_exc: Exception | None = None
    for model in candidates:
        resp = requests.post(
            f"{GEMINI_BASE}/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": query}]}],
                "tools": [{"google_search": {}}],
            },
            timeout=TIMEOUT,
        )
        if resp.status_code in (404, 429):
            reason = "クォータ切れ" if resp.status_code == 429 else "利用不可"
            print(f"  ({model} は{reason}。次の候補を試します)")
            _gemini_exhausted.add(model)
            last_exc = requests.HTTPError(
                f"{resp.status_code} for {model}", response=resp
            )
            continue
        resp.raise_for_status()
        data = resp.json()
        break
    else:
        raise last_exc or RuntimeError("Gemini呼び出しに失敗しました")
    candidate = data["candidates"][0]
    text = "".join(
        p.get("text", "") for p in candidate.get("content", {}).get("parts", [])
    )
    # 注意: web.uri はGoogleのリダイレクトURLで実ドメインが分からないため、
    # ドメイン名が入る web.title を引用元として記録する
    chunks = candidate.get("groundingMetadata", {}).get("groundingChunks", [])
    citations = [
        c.get("web", {}).get("title") or c.get("web", {}).get("uri", "")
        for c in chunks
    ]
    meta = data.get("usageMetadata", {}) or {}
    queries = candidate.get("groundingMetadata", {}).get("webSearchQueries", []) or []
    usage = {
        "model": model,
        "input_tokens": meta.get("promptTokenCount", 0) or 0,
        "output_tokens": (meta.get("candidatesTokenCount", 0) or 0)
                         + (meta.get("thoughtsTokenCount", 0) or 0),
        "searches": len(queries),
    }
    return {"text": text, "citations": citations, "usage": usage}


def check_serpapi(query: str, api_key: str, own_domains: list[str]) -> dict:
    resp = requests.get(
        "https://serpapi.com/search.json",
        params={
            "engine": "google",
            "q": query,
            "hl": "ja",
            "gl": "jp",
            "api_key": api_key,
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()

    # AI Overview（表示された場合のみ）
    overview = data.get("ai_overview", {})
    text_blocks = overview.get("text_blocks", [])
    text = "\n".join(
        b.get("snippet", "") for b in text_blocks if b.get("snippet")
    )
    citations = [
        r.get("link", "") for r in overview.get("references", []) if r.get("link")
    ]

    # 通常検索での自社順位
    organic_rank = None
    for result in data.get("organic_results", []):
        if any(d in result.get("link", "") for d in own_domains):
            organic_rank = result.get("position")
            break
    return {"text": text, "citations": citations, "organic_rank": organic_rank}


def _domain(url: str) -> str:
    """URLからドメイン名を取り出す（引用元の記録・判定用）。"""
    netloc = urlparse(url).netloc
    return netloc[4:] if netloc.startswith("www.") else netloc


def _flatten_text_blocks(blocks: list) -> list[str]:
    """SerpApiのtext_blocks（listはネストする）から本文を順に取り出す。"""
    out = []
    for block in blocks or []:
        if block.get("snippet"):
            out.append(block["snippet"])
        for key in ("list", "table", "text_blocks"):
            nested = block.get(key)
            if isinstance(nested, list):
                out.extend(_flatten_text_blocks(nested))
    return out


# Claudeの1リクエストの中身。同期実行とバッチで同じものを使う
# （呼び方で回答が変わらないように、組み立てを1か所にまとめる）。
CLAUDE_TOOLS = [{"type": "web_search_20260209", "name": "web_search"}]


def claude_params(query: str, model: str) -> dict:
    return {
        "model": model,
        "max_tokens": 16000,
        # 検索して答えるだけの単純なタスクなので effort 低めでコストを抑える
        "output_config": {"effort": "low"},
        "tools": CLAUDE_TOOLS,
        "messages": [{"role": "user", "content": query}],
    }


# 料金（USD / 100万トークン）。見積もり表示用で、請求額そのものではない。
# 2026-11 時点の公表値。Web検索は1,000回あたり$10で、バッチ割引の対象外。
CLAUDE_PRICES = {
    "claude-opus-5":   (5.00, 25.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5":  (0.10, 0.50),
}
CLAUDE_SEARCH_USD = 0.01


def _add_usage(total: dict, usage) -> None:
    """Anthropic の usage を合算する（pause_turn で複数回に分かれた分も足す）。"""
    if usage is None:
        return
    total["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
    total["output_tokens"] += getattr(usage, "output_tokens", 0) or 0
    total["cache_read_tokens"] += getattr(usage, "cache_read_input_tokens", 0) or 0
    total["cache_write_tokens"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
    stu = getattr(usage, "server_tool_use", None)
    total["searches"] += (getattr(stu, "web_search_requests", 0) or 0) if stu else 0


def claude_cost(usage: dict, model: str, batch: bool) -> float | None:
    price = CLAUDE_PRICES.get(model)
    if not price:
        return None
    pin, pout = price
    tokens = (
        usage["input_tokens"] * pin
        + usage["output_tokens"] * pout
        # キャッシュ読み込みは入力単価の約0.1倍、書き込みは1.25倍
        + usage["cache_read_tokens"] * pin * 0.1
        + usage["cache_write_tokens"] * pin * 1.25
    ) / 1_000_000
    if batch:
        tokens *= 0.5  # バッチはトークン代が半額
    return round(tokens + usage["searches"] * CLAUDE_SEARCH_USD, 4)


def parse_claude(contents: list, usage: dict, model: str, batch: bool) -> dict:
    """Claudeの応答ブロック（複数回分をつないだもの）から回答と引用元を取り出す。"""
    texts, citations = [], []
    for block in contents:
        if block.type == "text":
            texts.append(block.text)
        elif block.type == "web_search_tool_result":
            # エラー時は content がリストではなくエラーオブジェクトになる
            results = block.content
            if isinstance(results, list):
                citations.extend(
                    _domain(r.url) for r in results if getattr(r, "url", None)
                )
    usage = dict(usage, model=model, batch=batch, cost_usd=claude_cost(usage, model, batch))
    return {"text": "\n".join(texts), "citations": citations, "usage": usage}


def _new_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "searches": 0}


def resume_claude(client, params: dict, response, usage: dict, contents: list):
    """pause_turn で止まった応答を、止まったところから続ける。

    Web検索はサーバー側でループしていて、回数の上限に達すると pause_turn で
    いったん返ってくる。そのまま読むと回答が途中で切れるので、応答を
    assistant として足して同じリクエストを送り直す（最大5回）。
    """
    messages = list(params["messages"])
    container = getattr(response, "container", None)
    for _ in range(5):
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
        extra = {"container": container.id} if container else {}
        response = client.messages.create(**dict(params, messages=messages), **extra)
        container = getattr(response, "container", None) or container
        _add_usage(usage, response.usage)
        contents.extend(response.content)
    if response.stop_reason == "pause_turn":
        raise RuntimeError("Claudeの検索が5回再開しても終わりませんでした")
    return response


def check_claude(query: str, api_key: str, model: str = "claude-opus-5") -> dict:
    """Claude（web searchツール有効）の回答と引用元を取得する。

    実際のユーザーがClaudeに質問したときに近い回答を観測する。
    """
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    params = claude_params(query, model)
    response = client.messages.create(**params)
    usage = _new_usage()
    _add_usage(usage, response.usage)
    contents = list(response.content)
    response = resume_claude(client, params, response, usage, contents)
    if response.stop_reason == "refusal":
        raise RuntimeError(f"Claudeが回答を拒否しました: {response.stop_details}")
    return parse_claude(contents, usage, model, batch=False)


def submit_claude_batch(jobs: list[tuple], api_key: str, model: str):
    """Claudeの全リクエストを1つのバッチにして投げる。

    jobs は (custom_id, 質問文) の並び。バッチはトークン代が半額になる代わりに
    結果が非同期で返る（通常1時間以内、最長24時間）。週1回の観測は急がないので、
    他のエンジンを回している間に処理させれば待ち時間も増えない。
    """
    import anthropic
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request

    client = anthropic.Anthropic(api_key=api_key)
    batch = client.messages.batches.create(requests=[
        Request(custom_id=cid, params=MessageCreateParamsNonStreaming(**claude_params(q, model)))
        for cid, q in jobs
    ])
    return client, batch.id


def collect_claude_batch(client, batch_id: str, jobs: list[tuple], model: str,
                         deadline: float) -> tuple[dict, dict]:
    """バッチの完了を待ち、custom_id ごとの結果と失敗理由を返す。

    締め切りまでに終わらなければ、取れた分だけで返す（バッチ自体は消さない。
    結果は29日間残るので、あとから取り直せる）。
    """
    while True:
        batch = client.messages.batches.retrieve(batch_id)
        if batch.processing_status == "ended":
            break
        if time.time() > deadline:
            print(f"  ClaudeのバッチがGitHub Actionsの制限時間内に終わりませんでした: {batch_id}")
            return {}, {cid: "バッチが時間内に終わらなかった" for cid, _ in jobs}
        rc = batch.request_counts
        print(f"  Claudeのバッチ処理中: 完了{rc.succeeded + rc.errored}件 / 処理中{rc.processing}件")
        time.sleep(60)

    queries = dict(jobs)
    results: dict[str, dict] = {}
    failures: dict[str, str] = {}
    for item in client.messages.batches.results(batch_id):
        cid, r = item.custom_id, item.result
        if r.type == "succeeded":
            msg = r.message
            usage = _new_usage()
            _add_usage(usage, msg.usage)
            contents = list(msg.content)
            try:
                if msg.stop_reason == "pause_turn":
                    # バッチ内では続きを頼めないので、ここだけ通常のAPIで再開する
                    params = claude_params(queries[cid], model)
                    msg = resume_claude(client, params, msg, usage, contents)
                if msg.stop_reason == "refusal":
                    raise RuntimeError(f"Claudeが回答を拒否しました: {msg.stop_details}")
            except Exception as exc:  # 1件の失敗で全体を止めない
                failures[cid] = str(exc)
                continue
            results[cid] = parse_claude(contents, usage, model, batch=True)
        elif r.type == "errored":
            failures[cid] = f"{r.error.error.type}: {r.error.error.message}"
        else:  # canceled / expired
            failures[cid] = r.type
    return results, failures


def check_chatgpt(query: str, api_key: str, model: str = "gpt-6.2-sol") -> dict:
    """ChatGPT（web searchツール有効）の回答と引用元を取得する。"""
    from openai import OpenAI

    client = OpenAI(api_key=api_key)
    response = client.responses.create(
        model=model,
        tools=[{"type": "web_search"}],
        input=query,
    )
    citations = []
    searches = 0
    for item in response.output:
        if getattr(item, "type", "") == "web_search_call":
            searches += 1
        for content in getattr(item, "content", None) or []:
            for ann in getattr(content, "annotations", None) or []:
                if getattr(ann, "type", "") == "url_citation" and getattr(ann, "url", None):
                    citations.append(_domain(ann.url))
    u = getattr(response, "usage", None)
    usage = {
        "model": model,
        "input_tokens": getattr(u, "input_tokens", 0) or 0,
        "output_tokens": getattr(u, "output_tokens", 0) or 0,
        "searches": searches,
    }
    return {"text": response.output_text, "citations": citations, "usage": usage}


def _dedupe_lines(text: str) -> str:
    """連続して繰り返される同一行を1つにまとめる。

    AIモードの回答では同じ項目が2度出力されることがあり、そのままだと
    本文が水増しされて「回答の前半に登場したか」の判定がぶれるため。
    """
    out: list[str] = []
    last_content = None  # 直前の空行でない行（間に空行が入る繰り返しも検出するため）
    for line in text.split("\n"):
        if line.strip():
            if line == last_content:
                continue
            last_content = line
        out.append(line)
    return "\n".join(out)


def check_google_ai_mode(query: str, api_key: str) -> dict:
    """Google AIモードの回答をSerpApi経由で取得する（スクリーンショット不要）。

    東京・日本語・デスクトップに固定し、毎週同条件で観測できるようにする。
    """
    resp = requests.get(
        "https://serpapi.com/search.json",
        params={
            "engine": "google_ai_mode",
            "q": query,
            "hl": "ja",
            "gl": "jp",
            "location": "Tokyo, Japan",
            "device": "desktop",
            "no_cache": "true",  # 定点観測なのでキャッシュを使わない
            "api_key": api_key,
        },
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()

    text = data.get("reconstructed_markdown") or "\n".join(
        _flatten_text_blocks(data.get("text_blocks", []))
    )
    text = _dedupe_lines(text)
    citations = [
        _domain(r["link"]) for r in data.get("references", []) if r.get("link")
    ]
    # SerpApiは1回の呼び出しで1検索を消費する（無料枠は月250検索）
    return {"text": text, "citations": citations, "usage": {"searches": 1}}


def query_text_for(query_cfg: dict, engine: str) -> str:
    """そのエンジンに実際に投げる質問文。

    config.yml の各質問に text_by_engine を書くと、そのエンジンだけ
    別の言い方で聞ける。書いていないエンジンは text をそのまま使う。

    同じ意図を別の言い方で聞くため、質問IDは変えない（時系列が切れる）。
    実際に投げた文は観測データの asked に残すので、あとから追える。
    """
    per = query_cfg.get("text_by_engine") or {}
    return per.get(engine) or query_cfg["text"]


def evaluate(
    query_cfg: dict, engine: str, raw: dict, config: dict, trial: int = 1, asked: str | None = None
) -> dict:
    text = raw.get("text", "")
    citations = [c for c in raw.get("citations", []) if c]
    cite_flags = classify_citations(citations, config)
    mentioned = find_brand_mention(text, config)
    position = brand_position(text, config)
    if not mentioned and (cite_flags["own_site_cited"] or cite_flags["related_cited"]):
        position = "cited_only"
    rank, rank_total = list_rank(text, config)
    # 候補を挙げずに条件を聞き返しただけの回答は「言及なし」と分けて記録する。
    # 位置に関係なく判定する: 指名クエリでは質問文のブランド名が回答に残るため、
    # 聞き返しでも「筆頭で紹介(◎)」と誤って数えてしまう。
    if is_ask_back(text, citations):
        position = "no_answer"
        mentioned = False
    entry = {
        "query_id": query_cfg["id"],
        "query": query_cfg["text"],
        # 実際に投げた文。text と違う場合はエンジン別の言い方を使っている
        "asked": asked or query_cfg["text"],
        "engine": engine,
        "trial": trial,
        "rank": rank,
        "rank_total": rank_total,
        "brand_mentioned": mentioned,
        "mention_position": position,
        "mention_text": _brand_excerpt(text, config) if mentioned else "",
        "cited": bool(citations),
        "cited_sources": citations,
        "own_site_cited": cite_flags["own_site_cited"],
        "related_cited": cite_flags["related_cited"],
        "competitors_mentioned": find_competitors(text, config),
        "answer_text": text,
        "notes": "",
    }
    if raw.get("organic_rank") is not None:
        entry["organic_rank"] = raw["organic_rank"]
    # どのエンジンでいくら使ったかを後から集計できるように、使用量を残す
    if raw.get("usage"):
        entry["usage"] = raw["usage"]
    return entry


def _brand_excerpt(text: str, config: dict, width: int = 150) -> str:
    """回答テキスト中のブランド言及箇所の前後を抜粋する。"""
    for alias in config["brand"]["aliases"]:
        idx = text.find(alias)
        if idx >= 0:
            start = max(0, idx - width // 2)
            return text[start : start + width].strip()
    return ""


ENGINE_LABELS = {
    "google_ai_mode": "Google AIモード(SerpApi)",
    "gemini": "Gemini",
    "claude": "Claude",
    "chatgpt": "ChatGPT",
    "perplexity": "Perplexity",
    "serpapi_google": "Google検索(SerpApi)",
}


def failure_reason(message: str) -> str:
    """エラー文から、人が次に何をすればいいか分かる原因名を取り出す。"""
    text = message.lower()
    if "run out of searches" in text:
        return "SerpApiの月間検索枠を使い切り（翌月のリセットで復旧）"
    if "credit balance is too low" in text:
        return "APIの残高不足（クレジットの追加が必要）"
    if "insufficient_quota" in text or "quota" in text:
        return "APIの利用枠超過"
    if "429" in text or "rate limit" in text:
        return "レート制限"
    if "401" in text or "invalid api key" in text or "unauthorized" in text:
        return "APIキーが無効"
    if "404" in text:
        return "モデルまたはエンドポイントが見つからない"
    return "原因不明"


def parse_args(argv: list[str]) -> tuple[str, set[str]]:
    """日付と、観測する質問IDの絞り込みを読む。

    例:
      python scripts/auto_check.py                      # 今日 / 全質問
      python scripts/auto_check.py 2026-11-24           # 日付指定
      python scripts/auto_check.py --queries q1,q23     # 動作確認用に3問だけ
    """
    date = None
    only: set[str] = set()
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--queries":
            i += 1
            if i >= len(argv):
                print("--queries のあとに質問ID（カンマ区切り）が必要です")
                sys.exit(2)
            only = {q.strip() for q in argv[i].split(",") if q.strip()}
        elif arg.startswith("--queries="):
            only = {q.strip() for q in arg.split("=", 1)[1].split(",") if q.strip()}
        elif not arg.startswith("-") and date is None:
            date = arg
        else:
            print(f"不明な引数: {arg}")
            sys.exit(2)
        i += 1
    return date or datetime.date.today().isoformat(), only


START_TIME = time.time()


def print_usage_summary(entries: list[dict]) -> None:
    """エンジンごとの使用量を出す。どこでお金がかかっているかを毎回見えるようにする。"""
    total: dict[str, dict] = {}
    for e in entries:
        u = e.get("usage")
        if not u:
            continue
        t = total.setdefault(e["engine"], {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                            "searches": 0, "cost_usd": 0.0, "priced": True})
        t["calls"] += 1
        t["input_tokens"] += u.get("input_tokens", 0) or 0
        t["output_tokens"] += u.get("output_tokens", 0) or 0
        t["searches"] += u.get("searches", 0) or 0
        if u.get("cost_usd") is None:
            t["priced"] = False
        else:
            t["cost_usd"] += u["cost_usd"]
    if not total:
        return
    print("=== 使用量（この実行）===")
    for engine, t in total.items():
        cost = f"  約${t['cost_usd']:.2f}" if t["priced"] and t["cost_usd"] else ""
        print(f"  {engine:16} {t['calls']:3}回  入力 {t['input_tokens']:>9,}  "
              f"出力 {t['output_tokens']:>7,}  検索 {t['searches']:>4}回{cost}")


def main() -> None:
    date, only_ids = parse_args(sys.argv[1:])

    # 同じ日に二重で走らせない。
    # 1回の観測で 10クエリ×4エンジン のAPIを消費するため、誤って複数回
    # 起動すると検索回数とクレジットを一気に使い切る（2026-10-28に実際に起きた）。
    # 取り直したい場合は AIO_FORCE=1 を付ける。
    if only_ids:
        print(f"動作確認モード: {', '.join(sorted(only_ids))} のみ観測します")
    if (OBS_DIR / f"{date}-auto.yml").exists() and not os.getenv("AIO_FORCE") and not only_ids:
        print(f"{date} の観測データは既にあります。APIを消費しないため終了します。")
        print("取り直す場合は AIO_FORCE=1 を付けて実行してください。")
        return

    config = load_config()
    own_domains = config["brand"].get("own_domains", [])

    # エンジン -> 受け付ける環境変数名（先に見つかったものを使う）
    engine_keys = {
        "google_ai_mode": ["SERPAPI_KEY"],
        "gemini": ["GEMINI_API_KEY"],
        "claude": ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"],
        "chatgpt": ["OPENAI_API_KEY"],
        "perplexity": ["PERPLEXITY_API_KEY"],
        "serpapi_google": ["SERPAPI_KEY"],
    }
    # 使用モデルは config.yml の models で上書きできる（既定値は下記）
    models = config.get("models", {}) or {}
    wanted = config.get("engines", {}).get("auto") or list(engine_keys)
    active = {}
    for engine in wanted:
        env_names = engine_keys.get(engine)
        if not env_names:
            print(f"未知のエンジン '{engine}' をスキップします（config.yml を確認）")
            continue
        key = next((os.environ[n] for n in env_names if os.environ.get(n)), None)
        if key:
            active[engine] = key
        else:
            print(f"{' / '.join(env_names)} が未設定のため {engine} をスキップします")
    if not active:
        print("利用可能なAPIキーがありません。自動観測をスキップします。")
        return

    # 1週あたり同じ質問を何回聞くか。AIの回答は毎回変わるので、
    # 複数回聞いて「n回中何回出たか」で記録する。
    trials_cfg = config.get("trials", {}) or {}
    default_trials = int(trials_cfg.get("default", 1))

    def trials_for(engine: str) -> int:
        return max(1, int(trials_cfg.get(engine, default_trials)))

    queries = config["queries"]
    if only_ids:
        queries = [q for q in queries if q["id"] in only_ids]
        if not queries:
            print(f"指定された質問IDが見つかりません: {', '.join(sorted(only_ids))}")
            sys.exit(2)

    # エンジンごとに質問を絞る（config.yml の engine_queries）。
    # Google AI Mode は SerpApi の検索回数（無料枠 月250回）を消費するため、
    # 複数社を観測すると全問打つと枠を超える。重要な質問だけに絞るのに使う。
    # 指定がないエンジンは全問打つ。
    engine_queries_cfg = config.get("engine_queries", {}) or {}
    all_ids = {q["id"] for q in queries}
    for engine, ids in engine_queries_cfg.items():
        unknown = sorted(set(ids) - {q["id"] for q in config["queries"]})
        if unknown:
            print(f"engine_queries.{engine} に存在しない質問IDがあります: {', '.join(unknown)}")
            sys.exit(2)

    def queries_for(engine: str) -> list[dict]:
        ids = engine_queries_cfg.get(engine)
        if not ids:
            return queries
        wanted_ids = set(ids) & all_ids
        return [q for q in queries if q["id"] in wanted_ids]

    plans = {e: queries_for(e) for e in active}
    planned = sum(trials_for(e) * len(qs) for e, qs in plans.items())
    print(f"質問 {len(queries)}問 × エンジン {len(active)} → 呼び出し {planned} 回")
    for engine, qs in plans.items():
        if len(qs) < len(queries):
            print(f"  {engine}: {len(qs)}問に絞って実行（engine_queries）")

    # 絞り込み実行は動作確認用なので、本番の週次データを上書きしない
    out_path = OBS_DIR / (f"{date}-partial.yml" if only_ids else f"{date}-auto.yml")
    OBS_DIR.mkdir(parents=True, exist_ok=True)

    def save(entries: list[dict]) -> None:
        payload = {
            "date": date,
            "method": "api_auto",
            "source": f"自動観測 ({', '.join(active)})",
            "queries": entries,
        }
        tmp = out_path.with_suffix(".yml.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False, width=100)
        tmp.replace(out_path)  # 書き込み途中で落ちても壊れたファイルを残さない

    entries = []
    reasons: dict[str, set[str]] = {}  # エンジンごとの失敗理由

    # Claudeはバッチで投げる（トークン代が半額）。config.yml の batch.claude で切り替え。
    # 他のエンジンを回している間にAnthropic側で処理されるので、待ち時間は増えない。
    claude_model = models.get("claude", "claude-opus-5")
    # 動作確認用の部分実行（--queries）は早く結果が見たいので、バッチを使わない
    use_batch = (bool((config.get("batch") or {}).get("claude")) and "claude" in active
                 and not only_ids)
    batch_jobs: list[tuple] = []
    batch_meta: dict[str, tuple] = {}
    batch_handle = None
    if use_batch:
        for q in plans["claude"]:
            asked = query_text_for(q, "claude")
            for trial in range(1, trials_for("claude") + 1):
                cid = f"{q['id']}-t{trial}"
                batch_jobs.append((cid, asked))
                batch_meta[cid] = (q, trial, asked)
        if batch_jobs:
            try:
                batch_handle = submit_claude_batch(batch_jobs, active["claude"], claude_model)
                print(f"Claude: {len(batch_jobs)}件をバッチで投入しました（{batch_handle[1]}）")
            except Exception as exc:
                # バッチが使えなければ、従来どおり1件ずつ聞く
                print(f"Claudeのバッチ投入に失敗したため、1件ずつ実行します: {exc}")
                use_batch = False

    for qi, query_cfg in enumerate(queries, start=1):
        print(f"=== {qi}/{len(queries)} {query_cfg['id']} ({time.strftime('%H:%M:%S')})")
        for engine, key in active.items():
            if query_cfg["id"] not in {q["id"] for q in plans[engine]}:
                continue
            if engine == "claude" and use_batch:
                continue  # バッチで投げ済み。結果はループのあとで回収する
            # エンジンごとに聞き方を変える。ChatGPTは短いキーワードだと
            # 候補を挙げずに聞き返すため、文章で聞く必要がある。
            query = query_text_for(query_cfg, engine)
            for trial in range(1, trials_for(engine) + 1):
                suffix = f" (試行 {trial}/{trials_for(engine)})" if trials_for(engine) > 1 else ""
                print(f"[{engine}] {query}{suffix}")
                try:
                    if engine == "google_ai_mode":
                        raw = check_google_ai_mode(query, key)
                    elif engine == "claude":
                        raw = check_claude(query, key, models.get("claude", "claude-opus-5"))
                    elif engine == "chatgpt":
                        raw = check_chatgpt(query, key, models.get("chatgpt", "gpt-6.2-sol"))
                    elif engine == "perplexity":
                        raw = check_perplexity(query, key)
                    elif engine == "gemini":
                        raw = check_gemini(query, key)
                    else:
                        raw = check_serpapi(query, key, own_domains)
                except Exception as exc:  # 個別失敗は記録して続行
                    detail = ""
                    resp = getattr(exc, "response", None)
                    if resp is not None:
                        detail = f" / {resp.text[:300]}"
                    print(f"  -> エラー: {exc}{detail}")
                    reasons.setdefault(engine, set()).add(failure_reason(f"{exc}{detail}"))
                    continue
                entry = evaluate(query_cfg, engine, raw, config, trial=trial, asked=query)
                mark = "言及あり" if entry["brand_mentioned"] else "言及なし"
                rank = f" / {entry['rank']}番目" if entry.get("rank") else ""
                print(f"  -> {mark} ({entry['mention_position']}){rank}")
                entries.append(entry)
                time.sleep(5)  # 無料枠のRPM制限対策

        # 1問終わるごとに保存する。
        # 25問×4エンジンだと2時間近くかかるため、最後にまとめて書く作りだと
        # ジョブを止めたり落ちたりした時点で、それまでのAPI費用が丸ごと無駄になる。
        if entries:
            save(entries)

    if use_batch and batch_handle:
        client, batch_id = batch_handle
        # GitHub Actions のジョブ上限（6時間）に余裕を残して打ち切る
        deadline = START_TIME + float(os.getenv("AIO_BATCH_DEADLINE_SEC", 5 * 3600))
        print(f"=== Claudeのバッチを回収します ({time.strftime('%H:%M:%S')})")
        results, failures = collect_claude_batch(client, batch_id, batch_jobs, claude_model, deadline)
        for cid, (q, trial, asked) in batch_meta.items():
            if cid in results:
                entry = evaluate(q, "claude", results[cid], config, trial=trial, asked=asked)
                mark = "言及あり" if entry["brand_mentioned"] else "言及なし"
                print(f"[claude] {asked} -> {mark} ({entry['mention_position']})")
                entries.append(entry)
            else:
                why = failures.get(cid, "結果なし")
                print(f"[claude] {asked} -> エラー: {why}")
                reasons.setdefault("claude", set()).add(failure_reason(why))
        if entries:
            save(entries)

    print_usage_summary(entries)

    if not entries:
        print("観測結果が1件も取得できませんでした。")
        sys.exit(1)

    # 全滅したエンジンの検出。1エンジンが落ちても他が動くと成功扱いになり、
    # 欠測に何週間も気づけないため、保存はした上で最後に失敗させる。
    got = {e["engine"] for e in entries}
    # 絞り込みで1問も割り当てられなかったエンジンは、落ちたのではなく
    # 最初から実行対象外なので欠測扱いにしない
    dead = [e for e in active if e not in got and plans[e]]

    save(entries)
    print(f"保存しました: {out_path}（{len(entries)}件）")

    if dead and not only_ids:
        # 原因が分かるものは原因を書く。「残高切れ」と「原因不明」では打つ手が違う。
        lines = []
        for engine in dead:
            why = "、".join(sorted(reasons.get(engine, {"原因不明"})))
            lines.append(f"{ENGINE_LABELS.get(engine, engine)}: {why}")
        print(f"::error::全クエリで失敗したエンジンがあります — {' / '.join(lines)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
