# -*- coding: utf-8 -*-
"""Googleビジネスプロフィール「最新情報」の自動投稿。

各店舗が月2回、店舗ごとにずらした日に投稿する（全店同日投稿は機械的に見えるため分散）。
reply_worker（15分サイクル）から毎回呼ばれ、JST 10〜20時の間に「今日が投稿日の店舗」だけ投稿する。
同じ店に同じ日・同じ月内半期で二重投稿しないようDBで管理。
"""
import os, json, datetime
import requests
import anthropic
from google_reviews import _state, _headers, db, V4

MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
JST = datetime.timezone(datetime.timedelta(hours=9))

# 店舗の売り（GBP掲載名の肩書きに合わせる。架空の商品・価格は書かないための素材）
PROFILE = {
    "南薩農場": "鹿児島郷土料理の全席完全個室居酒屋。黒豚、さつま揚げ、鳥刺し、飲み放題付き宴会コースが看板",
    "炭炉庵": "黒豚しゃぶしゃぶと生本まぐろの完全個室居酒屋",
    "四季家": "炭火串焼きと季節料理の完全個室店",
    "ここまで西郷": "3500円を超えたお会計はいただかない定額制の個室居酒屋。食べ飲み放題",
    "魚ト肉": "熟成魚と熟成肉の完全個室居酒屋",
    "うみどり": "鮮魚と地鶏と炭火の全席完全個室居酒屋",
    "うおとり": "熟成肉と藁焼きの個室居酒屋",
    "三島畜産": "さつま郷土料理と鹿児島素材の個室店",
    "いずみ精肉店": "完全個室の焼肉食べ放題店",
    "さつま高原": "炭火焼き鳥食べ放題の店",
    "さつま小町": "串と煮込みの店",
    "ガットネーロ": "秘密の隠れ家イタリアン",
    "きりしま牧場": "黒毛和牛専門のステーキ＆肉寿司店",
    "しまづ屋": "薩摩仕出し弁当の製造販売・宅配",
    "鹿児島ケータリング": "鹿児島のケータリングサービス",
    "囲屋": "熟成肉と藁焼きの全席完全個室店",
}


def _table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS gbp_posts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store TEXT, location TEXT, summary TEXT,
        status TEXT,            -- posted / failed
        error TEXT DEFAULT '',
        posted_at TEXT)""")
    con.commit()


def _scheduled_today(stores, today):
    """今日が投稿日の店舗。店舗ごとに 前半(2〜14日)と後半(16〜28日)の決まった日 → 月2回・店舗分散。"""
    out = []
    for i, s in enumerate(stores):
        d1 = 2 + (i % 13)
        d2 = 16 + (i % 13)
        if today.day in (d1, d2):
            out.append(s)
    return out


def _already_this_half(con, store, now):
    """この月の前半/後半に投稿済みなら True（再デプロイ等での二重投稿防止）"""
    half_start = now.replace(day=1 if now.day <= 15 else 16).strftime("%Y-%m-%d")
    r = con.execute("""SELECT COUNT(*) c FROM gbp_posts
                       WHERE store=? AND status='posted' AND posted_at >= ?""",
                    (store, half_start)).fetchone()
    return r["c"] > 0


def _recent_summaries(con, store, n=4):
    rows = con.execute("""SELECT summary FROM gbp_posts WHERE store=? AND status='posted'
                          ORDER BY id DESC LIMIT ?""", (store, n)).fetchall()
    return [r["summary"] for r in rows]


def generate_post(store, month, recent):
    """店舗紹介の投稿文を生成。実在が確実な看板商品だけを使い、架空のキャンペーン・価格・期間限定は書かない。"""
    profile = PROFILE.get(store, "")
    recent_txt = "\n---\n".join(recent) if recent else "（まだ投稿なし）"
    prompt = f"""あなたは鹿児島・天文館エリアの飲食店「{store}」の広報担当です。
Googleビジネスプロフィールの「最新情報」に載せる短い投稿文を1本書いてください。

【店の特徴（この範囲の事実だけ使う）】{profile or "（情報なし・店名から分かる範囲のみ）"}
【今の時期】{month}月
【最近の投稿（同じ内容・同じ書き出しを避ける）】
{recent_txt}

条件:
- 120〜200字。日本語。丁寧だが堅すぎない語り口
- {month}月の季節感（忘年会・新年会・歓送迎会・暑気払いなど、その月に自然な話題）と店の看板を絡める
- 架空のメニュー名・価格・割引・期間限定キャンペーンは絶対に書かない（上の特徴にある看板商品だけ）
- 絵文字は0〜2個まで。ハッシュタグは使わない
- 結びは予約や来店を促す一文
出力は投稿文のみ（前後の説明不要）。"""
    client = anthropic.Anthropic()
    msg = client.messages.create(model=MODEL, max_tokens=400,
                                 messages=[{"role": "user", "content": prompt}])
    return msg.content[0].text.strip()


def post_local_post(account, location, text):
    url = f"{V4}/accounts/{account}/{location}/localPosts"
    r = requests.post(url, headers=_headers(),
                      json={"languageCode": "ja", "summary": text, "topicType": "STANDARD"})
    r.raise_for_status()
    return r.json()


def run_daily(con=None):
    """15分サイクルから呼ばれる。JST 10〜20時のみ・今日が当番の店だけ・半期1回ガード付き。"""
    now = datetime.datetime.now(JST)
    if not (10 <= now.hour < 20):
        return
    stores = _state().get("stores", [])
    if not stores:
        return
    con = con or db()
    _table(con)
    for s in _scheduled_today(stores, now):
        name, loc, acct = s["name"], s["location"], s["account"]
        if _already_this_half(con, name, now):
            continue
        # 同日に3回失敗したらその日は諦める（15分おきの無駄打ち防止。翌当番日に再試行）
        fails = con.execute("""SELECT COUNT(*) c FROM gbp_posts
                               WHERE store=? AND status='failed' AND posted_at >= ?""",
                            (name, now.strftime("%Y-%m-%d 00:00"))).fetchone()
        if fails["c"] >= 3:
            continue
        try:
            text = generate_post(name, now.month, _recent_summaries(con, name))
            post_local_post(acct, loc, text)
            con.execute("INSERT INTO gbp_posts(store,location,summary,status,posted_at) VALUES(?,?,?,?,?)",
                        (name, loc, text, "posted", now.strftime("%Y-%m-%d %H:%M")))
            con.commit()
            print(f"gbp投稿: {name} に最新情報を投稿（{len(text)}字）")
        except Exception as e:
            con.execute("INSERT INTO gbp_posts(store,location,summary,status,error,posted_at) VALUES(?,?,?,?,?,?)",
                        (name, loc, "", "failed", repr(e)[:300], now.strftime("%Y-%m-%d %H:%M")))
            con.commit()
            print(f"gbp投稿失敗: {name} {repr(e)[:200]}")


if __name__ == "__main__":
    run_daily()
