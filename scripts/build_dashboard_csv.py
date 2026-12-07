"""ダッシュボードに読ませるCSVを観測データから作り直す。

    python scripts/build_dashboard_csv.py                  # ARIGATO Living
    AIO_CLIENT=aimy python scripts/build_dashboard_csv.py   # AiMY

出力先は <レポートディレクトリ>/dashboard/ の4ファイル。
ダッシュボードはこれをアップロードして読んでいるので、
観測が増えた週はこのスクリプトを回してから差し替える。

  weekly.csv         質問×エンジン×週の出現率
  citations.csv      引用元ドメインの集計
  note_citations.csv noteが引用された質問数
  note_articles.csv  noteの公開記事
"""
from __future__ import annotations

import csv
from collections import defaultdict

import yaml

from lib_common import (
    NOTE_ARTICLES_PATH,
    REPORTS_DIR,
    load_config,
    load_observations,
)

POSITION_RANK = {"no_answer": -1, "none": 0, "cited_only": 1, "listed": 2, "featured": 3}


def domain_of(url: str) -> str:
    """引用元の文字列からドメインだけを取り出す。

    エンジンによって記録の形が違う。URLで来るもの、ドメインだけのもの、
    ドメインのうしろにページタイトルが付くものがある。
    集計のキーにするので、ドメインに揃える。
    """
    s = (url or "").strip()
    if not s:
        return ""
    for sep in ("（", "("):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].split("?", 1)[0]
    return s[4:] if s.startswith("www.") else s


def classify(domain: str, config: dict) -> str:
    brand = config["brand"]
    if any(d in domain for d in brand.get("own_domains", [])):
        return "自社"
    if any(d in domain for d in brand.get("related_domains", [])):
        return "関連メディア"
    for comp in config.get("competitors", []):
        if any(d in domain for d in comp.get("domains", [])):
            return "競合"
    return "その他"


def main() -> None:
    config = load_config()
    observations = load_observations()
    if not observations:
        raise SystemExit("観測データがありません")

    queries = {q["id"]: q for q in config["queries"]}
    out_dir = REPORTS_DIR / "dashboard"
    out_dir.mkdir(parents=True, exist_ok=True)

    weekly: list[list] = []
    citations: dict[tuple, int] = defaultdict(int)
    note_rows: list[list] = []

    for obs in observations:
        date = str(obs["date"])

        # 質問×エンジンごとに試行をまとめる
        grouped: dict[tuple, list[dict]] = defaultdict(list)
        for entry in obs["queries"]:
            grouped[(entry["query_id"], entry["engine"])].append(entry)

        for (qid, engine), items in grouped.items():
            q = queries.get(qid, {})
            best = max(items, key=lambda e: POSITION_RANK.get(e.get("mention_position"), 0))
            hits = sum(1 for e in items if e.get("brand_mentioned"))
            ranks = [e["rank"] for e in items if e.get("rank")]
            weekly.append([
                date, qid, q.get("text", ""), q.get("intent", ""), engine,
                len(items), hits, round(hits / len(items), 3),
                best.get("mention_position", "none"),
                round(sum(ranks) / len(ranks), 1) if ranks else "",
            ])

        # 引用元ドメイン。1つの質問で同じドメインが何度出ても1と数える。
        # 指名クエリとそれ以外は引用元の顔ぶれが大きく違うので分けて集計する
        # （指名では自社サイトが読まれるが、カテゴリでは比較サイトしか読まれない）。
        seen: set[tuple] = set()
        for entry in obs["queries"]:
            intent = queries.get(entry["query_id"], {}).get("intent", "")
            scope = "指名" if "指名" in intent else "ブランド名なし"
            for url in entry.get("cited_sources") or []:
                d = domain_of(url)
                if not d:
                    continue
                key = (date, entry["engine"], d, entry["query_id"])
                if key in seen:
                    continue
                seen.add(key)
                citations[(date, entry["engine"], d, scope)] += 1

        # noteが引用された質問の数。分母は聞き返しを除いた観測できた質問
        per_engine_total: dict[str, set] = defaultdict(set)
        per_engine_note: dict[str, set] = defaultdict(set)
        for entry in obs["queries"]:
            if (entry.get("mention_position") or "none") == "no_answer":
                continue
            per_engine_total[entry["engine"]].add(entry["query_id"])
            if any("note.com" in str(s) for s in entry.get("cited_sources") or []):
                per_engine_note[entry["engine"]].add(entry["query_id"])
        for engine, total in sorted(per_engine_total.items()):
            note_rows.append([date, engine, len(per_engine_note[engine]), len(total)])

    def write(name: str, header: list[str], rows: list[list]) -> None:
        path = out_dir / name
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        print(f"  {path}  {len(rows)}行")

    weekly.sort(key=lambda r: (r[0], r[4], r[1]))
    write("weekly.csv",
          ["date", "query_id", "query_text", "intent", "engine",
           "trials", "hits", "hit_rate", "best_position", "mean_rank"],
          weekly)

    write("citations.csv",
          ["date", "engine", "domain", "domain_class", "query_scope", "query_count"],
          [[d, e, dom, classify(dom, config), scope, n]
           for (d, e, dom, scope), n in sorted(citations.items())])

    write("note_citations.csv",
          ["date", "engine", "queries_cited", "queries_observed"],
          note_rows)

    articles: list[list] = []
    if NOTE_ARTICLES_PATH.exists():
        with open(NOTE_ARTICLES_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        for a in data.get("articles", []):
            when = a.get("published_at") or a.get("date")
            if when:
                articles.append([str(when), a.get("title", "")])
        articles.sort()
    write("note_articles.csv", ["date", "title"], articles)


if __name__ == "__main__":
    main()
