"""跨工位制作与装盘工作区在线端到端冒烟。

目标地址取环境变量 BASE（默认 http://127.0.0.1:8000）。
演示：双组件菜 MP07（主件 HOT 8 分钟 / 配件 STM 2 分钟 / 装盘 1 分钟 / 配件可等 8 分钟 / 整菜第 12 分钟截止）。
"""
import os
import sys
import httpx

BASE = os.getenv("BASE", "http://127.0.0.1:8000")
c = httpx.Client(base_url=BASE, timeout=10)


def check(name, cond, detail=""):
    print(("  ✅" if cond else "  ❌"), name, detail)
    if not cond:
        check.failed += 1
check.failed = 0


def login(u):
    r = c.post("/api/auth/login", json={"username": u, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


H = {"Content-Type": "application/json"}


def auth(token):
    h = dict(H)
    h.update(token)
    return h


print("== 1. 开桌次并点双组件菜 MP07，确认后生成跨工位组件任务 ==")
s = c.post("/api/sessions", json={"physical_table_no": "WS-1"}).json()
r = c.post(f"/api/sessions/{s['id']}/confirm", json={
    "dispatch_policy": "batch",
    "lines": [{"dish_code": "MP07", "spec": {"辣度": "微辣", "份量": "标准份"}, "qty": 1}],
})
assert r.status_code == 200, r.text
rnd = r.json()
wi = rnd["lines"][0]["items"][0]
dish = next(d for d in c.get("/api/dishes").json() if d["code"] == "MP07")
check("MP07 是多组件菜且装盘 60s/截止 720s",
      dish["multi_component"] and dish["plate_seconds"] == 60 and dish["deadline_seconds"] == 720)
check("菜谱含主件 HOT 与配件 STM",
      {x["station"] for x in dish["components"]} == {"HOT", "STM"})

hot, stm, mgr = login("chef_hot"), login("chef_stm"), login("manager")
ra = login("runner_a")
tl = c.get(f"/api/workshop/timeline?session_id={s['id']}", headers=hot).json()
jobs = {j["component_code"]: j for j in tl["jobs"]}
check("时间图含主配件两条跨工位任务",
      set(jobs) == {"MP07-MAIN", "MP07-SIDE"} and jobs["MP07-MAIN"]["station"] == "HOT")

print("== 2. t=0 两工位同时开做；配件第2分钟做好入批号，主件欠件不可装盘 ==")
c.post("/api/workshop/jobs/start", json={"job_ids": [jobs["MP07-MAIN"]["id"]]}, headers=hot)
c.post("/api/workshop/jobs/start", json={"job_ids": [jobs["MP07-SIDE"]["id"]]}, headers=stm)
c.post("/api/clock/advance", json={"seconds": 120})
bench = c.get(f"/api/workshop/bench/{wi['id']}", headers=hot).json()
side = next(x for x in bench["components"] if x["component_code"] == "MP07-SIDE")
main = next(x for x in bench["components"] if x["component_code"] == "MP07-MAIN")
check("配件持有1件、等待剩余480s", side["available_free"] == 1 and side["wait_remaining"] == 480)
check("主件欠1件、齐套台判定不可装盘", main["shortage"] == 1 and bench["plateable"] is False)
fail = c.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]}, headers=hot).json()
check("欠件装盘失败且不消耗实物", fail["status"] == "failed" and fail["used"] == [])

print("== 3. 工位停用：倒排开做被拦截（设置 STM 360-480 停用） ==")
c.post("/api/workshop/downtimes",
       json={"station": "STM", "start_at": 360, "end_at": 480, "reason": "蒸柜检修"}, headers=mgr)
c.post("/api/clock/advance", json={"seconds": 240})  # 到 360
# 新桌验证停用拦截
s2 = c.post("/api/sessions", json={"physical_table_no": "WS-2"}).json()
r2 = c.post(f"/api/sessions/{s2['id']}/confirm", json={
    "dispatch_policy": "batch",
    "lines": [{"dish_code": "MP07", "spec": {"辣度": "不辣", "份量": "标准份"}, "qty": 1}],
}).json()
wi2 = r2["lines"][0]["items"][0]
tl2 = c.get(f"/api/workshop/timeline?session_id={s2['id']}", headers=hot).json()
side2 = next(j for j in tl2["jobs"] if j["component_code"] == "MP07-SIDE")
r = c.post("/api/workshop/jobs/start", json={"job_ids": [side2["id"]]}, headers=stm)
check("停用期间开做被拒(409)", r.status_code == 409 and "停用" in r.json()["detail"])

print("== 4. 第8分钟主件做好，齐套装盘成功，第9分钟(540s)转待传并送达 ==")
c.post("/api/clock/advance", json={"seconds": 120})  # 到 480
bench = c.get(f"/api/workshop/bench/{wi['id']}", headers=hot).json()
check("主配件齐套可装盘", bench["plateable"] is True)
plate = c.post("/api/workshop/plating/attempt", json={"work_item_id": wi["id"]}, headers=hot).json()
check("装盘成功且同时领齐主配件、540s 完成",
      plate["status"] == "success" and plate["finished_at"] == 540 and len(plate["used"]) == 2)
board = c.get("/api/runner/board", headers=ra).json()
check("装盘后整份进入传菜屏可接手", any(i["id"] == wi["id"] for i in board["ready_to_take"]))
c.post("/api/runner/handover", json={"item_ids": [wi["id"]]}, headers=ra)
r = c.post("/api/runner/serve", json={"item_ids": [wi["id"]]}, headers=ra)
check("传菜员接手并确认到桌", r.status_code == 200 and len(r.json()["served"]) == 1)

print("== 5. 扫码查批 + 手工报废生成补做，原料不回库 ==")
# WS-2 的配件在停用结束后开做并做好，取得批号
c.post("/api/workshop/jobs/start", json={"job_ids": [side2["id"]]}, headers=stm)  # 480 开做
main2 = next(j for j in tl2["jobs"] if j["component_code"] == "MP07-MAIN")
c.post("/api/workshop/jobs/start", json={"job_ids": [main2["id"]]}, headers=hot)
c.post("/api/clock/advance", json={"seconds": 120})  # 到 600，配件做好
batches = c.get("/api/workshop/batches", headers=hot).json()
b2 = next(b for b in batches if b["line_id"] == r2["lines"][0]["id"]
          and b["component_code"] == "MP07-SIDE" and b["status"] == "held")
scan = c.get(f"/api/workshop/batches/{b2['code']}", headers=stm).json()
check("扫码按批号查到本厨房实物", scan["code"] == b2["code"] and scan["remaining_qty"] == 1)
consumed_before = next(d for d in c.get("/api/dishes").json() if d["code"] == "MP07")["consumed"]
scrap = c.post("/api/workshop/batches/scrap",
               json={"batch_code": b2["code"], "reason": "跌落污染"}, headers=stm).json()
check("报废留去向并生成补做单", scrap["scrapped_qty"] == 1 and len(scrap["rework_codes"]) == 1)
consumed_after = next(d for d in c.get("/api/dishes").json() if d["code"] == "MP07")["consumed"]
check("报废耗料不返库存", consumed_after == consumed_before)
rw = next(x for x in c.get("/api/workshop/reworks", headers=stm).json()
          if x["component_code"] == "MP07-SIDE" and x["status"] == "open")
started = c.post("/api/workshop/reworks/start", json={"rework_id": rw["id"]}, headers=stm).json()
check("补做单承接出新组件任务", started["job_code"].startswith("CJ-RW"))
c.post("/api/workshop/jobs/start", json={"job_ids": [started["job_id"]]}, headers=stm)
c.post("/api/clock/advance", json={"seconds": 120})  # 补做好，新批号入库
rw_done = next(x for x in c.get("/api/workshop/reworks", headers=stm).json() if x["id"] == rw["id"])
check("补做完成且补做不额外耗料", rw_done["status"] == "done" and
      next(d for d in c.get("/api/dishes").json() if d["code"] == "MP07")["consumed"] == consumed_after)

print()
print("RESULT:", "ALL PASS" if check.failed == 0 else f"{check.failed} FAILED")
sys.exit(1 if check.failed else 0)
