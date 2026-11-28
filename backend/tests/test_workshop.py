"""跨工位制作与装盘工作区场景测试。

覆盖题面演示点：
- 主件 8 分钟 / 配件 2 分钟两种开做时机（提前备料 vs 倒排）的跨工位时间图；
- 配件工位第 6-8 分钟停用：提前方案仍按时、倒排被推迟且都校验等待上限；
- 主件晚完不能装盘、配件等待超时报废并生成补做、补做入库后再装盘；
- 争同一配件（行锁下一件不能进两盘）、完成回执重传幂等；
- 订单取消/撤行不复活已耗原料、批号不跨订单合锅；
- 装盘失败登记已用/未用，未用退回复核，不一次回滚抹掉实物消耗。
"""
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import ComponentBatch
from tests.conftest import advance, confirm_round, h, make_session

SPEC = {
    "MP07": {"辣度": "微辣", "份量": "标准份"},
    "TC08": {"口味": "原味", "份量": "标准份"},
}


def order_mp07(client, qty=1, policy="batch"):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "MP07", "spec": SPEC["MP07"], "qty": qty},
    ], policy=policy)
    return s, rnd


def timeline(client, token, session_id):
    r = client.get(f"/api/workshop/timeline?session_id={session_id}", headers=h(token))
    assert r.status_code == 200, r.text
    return r.json()


def job(tl, wi_code, comp):
    return next(j for j in tl["jobs"]
                if j["work_item_code"] == wi_code and j["component_code"] == comp)


def start_job(client, token, job_id, key=None):
    return client.post("/api/workshop/jobs/start", json={"job_ids": [job_id]},
                       headers=h(token, key))


def complete_job(client, token, job_id, key=None):
    return client.post("/api/workshop/jobs/complete", json={"job_ids": [job_id]},
                       headers=h(token, key))


def bench_one(client, token, item_id):
    return client.get(f"/api/workshop/bench/{item_id}", headers=h(token)).json()


def comp(bench, code):
    return next(c for c in bench["components"] if c["component_code"] == code)


# ---------------- 题面时间图：提前备料 ----------------

def test_mp07_early_schedule_finishes_at_minute_9(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    main_j = job(tl, wi["code"], "MP07-MAIN")
    side_j = job(tl, wi["code"], "MP07-SIDE")

    # t=0 两工位同时开做
    assert start_job(client, hot, main_j["id"]).status_code == 200
    assert start_job(client, stm, side_j["id"]).status_code == 200

    # 第 2 分钟配件做好，入批号持有，主件仍欠件 → 不可装盘
    advance(client, 120)
    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is False
    side = comp(b, "MP07-SIDE")
    main = comp(b, "MP07-MAIN")
    assert side["available_free"] == 1 and side["shortage"] == 0
    assert side["wait_remaining"] == 480  # 120 做好，可等 480
    assert main["shortage"] == 1 and main["earliest_ready_eta"] == 480

    # 第 8 分钟主件做好，齐套可装盘
    advance(client, 360)
    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is True
    assert b["plate_seconds"] == 60 and b["deadline_seconds"] == 720
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "plate-early"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "success" and body["finished_at"] == 540  # 480+60，第 9 分钟
    assert len(body["used"]) == 2  # 主配件同时领齐

    # 整份转为做好待传；批号已用尽
    detail = client.get(f"/api/sessions/{s['id']}").json()
    item = next(i for i in detail["not_received"] if i["code"] == wi["code"])
    assert item["status"] == "ready" and item["plated_at"] == 540
    batches = client.get("/api/workshop/batches", headers=h(hot)).json()
    assert all(b["remaining_qty"] == 0 for b in batches if b["component_code"].startswith("MP07"))


# ---------------- 题面时间图：倒排无等待 ----------------

def test_mp07_backward_schedule_side_waits_zero(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    main_j = job(tl, wi["code"], "MP07-MAIN")
    side_j = job(tl, wi["code"], "MP07-SIDE")

    start_job(client, hot, main_j["id"])          # 主件 t=0 开做，第 8 分钟好
    advance(client, 360)                          # 第 6 分钟
    start_job(client, stm, side_j["id"])          # 配件倒排，第 6 分钟开做
    advance(client, 120)                          # 第 8 分钟两者同时好

    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is True
    side = comp(b, "MP07-SIDE")
    assert side["wait_remaining"] == 480          # 刚做好，无实际等待
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "plate-back"))
    assert r.json()["status"] == "success" and r.json()["finished_at"] == 540


# ---------------- 工位停用：提前方案不受影响 ----------------

def test_downtime_early_plan_unaffected(client, tokens):
    hot, stm, mgr = tokens["chef_hot"], tokens["chef_stm"], tokens["manager"]
    # 经理设置 STM 工位第 6-8 分钟（360-480）停用
    r = client.post("/api/workshop/downtimes",
                    json={"station": "STM", "start_at": 360, "end_at": 480, "reason": "蒸柜检修"},
                    headers=h(mgr, "dt-1"))
    assert r.status_code == 200

    # 提前方案：配件 t=0 已开做，停用不影响在制，第 8 分钟照常齐套装盘
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    tl = timeline(client, hot, s["id"])
    main_j, side_j = job(tl, wi["code"], "MP07-MAIN"), job(tl, wi["code"], "MP07-SIDE")
    start_job(client, hot, main_j["id"])
    start_job(client, stm, side_j["id"])
    advance(client, 480)
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "p1"))
    assert r.json()["status"] == "success" and r.json()["finished_at"] == 540


# ---------------- 工位停用：倒排被推迟，须检查等待上限与整菜截止 ----------------

def test_downtime_backward_schedule_delayed(client, tokens):
    hot, stm, mgr = tokens["chef_hot"], tokens["chef_stm"], tokens["manager"]
    r = client.post("/api/workshop/downtimes",
                    json={"station": "STM", "start_at": 360, "end_at": 480, "reason": "蒸柜检修"},
                    headers=h(mgr, "dt-2"))
    assert r.status_code == 200

    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    tl = timeline(client, hot, s["id"])
    main_j, side_j = job(tl, wi["code"], "MP07-MAIN"), job(tl, wi["code"], "MP07-SIDE")
    start_job(client, hot, main_j["id"])   # 主件 t=0 开做
    advance(client, 360)                   # 第 6 分钟
    r = start_job(client, stm, side_j["id"])  # 撞上停用
    assert r.status_code == 409 and "停用" in r.json()["detail"]
    advance(client, 120)                   # 第 8 分钟停用结束
    assert start_job(client, stm, side_j["id"]).status_code == 200  # 8-10 分钟制作
    advance(client, 120)                   # 第 10 分钟配件好
    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is True
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "p2"))
    # 第 10 分钟装盘，第 11 分钟（660s）完成，仍在第 12 分钟（720s）截止内
    assert r.json()["status"] == "success" and r.json()["finished_at"] == 660
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["sim_now"] == 600 and 660 <= 720


# ---------------- 主件晚完：欠件不可装盘，不产生实物消耗 ----------------

def test_main_late_plating_blocked_without_consumption(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    side_j = job(tl, wi["code"], "MP07-SIDE")
    start_job(client, stm, side_j["id"])
    advance(client, 120)

    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is False and comp(b, "MP07-MAIN")["shortage"] == 1
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "fail-1"))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "failed" and body["used"] == []
    assert any(x["component_code"] == "MP07-MAIN" for x in body["shortage"])

    # 配件批号余量原样保留，未被失败装盘吃掉
    batches = [x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
               if x["component_code"] == "MP07-SIDE" and x["line_id"] == rnd["lines"][0]["id"]]
    assert batches and batches[0]["remaining_qty"] == 1 and batches[0]["reserved_qty"] == 0


# ---------------- 配件等待超时：报废 + 补做，原料不回库 ----------------

def test_side_timeout_scrap_creates_rework_then_replate(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    line_id = rnd["lines"][0]["id"]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    main_j, side_j = job(tl, wi["code"], "MP07-MAIN"), job(tl, wi["code"], "MP07-SIDE")
    start_job(client, hot, main_j["id"])
    start_job(client, stm, side_j["id"])
    advance(client, 120)  # 第 2 分钟配件先做好，批号截止 120+480=600
    advance(client, 360)  # 第 8 分钟主件做好

    dish_before = next(d for d in client.get("/api/dishes").json() if d["code"] == "MP07")
    advance(client, 120)  # 到 600，配件超过等待上限
    dish_after = next(d for d in client.get("/api/dishes").json() if d["code"] == "MP07")
    assert dish_after["consumed"] == dish_before["consumed"] == 1  # 报废不返库存

    side_batches = [x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
                    if x["component_code"] == "MP07-SIDE" and x["line_id"] == line_id]
    assert side_batches[0]["status"] == "scrapped"
    reworks = client.get("/api/workshop/reworks", headers=h(stm)).json()
    rw = next(x for x in reworks if x["component_code"] == "MP07-SIDE" and x["status"] == "open")
    disposals = client.get("/api/disposals", headers=h(tokens["manager"])).json()
    assert any(t["reason"] == "component_scrapped" and t["batch_code"] == side_batches[0]["code"]
               for t in disposals)

    # 齐套台显示配件欠件
    b = bench_one(client, hot, wi["id"])
    assert comp(b, "MP07-SIDE")["shortage"] == 1

    # 蒸炖工位承接补做：生成补做任务，开做、到时自动做好、新批号入库，补做单完成
    r = client.post("/api/workshop/reworks/start", json={"rework_id": rw["id"]},
                    headers=h(stm, "rw-start"))
    assert r.status_code == 200
    rw_job_id = r.json()["job_id"]
    assert start_job(client, stm, rw_job_id).status_code == 200
    advance(client, 120)
    reworks = client.get("/api/workshop/reworks", headers=h(stm)).json()
    assert next(x for x in reworks if x["id"] == rw["id"])["status"] == "done"
    new_batch = next(x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
                     if x["component_code"] == "MP07-SIDE" and x["line_id"] == line_id
                     and x["status"] == "held")
    assert new_batch["origin_rework_id"] == rw["id"]

    # 补齐后装盘成功并出餐
    assert bench_one(client, hot, wi["id"])["plateable"] is True
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "plate-rw"))
    assert r.json()["status"] == "success"
    # 补做不额外消耗可售额度
    dish_final = next(d for d in client.get("/api/dishes").json() if d["code"] == "MP07")
    assert dish_final["consumed"] == 1


# ---------------- 争同一配件：一件不能进两盘（真实并发） ----------------

def test_two_plates_compete_for_same_component_stock(client, tokens):
    s, rnd = order_mp07(client, qty=2)
    line = rnd["lines"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    main_jobs = [j for j in tl["jobs"] if j["component_code"] == "MP07-MAIN"]
    side_jobs = [j for j in tl["jobs"] if j["component_code"] == "MP07-SIDE"]
    for j in main_jobs:
        start_job(client, hot, j["id"])
    for j in side_jobs:
        start_job(client, stm, j["id"])
    advance(client, 480)

    # 两份的配件合并为一个批号持有 2 件；逐盘领用，第一盘后余量恰够第二盘
    wi1, wi2 = line["items"][0]["id"], line["items"][1]["id"]
    r1 = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi1},
                     headers=h(hot, "pl-1"))
    r2 = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi2},
                     headers=h(hot, "pl-2"))
    assert r1.json()["status"] == "success" and r2.json()["status"] == "success"
    side_batches = [x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
                    if x["component_code"] == "MP07-SIDE" and x["line_id"] == line["id"]]
    assert sum(x["remaining_qty"] for x in side_batches) == 0  # 两件各进一盘，无重复

    # 同一整份并发重复杂盘：行锁下恰好一次成功，另一次 409
    s2, rnd2 = order_mp07(client)
    wid = rnd2["lines"][0]["items"][0]["id"]
    tl2 = timeline(client, hot, s2["id"])
    for j in tl2["jobs"]:
        tok = hot if j["station"] == "HOT" else stm
        start_job(client, tok, j["id"])
    advance(client, 480)

    def attempt():
        with TestClient(app) as c:
            r = c.post("/api/workshop/plating/attempt", json={"work_item_id": wid},
                       headers={"Authorization": f"Bearer {hot}"})
            return r.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(codes) == [200, 409]


# ---------------- 每份需 2 配件的欠件与可装盘数 ----------------

def test_tc08_requires_two_side_per_plate(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "TC08", "spec": SPEC["TC08"], "qty": 1},
    ])
    wi = rnd["lines"][0]["items"][0]
    hot, cld = tokens["chef_hot"], tokens["chef_cld"]
    tl = timeline(client, hot, s["id"])
    main_j = job(tl, wi["code"], "TC08-MAIN")
    side_j = job(tl, wi["code"], "TC08-SIDE")
    assert side_j["qty_per_plate"] == 2

    start_job(client, hot, main_j["id"])
    start_job(client, cld, side_j["id"])
    advance(client, 90)  # 仅配件好（2 件），主件欠
    b = bench_one(client, hot, wi["id"])
    assert comp(b, "TC08-SIDE")["available_free"] == 2 and b["plateable"] is False
    advance(client, 210)  # 主件好（300s）
    b = bench_one(client, hot, wi["id"])
    assert b["plateable"] is True
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "tc-plate"))
    assert r.json()["status"] == "success"
    used_side = next(u for u in r.json()["used"] if u["component"] == "TC08-SIDE")
    assert used_side["qty"] == 2


# ---------------- 回执重传幂等 ----------------

def test_job_repost_idempotent_no_duplicate(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot = tokens["chef_hot"]
    tl = timeline(client, hot, s["id"])
    main_j = job(tl, wi["code"], "MP07-MAIN")

    r1 = start_job(client, hot, main_j["id"], key="same-start-key")
    r2 = start_job(client, hot, main_j["id"], key="same-start-key")
    assert r1.status_code == 200 and r2.status_code == 200
    db = SessionLocal()
    from app.models import ComponentJob, EventLog
    assert db.query(ComponentJob).filter(ComponentJob.id == main_j["id"]).count() == 1
    started_events = db.query(EventLog).filter(EventLog.kind == "component.started").count()
    db.close()

    # 不带幂等键的刷新重发：状态去重，进 skipped
    r3 = start_job(client, hot, main_j["id"])
    assert r3.status_code == 200 and r3.json()["skipped"][0]["code"] == main_j["code"]
    db = SessionLocal()
    assert db.query(EventLog).filter(EventLog.kind == "component.started").count() == started_events
    db.close()


# ---------------- 批号不跨订单合锅 ----------------

def test_batch_scoped_to_order_no_shared_pot(client, tokens):
    s_a, rnd_a = order_mp07(client)
    wi_a = rnd_a["lines"][0]["items"][0]
    s_b, rnd_b = order_mp07(client)
    wi_b = rnd_b["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]

    # 只把 A 桌的主配件做齐
    tl_a = timeline(client, hot, s_a["id"])
    for j in tl_a["jobs"]:
        tok = hot if j["station"] == "HOT" else stm
        start_job(client, tok, j["id"])
    advance(client, 480)
    assert bench_one(client, hot, wi_a["id"])["plateable"] is True

    # B 桌什么都没做：即使 A 桌有同组件批号，B 桌齐套台余量仍为 0、不可装盘
    b_b = bench_one(client, hot, wi_b["id"])
    assert b_b["plateable"] is False
    assert all(c["available_free"] == 0 for c in b_b["components"])
    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi_b["id"]},
                    headers=h(hot, "b-fail"))
    assert r.json()["status"] == "failed"


# ---------------- 取消/撤行：已耗不复活、不回库 ----------------

def test_cancel_before_start_releases_and_withdraw_keeps_consumed(client, tokens):
    # 未开做整行退单：释放预留，组件任务取消
    s, rnd = order_mp07(client)
    line = rnd["lines"][0]
    before = next(d for d in client.get("/api/dishes").json() if d["code"] == "MP07")
    r = client.post(f"/api/lines/{line['id']}/cancel")
    assert r.status_code == 200
    after = next(d for d in client.get("/api/dishes").json() if d["code"] == "MP07")
    assert after["reserved"] == before["reserved"] - 1 and after["consumed"] == 0
    tl = timeline(client, tokens["manager"], s["id"])
    assert all(j["status"] == "cancelled" for j in tl["jobs"])

    # 开做后撤行：组件批号报废不回库、不补做，耗用数保持
    s2, rnd2 = order_mp07(client)
    wi2 = rnd2["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl2 = timeline(client, hot, s2["id"])
    for j in tl2["jobs"]:
        tok = hot if j["station"] == "HOT" else stm
        start_job(client, tok, j["id"])
    advance(client, 120)  # 配件已入批号
    consumed_before = next(d for d in client.get("/api/dishes").json()
                           if d["code"] == "MP07")["consumed"]
    r = client.post(f"/api/lines/{rnd2['lines'][0]['id']}/withdraw", headers=h(tokens["manager"]))
    assert r.status_code == 200
    consumed_after = next(d for d in client.get("/api/dishes").json()
                          if d["code"] == "MP07")["consumed"]
    assert consumed_after == consumed_before == 1  # 耗用不回库
    # 撤行不产生补做单
    assert client.get("/api/workshop/reworks", headers=h(hot)).json() == []
    side_batch = next(x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
                      if x["component_code"] == "MP07-SIDE" and x["line_id"] == rnd2["lines"][0]["id"])
    assert side_batch["status"] == "scrapped"

    # 处置事项确认完，轮次结束
    tasks = client.get("/api/disposals", headers=h(tokens["manager"])).json()
    for t in [t for t in tasks if t["status"] == "open" and t["session_code"] == s2["code"]]:
        client.post(f"/api/disposals/{t['id']}/confirm", json={"note": "撤行处理"},
                    headers=h(tokens["manager"]))
    detail = client.get(f"/api/sessions/{s2['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"


# ---------------- 装盘失败部分领用 → 退回复核，不抹实物 ----------------

def test_plating_overdue_held_then_return_review(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot, stm, mgr = tokens["chef_hot"], tokens["chef_stm"], tokens["manager"]
    tl = timeline(client, hot, s["id"])
    for j in tl["jobs"]:
        tok = hot if j["station"] == "HOT" else stm
        start_job(client, tok, j["id"])
    advance(client, 480)  # 主配件批号均 held 可装盘

    # 人为把配件批号等待截止调到过去，模拟领件后发现超时：装盘失败但已实物锁定
    db = SessionLocal()
    side_batch = db.query(ComponentBatch).filter(
        ComponentBatch.component_code == "MP07-SIDE",
        ComponentBatch.line_id == rnd["lines"][0]["id"],
    ).one()
    side_batch.wait_deadline = 1
    db.commit()
    db.close()

    r = client.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]},
                    headers=h(hot, "overdue-plate"))
    body = r.json()
    assert body["status"] == "failed" and body.get("needs_return_review") is True
    assert len(body["used"]) == 2  # 主配件都已实物领出锁定

    # 待退回复核出现该记录；批号被锁定，未复核前余量不变、reserved 占用
    pending = client.get("/api/workshop/plating/returns", headers=h(mgr)).json()
    rec = next(x for x in pending if x["code"] == body["record_code"])
    assert any(u["status"] == "held" for u in rec["usages"])
    db = SessionLocal()
    locked = db.query(ComponentBatch).filter(ComponentBatch.id == side_batch.id).one()
    assert locked.reserved_qty >= 1 and locked.remaining_qty >= 1
    db.close()

    # 经理复核：未用实物退回批号，reserved 释放、remaining 回补；不是一次回滚抹消耗
    r = client.post("/api/workshop/plating/returns/review",
                    json={"record_id": rec["id"]}, headers=h(mgr, "review-1"))
    assert r.status_code == 200
    returned = {u["component"]: u["qty"] for u in r.json()["returned"]}
    assert returned.get("MP07-SIDE") == 1 and returned.get("MP07-MAIN") == 1
    db = SessionLocal()
    locked = db.query(ComponentBatch).filter(ComponentBatch.id == side_batch.id).one()
    assert locked.reserved_qty == 0 and locked.remaining_qty == 1 and locked.status == "held"
    db.close()
    # 复核后不再出现在待办
    assert client.get("/api/workshop/plating/returns", headers=h(mgr)).json() == []


# ---------------- 扫码查批 + 手工报废 ----------------

def test_scan_batch_and_manual_scrap(client, tokens):
    s, rnd = order_mp07(client)
    wi = rnd["lines"][0]["items"][0]
    hot, stm = tokens["chef_hot"], tokens["chef_stm"]
    tl = timeline(client, hot, s["id"])
    side_j = job(tl, wi["code"], "MP07-SIDE")
    start_job(client, stm, side_j["id"])
    advance(client, 120)
    batch = next(x for x in client.get("/api/workshop/batches", headers=h(hot)).json()
                 if x["component_code"] == "MP07-SIDE" and x["line_id"] == rnd["lines"][0]["id"])

    # 扫码：按批号查实物
    r = client.get(f"/api/workshop/batches/{batch['code']}", headers=h(hot))
    assert r.status_code == 200 and r.json()["remaining_qty"] == 1

    # 手工报废：留去向、出补做
    r = client.post("/api/workshop/batches/scrap",
                    json={"batch_code": batch["code"], "reason": "跌落污染"},
                    headers=h(hot, "scrap-1"))
    assert r.status_code == 200 and r.json()["scrapped_qty"] == 1
    assert len(r.json()["rework_codes"]) == 1
    again = client.post("/api/workshop/batches/scrap",
                        json={"batch_code": batch["code"], "reason": "再报废"},
                        headers=h(hot, "scrap-2"))
    assert again.status_code == 409  # 已报废不能重复
