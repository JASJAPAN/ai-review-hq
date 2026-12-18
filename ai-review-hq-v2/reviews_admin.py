"""口コミ管制室 Blueprint。既存Flaskアプリに: app.register_blueprint(reviews_bp)"""
import os, datetime
from flask import Blueprint, render_template_string, request, redirect, url_for, jsonify, session
from google_reviews import db, post_reply, mark_posted, upsert
from review_judge import judge, judge_rereport

reviews_bp = Blueprint("reviews", __name__, url_prefix="/admin/replies")

def _auth():
    tok = request.headers.get("X-Run-Token", "")
    if tok and tok == os.environ.get("REPLY_RUN_TOKEN"):
        return True
    # 保守用の派生トークン（SECRET_KEYから導出。環境変数を増やさず保守ジョブを動かすため）
    import hashlib as _h
    sk = os.environ.get("SECRET_KEY", "")
    return bool(sk) and bool(tok) and tok == _h.sha256(("kuchikomi-run:" + sk).encode()).hexdigest()

API_PATHS = ("/admin/replies/league", "/admin/replies/run", "/admin/replies/import", "/admin/replies/tasks", "/admin/replies/hp_config", "/admin/replies/recon", "/admin/replies/notify", "/admin/replies/stats", "/admin/replies/google_unreplied")

@reviews_bp.before_request
def _raise_limit():
    # 偵察結果（スクショ入り）だけアップロード上限を緩める（アプリ全体は64KBのまま）
    if request.path.startswith(("/admin/replies/recon", "/admin/replies/import")):
        try: request.max_content_length = 16 * 1024 * 1024
        except Exception: pass

@reviews_bp.before_request
def _guard():
    """管理画面は既存アプリのログインセッションを流用。API系はトークン認証"""
    if request.path.startswith(API_PATHS):
        # GET の設定画面/偵察表示と POST の設定保存は管理者セッション、それ以外はトークン
        if request.headers.get("X-Run-Token") or request.path.endswith(("/run", "/import", "/tasks", "/tasks/done", "/notify", "/stats", "/league", "/google_unreplied")):
            return None
        if not session.get("admin"): return redirect(url_for("login", next=request.path))
        return None
    if not session.get("admin"):
        return redirect(url_for("login", next=request.path))

TPL = """
<style>body{font-family:sans-serif;max-width:900px;margin:auto}.card{border:1px solid #ccc;padding:12px;margin:12px 0;border-radius:8px}
.hp{border-left:6px solid #e60012}.gg{border-left:6px solid #4285f4}.rep{background:#fff3f3}.tag{font-size:12px;padding:2px 6px;border-radius:4px;background:#eee}</style>
<h2>口コミ管制室</h2>
<p><a href="{{url_for('google.index')}}">Google連携設定</a> ／ <a href="{{url_for('reviews.hp_settings')}}">ホットペッパー設定</a> ／ <a href="{{url_for('instagram.index')}}">SNS管制室</a></p>
<p>判定待ち {{new_count}}件 ／ 承認待ち {{pending|length}}件 ／ 違反報告候補 {{reports|length}}件 ／ ホットペッパー返信待ち {{hp_todo|length}}件 ／ 違反報告:送信待ち {{rep_approved|length}}件・送信済み {{rep_done|length}}件・<b>削除成功 {{rep_removed|length}}件</b></p>
<details><summary>違反報告の状況（送信待ち／送信済みの直近30件）</summary>
  <h3>送信待ち（承認済み・毎朝1店舗3件ずつ送信）</h3>
  {% for r in rep_approved %}<p>{{r.store}} ★{{r.rating}} {{r.created_at[:10]}}｜{{r.comment[:60]}}…</p>{% else %}<p>なし</p>{% endfor %}
  <h3>送信済み（ホットペッパー側で審査中。目処14営業日）</h3>
  {% for r in rep_done %}<p>{{r.store}} ★{{r.rating}} {{r.created_at[:10]}}｜{{r.comment[:60]}}…</p>{% else %}<p>なし</p>{% endfor %}
  <h3>削除成功（報告が認められ、口コミ一覧から消えたもの）</h3>
  {% for r in rep_removed %}<p style="color:#173F35"><b>{{r.store}}</b> ★{{r.rating}} {{r.created_at[:10]}}｜{{r.comment[:60]}}…</p>{% else %}<p>まだありません（審査は目安14営業日）</p>{% endfor %}
</details>
<form method="post" action="{{url_for('reviews.bulk_regenerate_pending')}}" style="display:inline"
      onsubmit="return confirm('承認待ちの返信 {{pending|length}}件を、新しいトーンでAIに作り直させます。作り直し後は自動確定されます。よろしいですか？')">
  <button>返信を全件作り直す（新トーン）</button></form>
<form method="post" action="{{url_for('reviews.bulk_approve_replies')}}" style="display:inline"
      onsubmit="return confirm('承認待ちの返信 {{pending|length}}件をすべて確定します。よろしいですか？')">
  <button>返信を全件確定する</button></form>
<form method="post" action="{{url_for('reviews.bulk_approve_reports')}}" style="display:inline"
      onsubmit="return confirm('違反報告候補 {{reports|length}}件をすべて承認します（1日の送信上限に沿って順次送信）。よろしいですか？')">
  <button>違反報告を全件承認する</button></form>

<h3>承認待ち（返信内容の確認）</h3>
{% for r in pending %}
<div class="card {{'hp' if r.platform=='hotpepper' else 'gg'}}">
  <span class="tag">{{r.platform}}</span> <b>{{r.store}}</b> ★{{r.rating}} {{r.reviewer}} <small>{{r.created_at[:16]}}</small>
  {% if r.review_url %}<a href="{{r.review_url}}" target="_blank">口コミを開く</a>{% endif %}
  <p style="background:#f5f5f5;padding:8px">{{r.comment or "（本文なし）"}}</p>
  <form method="post" action="{{url_for('reviews.regenerate', review_id=r.review_id)}}" style="display:inline">
    <button type="submit">作り直す（新トーン）</button></form>
  <form method="post" action="{{url_for('reviews.approve', review_id=r.review_id)}}">
    <textarea name="reply" rows="5" style="width:100%">{{r.reply}}</textarea><br>
    <button type="submit">{{'この内容でGoogleに投稿' if r.platform=='google' else 'この内容で確定（拡張機能が投稿）'}}</button>
    <button type="submit" formaction="{{url_for('reviews.skip', review_id=r.review_id)}}">返信しない</button>
  </form>
</div>
{% endfor %}

<h3>違反報告候補（規約該当と判定されたもの）</h3>
{% for r in reports %}
<div class="card rep">
  <span class="tag">{{r.platform}}</span> <b>{{r.store}}</b> ★{{r.rating}} {{r.reviewer}}
  {% if r.review_url %}<a href="{{r.review_url}}" target="_blank">口コミを開く</a>{% endif %}
  <p style="background:#fff;padding:8px">{{r.comment}}</p>
  <b>該当条項:</b> {{r.policy_clause}}<br>
  <b>報告理由（コピーして管理画面の報告フォームへ）:</b>
  <form method="post" action="{{url_for('reviews.report_approve', review_id=r.review_id)}}">
    <textarea name="report_reason" rows="4" style="width:100%">{{r.report_reason}}</textarea>
    <button style="background:#173F35;color:#fff">承認して自動報告（翌朝ワーカーが送信）</button>
  </form>
  <form method="post" action="{{url_for('reviews.report_done', review_id=r.review_id)}}" style="display:inline">
    <button>手動で報告済みにした</button></form>
  <form method="post" action="{{url_for('reviews.report_reject', review_id=r.review_id)}}" style="display:inline">
    <button>違反ではない</button></form>
</div>
{% endfor %}

<h3>投稿済み（直近20件）</h3>
{% for r in posted %}<div><span class="tag">{{r.platform}}</span> {{r.posted_at[:16]}} {{r.store}} ★{{r.rating}} {{r.reviewer}}</div>{% endfor %}
"""

@reviews_bp.route("/")
def index():
    con = db()
    q = lambda s, *a: con.execute(s, a).fetchall()
    return render_template_string(TPL,
        pending=q("SELECT * FROM reviews WHERE reply_status='pending' ORDER BY created_at DESC"),
        rep_approved=q("SELECT * FROM reviews WHERE report=1 AND report_status='approved' ORDER BY created_at DESC LIMIT 30"),
        rep_done=q("SELECT * FROM reviews WHERE report=1 AND report_status='reported' ORDER BY created_at DESC LIMIT 30"),
        rep_removed=q("SELECT * FROM reviews WHERE report=1 AND report_status='removed' ORDER BY created_at DESC LIMIT 50"),
        reports=q("SELECT * FROM reviews WHERE report=1 AND report_status='todo' ORDER BY created_at DESC"),
        hp_todo=q("SELECT * FROM reviews WHERE platform='hotpepper' AND reply_status='todo'"),
        posted=q("SELECT * FROM reviews WHERE reply_status='posted' ORDER BY posted_at DESC LIMIT 20"),
        new_count=con.execute("SELECT COUNT(*) FROM reviews WHERE reply_status='new'").fetchone()[0])

@reviews_bp.route("/<path:review_id>/approve", methods=["POST"])
def approve(review_id):
    con = db()
    r = con.execute("SELECT * FROM reviews WHERE review_id=?", (review_id,)).fetchone()
    text = request.form["reply"].strip()
    if r["platform"] == "google":
        post_reply(r["location"], review_id, text)
        mark_posted(con, review_id, text)
    else:  # hotpepper: 拡張機能が /tasks から拾って投稿する
        con.execute("UPDATE reviews SET reply=?, reply_status='todo' WHERE review_id=?", (text, review_id)); con.commit()
    return redirect(url_for("reviews.index"))

@reviews_bp.route("/<path:review_id>/skip", methods=["POST"])
def skip(review_id):
    con = db(); con.execute("UPDATE reviews SET reply_status='skipped' WHERE review_id=?", (review_id,)); con.commit()
    return redirect(url_for("reviews.index"))

@reviews_bp.route("/<path:review_id>/regenerate", methods=["POST"])
def regenerate(review_id):
    """この1件をAIに新しいトーンで作り直させる（判定待ちに戻す→即時再生成を試行）"""
    con = db()
    con.execute("UPDATE reviews SET reply='', reply_status='new' WHERE review_id=?", (review_id,))
    con.commit()
    judge_pending(budget_sec=15, limit=5)
    return redirect(url_for("reviews.index"))


@reviews_bp.route("/bulk/regenerate_pending", methods=["POST"])
def bulk_regenerate_pending():
    """承認待ちの返信をすべて新しいトーンで作り直す。残りは15分ごとの/runが順次処理"""
    con = db()
    con.execute("UPDATE reviews SET reply='', reply_status='new' WHERE reply_status='pending'")
    con.commit()
    judge_pending(budget_sec=20, limit=50)
    return redirect(url_for("reviews.index"))


@reviews_bp.route("/bulk/approve_replies", methods=["POST"])
def bulk_approve_replies():
    """承認待ちの返信をすべて確定（HPは投稿キューへ、Googleは自動投稿へ）"""
    con = db()
    con.execute("""UPDATE reviews SET reply_status = CASE WHEN platform='hotpepper' THEN 'todo' ELSE 'auto' END
                   WHERE reply_status='pending'""")
    con.commit()
    return redirect(url_for("reviews.index"))


@reviews_bp.route("/bulk/approve_reports", methods=["POST"])
def bulk_approve_reports():
    """違反報告候補をすべて承認（ワーカーが1日の上限内で順次送信）"""
    con = db()
    con.execute("UPDATE reviews SET report_status='approved' WHERE report=1 AND report_status='todo'")
    con.commit()
    return redirect(url_for("reviews.index"))


@reviews_bp.route("/<path:review_id>/report_approve", methods=["POST"])
def report_approve(review_id):
    """人がワンクリック承認 → 無人ワーカーが翌朝ホットペッパーに違反報告を送信する"""
    reason = (request.form.get("report_reason") or "").strip()[:1000]
    con = db()
    if reason:
        con.execute("UPDATE reviews SET report_status='approved', report_reason=? WHERE review_id=?", (reason, review_id))
    else:
        con.execute("UPDATE reviews SET report_status='approved' WHERE review_id=?", (review_id,))
    con.commit()
    return redirect(url_for("reviews.index"))


@reviews_bp.route("/<path:review_id>/report_done", methods=["POST"])
def report_done(review_id):
    con = db(); con.execute("UPDATE reviews SET report_status='reported' WHERE review_id=?", (review_id,)); con.commit()
    return redirect(url_for("reviews.index"))

@reviews_bp.route("/<path:review_id>/report_reject", methods=["POST"])
def report_reject(review_id):
    con = db(); con.execute("UPDATE reviews SET report_status='rejected', report=0 WHERE review_id=?", (review_id,)); con.commit()
    return redirect(url_for("reviews.index"))


# ---------- Cron / 拡張機能用 API ----------
@reviews_bp.route("/google_unreplied")
def google_unreplied():
    """診断用: Google API側で「未返信」として見えている口コミを店別に数え、台帳と突き合わせる（件数のみ）"""
    import json as _j
    from google_reviews import fetch_reviews as _fr, _state
    q = (request.args.get("store") or "").strip()
    if not q:
        return _j.dumps({"usage": "?store=店名の一部 を付けて1店ずつ照会"}, ensure_ascii=False), 200, {"Content-Type": "application/json"}
    con = db(); out = {}
    for s in [x for x in _state().get("stores", []) if q in x["name"]][:2]:
        try:
            rvs = _fr(s["location"], s["account"])
            known = sum(1 for rv in rvs if con.execute("SELECT 1 FROM reviews WHERE review_id=?", (rv["reviewId"],)).fetchone())
            out[s["name"]] = {"api_unreplied": len(rvs), "uchi_torikomi_zumi": known,
                              "latest": [{"reviewer": (rv.get("reviewer") or {}).get("displayName", ""),
                                          "star": rv.get("starRating", ""), "create": (rv.get("createTime") or "")[:10],
                                          "torikomi": bool(con.execute("SELECT 1 FROM reviews WHERE review_id=?", (rv["reviewId"],)).fetchone())}
                                         for rv in rvs[:10]]}
        except Exception as e:
            out[s["name"]] = {"error": str(e)[:200]}
    return _j.dumps(out, ensure_ascii=False), 200, {"Content-Type": "application/json"}

@reviews_bp.route("/removed_list")
def removed_list():
    """削除実績の明細（管理画面ログイン時のみ）。店舗・投稿者・星・本文冒頭・送信日・削除確認日"""
    import json as _j
    con = db(); out = []
    for r in con.execute("""SELECT store, reviewer, rating, IFNULL(comment,'') c,
                                   IFNULL(reported_at,'') ra, IFNULL(removed_at,'') rm
                            FROM reviews WHERE platform='hotpepper' AND report_status='removed'
                            ORDER BY store, rm"""):
        out.append({"store": r["store"], "reviewer": r["reviewer"], "rating": r["rating"],
                    "comment": r["c"][:80], "reported_at": r["ra"][:10], "removed_at": r["rm"][:10]})
    return _j.dumps(out, ensure_ascii=False), 200, {"Content-Type": "application/json"}

@reviews_bp.route("/stats")
def stats():
    """件数だけの診断用（本文は含まない）"""
    con = db()
    rs = {str(r[0]): r[1] for r in con.execute("SELECT reply_status, COUNT(*) FROM reviews GROUP BY reply_status")}
    reps = {str(r[0]): r[1] for r in con.execute("SELECT report_status, COUNT(*) FROM reviews WHERE report=1 GROUP BY report_status")}
    plats = {str(r[0]): r[1] for r in con.execute("SELECT platform, COUNT(*) FROM reviews GROUP BY platform")}
    total = con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
    import json as _j
    byplat = {}
    for p, st, c in con.execute("SELECT platform, report_status, COUNT(*) FROM reviews WHERE report=1 GROUP BY platform, report_status"):
        byplat.setdefault(str(p), {})[str(st)] = c
    bystore = {}
    for s, st, c in con.execute("SELECT store, reply_status, COUNT(*) FROM reviews WHERE platform='hotpepper' GROUP BY store, reply_status"):
        bystore.setdefault(str(s), {})[str(st)] = c
    removed_by = {r[0]: r[1] for r in con.execute("SELECT store, COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='removed' GROUP BY store")}
    report_by = {}
    for s, st, c in con.execute("SELECT store, report_status, COUNT(*) FROM reviews WHERE platform='hotpepper' AND report=1 GROUP BY store, report_status"):
        report_by.setdefault(str(s), {})[str(st)] = c
    rereport = {}
    try:
        rereport = {
            "queued": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='approved' AND IFNULL(report_attempts,1)>=2").fetchone()[0],
            "resent": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='reported' AND IFNULL(report_attempts,1)>=2").fetchone()[0],
            "removed_after_rereport": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='removed' AND IFNULL(report_attempts,1)>=2").fetchone()[0],
            "exhausted_sales_route": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND IFNULL(no_more_angles,0)=1").fetchone()[0],
            "final_push_pending": con.execute("""SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='reported'
                AND IFNULL(no_more_angles,0)=1 AND IFNULL(final_push,0)=0 AND IFNULL(report_attempts,1)<5
                AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'""").fetchone()[0],
            "final_push_queued": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='approved' AND IFNULL(final_push,0)=1").fetchone()[0],
            "final_push_declined": con.execute("SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='reported' AND IFNULL(final_push,0)=1").fetchone()[0],
        }
    except Exception:
        pass
    g_by_store = {}
    try:
        for s, st, c in con.execute("SELECT store, reply_status, COUNT(*) FROM reviews WHERE platform='google' GROUP BY store, reply_status"):
            g_by_store.setdefault(str(s), {})[str(st)] = c
        # 管理画面で選択中のGoogle連携店舗（取り込み対象）も載せる
        from google_reviews import _state
        g_by_store["_連携店舗"] = [x.get("name") for x in _state().get("stores", [])]
    except Exception:
        pass
    removed_recent = []
    try:
        for s, rv, rt, pa, ra in con.execute(
                "SELECT store, reviewer, rating, posted_at, removed_at FROM reviews "
                "WHERE platform='hotpepper' AND report_status='removed' AND removed_at IS NOT NULL "
                "ORDER BY removed_at DESC LIMIT 30"):
            removed_recent.append({"store": s, "reviewer": rv, "rating": rt, "posted_at": pa, "removed_at": ra})
    except Exception:
        pass
    return _j.dumps({"total": total, "platform": plats, "reply_status": rs, "report_status_of_reported": reps, "report_by_platform": byplat, "hp_reply_by_store": bystore, "hp_removed_by_store": removed_by, "hp_report_by_store": report_by, "hp_removed_recent": removed_recent, "google_by_store": g_by_store, "hp_rereport": rereport}, ensure_ascii=False), 200, {"Content-Type": "application/json"}


@reviews_bp.route("/league")
def league_feed():
    """採算アプリ（第3事業部リーグ）向け：口コミの一覧（本文なし）。X-Run-Token で認証。?since=YYYY-MM-DD"""
    tok = request.headers.get("X-Run-Token", "")
    if not (_auth() or (tok and tok == os.environ.get("LEAGUE_TOKEN", "-"))):
        return jsonify({"error": "unauthorized"}), 401
    since = (request.args.get("since") or "2026-10-01")[:10]
    con = db()
    rows = con.execute(
        "SELECT review_id, platform, store, rating, created_at, review_url, photos FROM reviews "
        "WHERE substr(created_at,1,10) >= ? ORDER BY created_at", (since,)).fetchall()
    return jsonify({"reviews": [dict(r) for r in rows]})


@reviews_bp.route("/run", methods=["POST"])
def run():
    """Render Cron Job から15分おき。Google口コミの取得〜自動返信"""
    if not _auth(): return "forbidden", 403
    judged = judge_pending(budget_sec=15)
    # ★2以下の既存口コミの報告判定やり直し → 審査落ち報告の別角度再構成（最大5回）を直列で実行
    # （同じ_judge_lockを使うため並列に起動すると後者が毎回ロック取得に失敗して空振りする）
    def _report_bg():
        try: survey_variety_report()
        except Exception as e: print("survey_variety error:", repr(e))
        rejudge_reports(budget_sec=240, limit=40)
        rejudge_rejected(budget_sec=90, limit=6)
        rejudge_exhausted(budget_sec=120, limit=8)
        rejudge_factcheck(budget_sec=120, limit=8)
        rewrite_longform(budget_sec=90, limit=10)
        try: rearm_final_push()
        except Exception as e: print("rearm_final_push error:", repr(e))
    threading.Thread(target=_report_bg, daemon=True).start()
    from google_reviews import _state
    if not (_state().get("stores") or os.environ.get("REVIEW_STORES")):
        return f"google not configured; judged {judged}", 200
    # Google同期はバックグラウンドで実行（API応答待ちでgunicornにワーカーを殺されないように）
    if _google_lock.acquire(blocking=False):
        def _g():
            try:
                import reply_worker; reply_worker.main()
            except Exception as e:
                print("google reply_worker error:", repr(e))
            finally:
                _google_lock.release()
        threading.Thread(target=_g, daemon=True).start()
        return f"ok; judged {judged}; google sync started", 200
    return f"ok; judged {judged}; google sync already running", 200

# ---------- 取り込み（即時保存）と判定（バックグラウンド）を分離 ----------
import threading, time
_judge_lock = threading.Lock()
_google_lock = threading.Lock()

def judge_pending(budget_sec=20, limit=50):
    """reply_status='new' の行を1件ずつ判定して pending/todo に進める。時間予算内で打ち切り。"""
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        con = db(); t0 = time.time(); n = 0
        rows = con.execute("SELECT * FROM reviews WHERE reply_status='new' ORDER BY created_at LIMIT ?", (limit,)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            try:
                j = judge(r["platform"], r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                          external_id=r["review_id"].replace("hp:", "", 1), posted_at="")
                reason = j.get("report_reason", "")
                if j.get("evidence_needed"): reason += "\n\n【店側で用意する証憑】" + "／".join(j["evidence_needed"])
                auto = r["rating"] >= int(os.environ.get("AUTO_POST_MIN_RATING", "6"))  # 違反報告対象でも返信は全自動投稿
                status = ("todo" if r["platform"] == "hotpepper" else "auto") if auto else "pending"
                con.execute("""UPDATE reviews SET reply=?, reply_status=?, report=?, policy_clause=?, report_reason=?, report_status=?
                               WHERE review_id=?""", (j["reply"], status, int(j["report"]), j.get("policy_clause", ""), reason,
                                                       (("approved" if os.environ.get("REPORT_AUTO_APPROVE") == "1" else "todo") if j["report"] else ""), r["review_id"]))
                con.commit(); n += 1
            except Exception as e:
                # 1回目は 'new' のまま次回リトライ、2回目も失敗したら pending に落として人が見る
                again = (r["reply"] or "").startswith("(判定失敗")
                con.execute("UPDATE reviews SET reply=?, reply_status=? WHERE review_id=?",
                            (f"(判定失敗: {str(e)[:100]})", "pending" if again else "new", r["review_id"])); con.commit()
                if not again: time.sleep(2)
        return n
    finally:
        _judge_lock.release()

_survey_checked = False
_rw_tried = set()  # このプロセスで短文化を試した review_id（同じ行を毎サイクル書き直し続けるのを防ぐ）

def survey_variety_report():
    """口コミ下書き生成の多様性を店舗ごとに点検し、結果をログに出す（プロセス起動後の最初のサイクルで1回だけ）。
    冒頭12字が他の下書きと重複している件数と、多い書き出しを店別に出す。"""
    global _survey_checked
    if _survey_checked:
        return
    _survey_checked = True
    import sqlite3 as _sq, collections
    from pathlib import Path
    root = Path(__file__).resolve().parent
    p = os.environ.get("DATABASE_PATH") or str(root / "instance" / "reviews.db")
    if not os.path.isabs(p):
        p = str(root / p)
    if not os.path.exists(p):
        print("survey_variety: アンケートDBが見つかりません:", p); return
    con2 = _sq.connect(p); con2.row_factory = _sq.Row
    try:
        for s in con2.execute("SELECT id, name FROM stores WHERE active=1").fetchall():
            rows = con2.execute("""SELECT review FROM responses WHERE store_id=? AND review!=''
                                   ORDER BY id DESC LIMIT 60""", (s["id"],)).fetchall()
            if not rows:
                print(f"survey_variety: {s['name']} 生成0件"); continue
            heads = [(r["review"] or "")[:12] for r in rows]
            c = collections.Counter(heads)
            dup = sum(v for v in c.values() if v > 1)
            top = "、".join(f"「{h}…」×{v}" for h, v in c.most_common(3) if v > 1) or "重複なし"
            print(f"survey_variety: {s['name']} 直近{len(rows)}件 / 冒頭12字が重複 {dup}件 / 多い書き出し: {top}")
    finally:
        con2.close()

def rewrite_longform(budget_sec=90, limit=10):
    """送信待ち（approved）の長文報告文を、条項そのままでシンプルな短文（〜250字）に順次書き直す。
    15分サイクルごとに少しずつ進め、全件が短文化されたら自然に何もしなくなる。"""
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        from review_judge import rewrite_concise
        con = db(); t0 = time.time(); n = 0
        rows = con.execute("""SELECT review_id, store, reviewer, rating, comment, policy_clause, report_reason
                              FROM reviews WHERE platform='hotpepper' AND report=1 AND report_status='approved'
                              AND LENGTH(report_reason) > 500 ORDER BY LENGTH(report_reason) DESC LIMIT ?""",
                           (limit,)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            if r["review_id"] in _rw_tried: continue  # 同じ行を毎サイクル書き直さない
            _rw_tried.add(r["review_id"])
            try:
                t = rewrite_concise(r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                                    r["policy_clause"] or "", r["report_reason"] or "")
                if t:
                    con.execute("UPDATE reviews SET report_reason=? WHERE review_id=?", (t, r["review_id"]))
                    con.commit(); n += 1
            except Exception as e:
                print("rewrite_longform error:", r["review_id"], repr(e)); time.sleep(2)
        if n: print(f"rewrite_longform: {n}件を短文化")
        return n
    finally:
        _judge_lock.release()

def rejudge_reports(budget_sec=60, limit=40):
    """★2以下で未報告(report=0相当)のホットペッパー口コミを、積極基準で報告判定だけやり直す。
    返信(reply/reply_status)には一切触れない。再判定して根拠が組めなかったものは report=-1 を付けて二度と対象にしない。"""
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        con = db(); t0 = time.time(); n = 0
        rows = con.execute("""SELECT * FROM reviews WHERE platform='hotpepper' AND rating<=2
                              AND (report IS NULL OR report=0) AND reply_status!='new'
                              ORDER BY (CASE WHEN store LIKE ? THEN 0 ELSE 1 END), created_at DESC LIMIT ?""",
                              ((os.environ.get("REJUDGE_PRIORITY_STORE", "") or "\uffff") + "%", limit)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            try:
                j = judge(r["platform"], r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                          external_id=r["review_id"].replace("hp:", "", 1), posted_at="")
                if j.get("report"):
                    st = "approved" if os.environ.get("REPORT_AUTO_APPROVE") == "1" else "todo"
                    con.execute("UPDATE reviews SET report=1, policy_clause=?, report_reason=?, report_status=? WHERE review_id=?",
                                (j.get("policy_clause", ""), j.get("report_reason", ""), st, r["review_id"]))
                else:
                    con.execute("UPDATE reviews SET report=-1 WHERE review_id=?", (r["review_id"],))
                con.commit(); n += 1
            except Exception as e:
                print("rejudge error:", r["review_id"], repr(e)); time.sleep(2)
        if n: print(f"rejudge_reports: {n}件を再判定")
        return n
    finally:
        _judge_lock.release()

def rejudge_rejected(budget_sec=90, limit=6):
    """送信から3週間たっても非掲載にならない違反報告を「審査落ち」とみなし、
    前回と異なる条項・論点で報告文を組み直して再送信キューへ戻す。
    上限5回（初回含む）。新しい角度が組めないものは no_more_angles=1 で打ち切り（営業ルート対応リスト行き）。"""
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        con = db(); _ensure_report_ts(con); t0 = time.time(); n = 0
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=21)).isoformat()
        rows = con.execute("""SELECT * FROM reviews WHERE platform='hotpepper' AND report_status='reported'
                              AND IFNULL(no_more_angles,0)=0 AND IFNULL(report_attempts,1) < 5
                              AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'
                              AND (reported_at IS NULL OR reported_at < ?)
                              ORDER BY IFNULL(reported_at,'') LIMIT ?""", (cutoff, limit)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            try:
                used = r["report_angles"] or r["policy_clause"] or ""
                j = judge_rereport(r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                                   prev_reason=r["report_reason"] or "", used_angles=used)
                attempts = r["report_attempts"] or 1
                if j.get("report"):
                    angles = (used + "／" + (j.get("policy_clause") or ""))[:500].strip("／")
                    con.execute("""UPDATE reviews SET report=1, policy_clause=?, report_reason=?, report_status='approved',
                                   report_attempts=?, report_angles=? WHERE review_id=?""",
                                (j.get("policy_clause", ""), j.get("report_reason", ""), attempts + 1, angles, r["review_id"]))
                    print(f"再報告キュー（{attempts + 1}回目）: {r['store']} {r['review_id']} 条項: {j.get('policy_clause','')}")
                else:
                    con.execute("UPDATE reviews SET no_more_angles=1 WHERE review_id=?", (r["review_id"],))
                con.commit(); n += 1
            except Exception as e:
                print("rejudge_rejected error:", r["review_id"], repr(e)); time.sleep(2)
        if rows:
            left = con.execute("""SELECT COUNT(*) FROM reviews WHERE platform='hotpepper' AND report_status='reported'
                                  AND IFNULL(no_more_angles,0)=0 AND IFNULL(report_attempts,1) < 5
                                  AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'
                                  AND (reported_at IS NULL OR reported_at < ?)""", (cutoff,)).fetchone()[0]
            print(f"rejudge_rejected: {n}件処理（審査落ちの残り対象 {left}件）")
        return n
    finally:
        _judge_lock.release()

def rejudge_factcheck(budget_sec=120, limit=8):
    """最終報告 第2弾（論点転換）: 本文の条項当てはめではなく「投稿の利用実態の確認請求」へ
    論点を切り替えた申し入れ文を作り直す。final_push=1（第1弾済み）→ 2 で1件1回のみ。上限12回の枠内。"""
    from review_judge import judge_factcheck_push
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        con = db(); _ensure_report_ts(con); t0 = time.time(); n = 0
        cond = """platform='hotpepper' AND report_status IN ('approved','reported') AND IFNULL(final_push,0)=1
                  AND IFNULL(report_attempts,1) < 12
                  AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'"""
        rows = con.execute(f"SELECT * FROM reviews WHERE {cond} ORDER BY IFNULL(reported_at,'') LIMIT ?",
                           (limit,)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            try:
                used = r["report_angles"] or r["policy_clause"] or ""
                j = judge_factcheck_push(r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                                         prev_reason=r["report_reason"] or "", used_angles=used)
                attempts = r["report_attempts"] or 1
                if j.get("report"):
                    angles = (used + "／確認請求")[:500].strip("／")
                    con.execute("""UPDATE reviews SET report=1, policy_clause=?, report_reason=?, report_status='approved',
                                   report_attempts=?, report_angles=?, final_push=2 WHERE review_id=?""",
                                (j.get("policy_clause", ""), j.get("report_reason", ""), attempts + 1, angles, r["review_id"]))
                    print(f"確認請求キュー（論点転換・{attempts + 1}回目）: {r['store']} {r['review_id']}")
                else:
                    con.execute("UPDATE reviews SET final_push=2 WHERE review_id=?", (r["review_id"],))
                con.commit(); n += 1
            except Exception as e:
                print("rejudge_factcheck error:", r["review_id"], repr(e)); time.sleep(2)
        if rows:
            left = con.execute(f"SELECT COUNT(*) FROM reviews WHERE {cond}").fetchone()[0]
            print(f"rejudge_factcheck: {n}件処理（論点転換の残り対象 {left}件）")
        return n
    finally:
        _judge_lock.release()

def rearm_final_push(con=None):
    """最終報告（強）を作ったのに、HP側で前回報告の再審査がまだ開いていて報告ボタンが出ず
    「完了扱い」で戻ってきた案件を、毎週送信キューへ再装填する（文面は作成済みを使い回し、
    モデルは呼ばない）。再審査が閉じて報告ボタンが出た時点で最終報告が実際に提出される。
    無限再送にならないよう report_attempts < 12 で打ち切り。"""
    own = con is None
    if own: con = db()
    _ensure_report_ts(con)
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=7)).isoformat()
    cur = con.execute("""UPDATE reviews SET report_status='approved', report_attempts=IFNULL(report_attempts,1)+1
                         WHERE platform='hotpepper' AND report_status='reported'
                         AND IFNULL(final_push,0) IN (1,2) AND IFNULL(no_more_angles,0)=1
                         AND IFNULL(report_attempts,1) < 12 AND IFNULL(report_reason,'') != ''
                         AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'
                         AND reported_at < ?""", (cutoff,))
    con.commit()
    if cur.rowcount:
        print(f"最終報告の再装填: {cur.rowcount}件を送信キューへ（前回は再審査中で提出できなかった分）")
    return cur.rowcount

def rejudge_exhausted(budget_sec=90, limit=6):
    """新しい条項が組めず打ち切り（no_more_angles=1）になった案件に、最終申し入れの強い報告文で
    もう1回だけ再送をかける。条項の再利用を認め、トーンを最終版に上げる。処理済みは final_push=1 で
    二度と対象にしない（成功→approved で送信キューへ、失敗→営業ルート確定）。上限5回の枠内のみ。"""
    from review_judge import judge_final_push
    if not _judge_lock.acquire(blocking=False): return 0
    try:
        con = db(); _ensure_report_ts(con); t0 = time.time(); n = 0
        cond = """platform='hotpepper' AND report_status='reported' AND IFNULL(no_more_angles,0)=1
                  AND IFNULL(final_push,0)=0 AND IFNULL(report_attempts,1) < 5
                  AND store NOT LIKE '%うぐいす%' AND store NOT LIKE '%かわせみ%'"""
        rows = con.execute(f"SELECT * FROM reviews WHERE {cond} ORDER BY IFNULL(reported_at,'') LIMIT ?",
                           (limit,)).fetchall()
        for r in rows:
            if time.time() - t0 > budget_sec: break
            try:
                used = r["report_angles"] or r["policy_clause"] or ""
                j = judge_final_push(r["store"], r["rating"], r["comment"] or "", r["reviewer"] or "",
                                     prev_reason=r["report_reason"] or "", used_angles=used)
                attempts = r["report_attempts"] or 1
                if j.get("report"):
                    angles = (used + "／最終:" + (j.get("policy_clause") or ""))[:500].strip("／")
                    con.execute("""UPDATE reviews SET report=1, policy_clause=?, report_reason=?, report_status='approved',
                                   report_attempts=?, report_angles=?, final_push=1 WHERE review_id=?""",
                                (j.get("policy_clause", ""), j.get("report_reason", ""), attempts + 1, angles, r["review_id"]))
                    print(f"最終報告キュー（{attempts + 1}回目・強）: {r['store']} {r['review_id']} 条項: {j.get('policy_clause','')}")
                else:
                    con.execute("UPDATE reviews SET final_push=1 WHERE review_id=?", (r["review_id"],))
                con.commit(); n += 1
            except Exception as e:
                print("rejudge_exhausted error:", r["review_id"], repr(e)); time.sleep(2)
        if rows:
            left = con.execute(f"SELECT COUNT(*) FROM reviews WHERE {cond}").fetchone()[0]
            print(f"rejudge_exhausted: {n}件処理（最終報告の残り対象 {left}件）")
        return n
    finally:
        _judge_lock.release()

def _judge_bg():
    # 残りがある限り回し続ける（1回20秒×繰り返し、最大10分）
    for _ in range(30):
        if judge_pending(budget_sec=20) == 0: break

@reviews_bp.route("/import", methods=["POST"])
def import_reviews():
    """拡張機能/ワーカーが取り込んだ口コミを保存だけして即返す。判定はバックグラウンド。
    body: [{"store":"南薩農場","reviewer":"...","rating":2,"comment":"...","review_url":"...","external_id":"...","posted_at":"..."}]"""
    if not _auth(): return "forbidden", 403
    con = db(); n = 0
    for item in request.get_json(force=True):
        rid = "hp:" + (item.get("external_id") or item.get("review_url") or "")
        if rid == "hp:" or con.execute("SELECT 1 FROM reviews WHERE review_id=?", (rid,)).fetchone():
            continue
        upsert(con, review_id=rid, platform="hotpepper", store=item["store"], location="",
               reviewer=item.get("reviewer", ""), rating=int(item["rating"]), comment=item.get("comment", ""),
               review_url=item.get("review_url", ""), reply="", reply_status="new",
               created_at=item.get("posted_at") or datetime.datetime.now().isoformat())
        n += 1
    if n: threading.Thread(target=_judge_bg, daemon=True).start()
    return jsonify({"imported": n, "judging": "background"})

@reviews_bp.route("/tasks", methods=["GET"])
def tasks():
    """拡張機能が実行すべきタスク一覧（ホットペッパー返信・違反報告）"""
    if not _auth(): return "forbidden", 403
    con = db()
    rows = lambda s: [dict(r) for r in con.execute(s).fetchall()]
    return jsonify({
        "hotpepper_replies": rows("SELECT review_id,store,reviewer,rating,comment,review_url,reply FROM reviews WHERE platform='hotpepper' AND reply_status='todo'"),
        "reports": rows("SELECT review_id,platform,store,reviewer,rating,comment,review_url,policy_clause,report_reason FROM reviews WHERE report=1 AND report_status='approved' ORDER BY created_at DESC"),
        "reports_pending_count": rows("SELECT COUNT(*) n FROM reviews WHERE report=1 AND report_status='todo'")[0]["n"],
        "reported": rows("SELECT review_id,store,reviewer,comment FROM reviews WHERE platform='hotpepper' AND report=1 AND report_status='reported'"),
    })

@reviews_bp.route("/tasks/flush_pending", methods=["POST"])
def tasks_flush_pending():
    """承認待ちで止まっている生成済み返信を自動投稿キューへ流す（判定失敗のものは除く）"""
    if not _auth(): return "forbidden", 403
    con = db()
    cur = con.execute("""UPDATE reviews SET reply_status = CASE WHEN platform='hotpepper' THEN 'todo' ELSE 'auto' END
                         WHERE reply_status='pending' AND reply != '' AND reply NOT LIKE '(判定失敗%'""")
    con.commit()
    return jsonify({"flushed": cur.rowcount})

@reviews_bp.route("/tasks/scrub_agent", methods=["POST"])
def tasks_scrub_agent():
    """既存の違反報告文から「口コミ運用責任者（代理）」等の名乗り・署名の文を一括除去する（一度きりのメンテ用）"""
    if not _auth(): return "forbidden", 403
    import re
    con = db()
    rows = con.execute("""SELECT review_id, report_reason FROM reviews
                          WHERE platform='hotpepper' AND report_reason LIKE '%口コミ運用責任者%'""").fetchall()
    n = 0
    for r in rows:
        t = r["report_reason"]
        # 「〜口コミ運用責任者〜」を含む文（句点まで）や署名行をまるごと削除
        t2 = re.sub(r"[^。\n]*口コミ運用責任者[^。\n]*。", "", t)
        t2 = re.sub(r"^[^。\n]*口コミ運用責任者[^。\n]*$", "", t2, flags=re.M)
        t2 = re.sub(r"\n{3,}", "\n\n", t2).strip()
        if t2 != t:
            con.execute("UPDATE reviews SET report_reason=? WHERE review_id=?", (t2, r["review_id"])); n += 1
    con.commit()
    return jsonify({"scrubbed": n})

@reviews_bp.route("/tasks/rearm_store", methods=["POST"])
def tasks_rearm_store():
    """指定店舗の報告済み（reported）を新しい口コミ順にN件、送信キュー（approved）へ再装填する（臨時の一括送信用）。
    body: {"store": "南薩農場", "limit": 30}"""
    if not _auth(): return "forbidden", 403
    body = request.get_json(force=True) or {}
    store = str(body.get("store", "")).strip()
    limit = max(1, min(int(body.get("limit", 30)), 100))
    if not store: return jsonify({"rearmed": 0})
    con = db(); _ensure_report_ts(con)
    cur = con.execute(
        """UPDATE reviews SET report_status='approved',
                              report_attempts=IFNULL(report_attempts,1)+1
           WHERE review_id IN (
             SELECT review_id FROM reviews
             WHERE platform='hotpepper' AND store=? AND report=1 AND report_status='reported'
               AND IFNULL(report_reason,'')!=''
             ORDER BY created_at DESC LIMIT ?)""", (store, limit))
    con.commit()
    return jsonify({"rearmed": cur.rowcount})

@reviews_bp.route("/tasks/requeue", methods=["POST"])
def tasks_requeue():
    """自己修復: ワーカーが「いま未返信一覧に見えている」口コミIDを送ってくる。
    その中でDB上 posted/skipped になっているものは実際には返信が反映されていないので、再投稿キューに戻す。
    body: {"review_ids": ["hp:...", ...]}"""
    if not _auth(): return "forbidden", 403
    body = request.get_json(force=True) or {}
    ids = [str(r) for r in body.get("review_ids", []) if str(r).startswith("hp:")][:100]
    if not ids: return jsonify({"requeued": 0})
    con = db()
    ph = ",".join("?" * len(ids))
    statuses = "('posted','skipped')" if body.get("force") else "('posted')"  # force: 診断用にskippedも戻す
    cur = con.execute(
        f"UPDATE reviews SET reply_status=CASE WHEN reply!='' THEN 'todo' ELSE 'new' END "
        f"WHERE platform='hotpepper' AND review_id IN ({ph}) AND reply_status IN {statuses}", ids)
    # 'skipped'（再投稿を試みたが一覧で操作できなかったもの）は再キューしない。
    # 返信期限切れ等で一覧に表示はされるが返信操作できない口コミが todo→skipped→todo と無限循環するのを防ぐ。
    con.commit()
    return jsonify({"requeued": cur.rowcount})

@reviews_bp.route("/tasks/unremove", methods=["POST"])
def tasks_unremove():
    """掲載終了（店舗撤退等）で一覧が空になり誤って「削除成功」と記録された分を「送信済み」へ戻す。
    body: {"store": "店名", "since": "ISO日時" or ""（空=その店の削除記録すべて）}"""
    if not _auth(): return "forbidden", 403
    body = request.get_json(force=True) or {}
    store = body.get("store", ""); since = body.get("since", "")
    if not store: return jsonify({"unremoved": 0})
    con = db()
    if since:
        cur = con.execute("UPDATE reviews SET report_status='reported', removed_at=NULL "
                          "WHERE platform='hotpepper' AND store=? AND report_status='removed' AND removed_at>=?", (store, since))
    else:
        cur = con.execute("UPDATE reviews SET report_status='reported', removed_at=NULL "
                          "WHERE platform='hotpepper' AND store=? AND report_status='removed'", (store,))
    con.commit()
    return jsonify({"unremoved": cur.rowcount})

def _ensure_report_ts(con):
    """reported_at / removed_at / 再報告管理列 が無ければ追加（初回のみ）"""
    for ddl in ("ALTER TABLE reviews ADD COLUMN reported_at TEXT",
                "ALTER TABLE reviews ADD COLUMN removed_at TEXT",
                "ALTER TABLE reviews ADD COLUMN report_attempts INTEGER",
                "ALTER TABLE reviews ADD COLUMN report_angles TEXT",
                "ALTER TABLE reviews ADD COLUMN no_more_angles INTEGER",
                "ALTER TABLE reviews ADD COLUMN final_push INTEGER"):
        try: con.execute(ddl)
        except Exception: pass

@reviews_bp.route("/tasks/done", methods=["POST"])
def tasks_done():
    """拡張機能が完了報告。body: {"review_id":"...","kind":"reply"|"report"}"""
    if not _auth(): return "forbidden", 403
    d = request.get_json(force=True); con = db()
    if d["kind"] == "reply":
        con.execute("UPDATE reviews SET reply_status='posted', posted_at=? WHERE review_id=?",
                    (datetime.datetime.now().isoformat(), d["review_id"]))
    elif d["kind"] == "reply_skipped":
        con.execute("UPDATE reviews SET reply_status='skipped' WHERE review_id=?", (d["review_id"],))
    elif d["kind"] == "removed":
        _ensure_report_ts(con)
        con.execute("UPDATE reviews SET report_status='removed', removed_at=? WHERE review_id=?",
                    (datetime.datetime.now().isoformat(), d["review_id"]))
    else:
        _ensure_report_ts(con)
        con.execute("UPDATE reviews SET report_status='reported', reported_at=? WHERE review_id=?",
                    (datetime.datetime.now().isoformat(), d["review_id"]))
    con.commit()
    return "ok"


# ---------- ホットペッパー無人ワーカー用（設定・偵察結果・通知） ----------
import json as _json
from pathlib import Path as _P
_HP_CFG = _P(os.environ.get("DATA_DIR", ".")) / "hp_config.json"
_HP_RECON = _P(os.environ.get("DATA_DIR", ".")) / "hp_recon.json"
_HP_DEFAULT = {
    "login_url": "", "sel_login_id": "input[type=text], input[type=email]", "sel_login_pw": "input[type=password]",
    "sel_login_submit": "button[type=submit], input[type=submit]",
    "reviews_url": "", "sel_item": "", "sel_reviewer": "", "sel_rating": "", "rating_regex": "", "sel_comment": "", "sel_link": "a",
    "sel_reply_textarea": "", "sel_reply_submit": "", "sel_reply_confirm": "",
    "stores": [],
}
def _hp_load():
    try: return {**_HP_DEFAULT, **_json.loads(_HP_CFG.read_text())}
    except Exception: return dict(_HP_DEFAULT)

@reviews_bp.route("/hp_config", methods=["GET", "POST"])
def hp_config():
    if request.method == "GET":
        if not _auth(): return "forbidden", 403
        return jsonify(_hp_load())
    cfg = _hp_load()
    for k in _HP_DEFAULT:
        if k == "stores":
            cfg["stores"] = [{"name": n.strip(), "reviews_url": u.strip()} for n, u in
                             zip(request.form.getlist("store_name"), request.form.getlist("store_url")) if n.strip() and u.strip()]
        elif k in request.form: cfg[k] = request.form[k].strip()
    _HP_CFG.parent.mkdir(parents=True, exist_ok=True); _HP_CFG.write_text(_json.dumps(cfg, ensure_ascii=False, indent=1))
    return redirect(url_for("reviews.hp_settings"))

@reviews_bp.route("/recon", methods=["GET", "POST"])
def recon():
    if request.method == "POST":
        if not _auth(): return "forbidden", 403
        _HP_RECON.parent.mkdir(parents=True, exist_ok=True); _HP_RECON.write_text(_json.dumps(request.get_json(force=True), ensure_ascii=False))
        return "ok"
    try: d = _json.loads(_HP_RECON.read_text())
    except Exception: return "まだ偵察結果がありません。Cron「cron-hotpepper-recon」を手動実行してください。"
    html = f"<style>body{{font-family:sans-serif;max-width:1100px;margin:auto}}pre{{background:#f5f5f5;padding:8px;font-size:11px;max-height:400px;overflow:auto}}img{{max-width:100%;border:1px solid #ccc}}</style><h2>ホットペッパー偵察結果 {d.get('at','')[:16]}</h2>"
    if d.get("error"): html += f"<p style='color:red'>エラー: {d['error']}</p>"
    for pg in d.get("pages", []):
        html += f"<h3>{pg['name']} — {pg['url']}</h3><img src='data:image/jpeg;base64,{pg['png']}'><pre>{pg['outline'].replace('<','&lt;')}</pre>"
    return html + f"<p><a href='{url_for('reviews.hp_settings')}'>設定へ</a></p>"

@reviews_bp.route("/notify", methods=["POST"])
def notify_ep():
    if not _auth(): return "forbidden", 403
    from ig_instagram import notify as _n; _n(request.get_json(force=True).get("text", "")); return "ok"

_HP_TPL = """
<style>body{font-family:sans-serif;max-width:900px;margin:auto}label{display:block;margin-top:10px;font-size:13px;color:#444}input{width:100%;box-sizing:border-box;padding:6px}
fieldset{margin-top:16px}</style>
<h2>ホットペッパー無人ワーカー 設定</h2>
<p><a href="{{url_for('reviews.recon')}}">偵察結果を見る</a> ／ <a href="{{url_for('reviews.index')}}">口コミ管制室へ</a></p>
<form method="post" action="{{url_for('reviews.hp_config')}}">
<fieldset><legend>ログイン</legend>
<label>ログインページURL<input name="login_url" value="{{c.login_url}}"></label>
<label>IDの入力欄セレクタ<input name="sel_login_id" value="{{c.sel_login_id}}"></label>
<label>パスワード入力欄セレクタ<input name="sel_login_pw" value="{{c.sel_login_pw}}"></label>
<label>ログインボタンセレクタ<input name="sel_login_submit" value="{{c.sel_login_submit}}"></label></fieldset>
<fieldset><legend>口コミ一覧（店舗ごと）</legend>
{% for s in (c.stores + [{'name':'','reviews_url':''}]) %}<label>店舗名 / 口コミ管理ページURL
<input name="store_name" value="{{s.name}}" placeholder="南薩農場" style="width:30%"> <input name="store_url" value="{{s.reviews_url}}" placeholder="https://..." style="width:68%"></label>{% endfor %}
<label>口コミ1件の要素<input name="sel_item" value="{{c.sel_item}}" placeholder="例: li.review-item"></label>
<label>投稿者名<input name="sel_reviewer" value="{{c.sel_reviewer}}"></label>
<label>星評価の要素<input name="sel_rating" value="{{c.sel_rating}}"></label>
<label>星評価の抽出正規表現（1〜5を1グループ目に）<input name="rating_regex" value="{{c.rating_regex}}" placeholder="例: 総合\\s*([1-5])"></label>
<label>本文<input name="sel_comment" value="{{c.sel_comment}}"></label>
<label>詳細/返信ページへのリンク<input name="sel_link" value="{{c.sel_link}}"></label></fieldset>
<fieldset><legend>返信</legend>
<label>返信テキストエリア<input name="sel_reply_textarea" value="{{c.sel_reply_textarea}}"></label>
<label>送信ボタン<input name="sel_reply_submit" value="{{c.sel_reply_submit}}"></label>
<label>確認画面の確定ボタン（あれば）<input name="sel_reply_confirm" value="{{c.sel_reply_confirm}}"></label></fieldset>
<button style="margin-top:16px;font-size:16px">保存</button></form>
"""
@reviews_bp.route("/hp_settings")
def hp_settings():
    return render_template_string(_HP_TPL, c=_hp_load())
