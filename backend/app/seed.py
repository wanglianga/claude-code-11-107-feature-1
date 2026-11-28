import json

from sqlalchemy import select

from .clock import get_now
from .database import session_scope
from .models import Dish, RecipeComponent, Staff

# 每份菜：station 为主工位；plate_seconds 装盘耗时；deadline_seconds 整菜最迟完成（0=不限）
DISHES = [
    {
        "code": "XH01",
        "name": "星焰小炒皇",
        "station": "HOT",
        "cook_seconds": 480,
        "max_wait_seconds": 600,
        "daily_total": 3,
        "price": 4800,
        "spec_options": {"辣度": ["微辣", "标准辣", "加倍辣"], "份量": ["标准份"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    {
        "code": "JD02",
        "name": "翡翠水晶饺",
        "station": "STM",
        "cook_seconds": 120,
        "max_wait_seconds": 600,
        "daily_total": 5,
        "price": 2600,
        "spec_options": {"蘸料": ["姜醋", "红油"], "份量": ["标准份", "加量份"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    {
        "code": "TL03",
        "name": "铁板黑椒牛柳",
        "station": "HOT",
        "cook_seconds": 420,
        "max_wait_seconds": 480,
        "daily_total": 2,
        "price": 6800,
        "spec_options": {"熟度": ["七分熟", "全熟"], "辣度": ["不辣", "微辣"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    {
        "code": "SH04",
        "name": "山泉老火汤",
        "station": "STM",
        "cook_seconds": 600,
        "max_wait_seconds": 900,
        "daily_total": 4,
        "price": 3200,
        "spec_options": {"咸淡": ["清淡", "标准"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    {
        "code": "BG05",
        "name": "冰霜鲜果杯",
        "station": "CLD",
        "cook_seconds": 60,
        "max_wait_seconds": 300,
        "daily_total": 6,
        "price": 1800,
        "spec_options": {"甜度": ["三分糖", "标准糖"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    {
        "code": "DH06",
        "name": "招牌手作豆花",
        "station": "CLD",
        "cook_seconds": 90,
        "max_wait_seconds": 240,
        "daily_total": 4,
        "price": 1500,
        "spec_options": {"配料": ["红豆", "珍珠", "两者都要"]},
        "plate_seconds": 0,
        "deadline_seconds": 0,
    },
    # —— 跨工位主配件工艺菜 ——
    {
        "code": "MP07",
        "name": "双拼海味盏",
        "station": "HOT",
        "cook_seconds": 480,          # 以主件耗时为整菜参考
        "max_wait_seconds": 600,
        "daily_total": 4,
        "price": 8800,
        "spec_options": {"辣度": ["不辣", "微辣"], "份量": ["标准份"]},
        "plate_seconds": 60,          # 装盘 1 分钟
        "deadline_seconds": 720,      # 整菜最迟第 12 分钟完成
    },
    {
        "code": "TC08",
        "name": "团圆双味塔",
        "station": "HOT",
        "cook_seconds": 300,
        "max_wait_seconds": 480,
        "daily_total": 3,
        "price": 5800,
        "spec_options": {"口味": ["原味", "椒盐"], "份量": ["标准份"]},
        "plate_seconds": 60,
        "deadline_seconds": 600,
    },
]

# 多组件菜谱：主件/配件各自工位、耗时、每份用量、做好后允许等待
RECIPES = {
    "MP07": [
        {"component_code": "MP07-MAIN", "component_name": "海味主件", "role": "main",
         "station": "HOT", "cook_seconds": 480, "qty_per_plate": 1, "max_wait_seconds": 600, "seq": 1},
        {"component_code": "MP07-SIDE", "component_name": "时蔬配件", "role": "side",
         "station": "STM", "cook_seconds": 120, "qty_per_plate": 1, "max_wait_seconds": 480, "seq": 2},
    ],
    "TC08": [
        {"component_code": "TC08-MAIN", "component_name": "塔座主件", "role": "main",
         "station": "HOT", "cook_seconds": 300, "qty_per_plate": 1, "max_wait_seconds": 480, "seq": 1},
        {"component_code": "TC08-SIDE", "component_name": "双色冷配", "role": "side",
         "station": "CLD", "cook_seconds": 90, "qty_per_plate": 2, "max_wait_seconds": 300, "seq": 2},
    ],
}

STAFF = [
    ("chef_hot", "123456", "贺灶", "chef", "HOT"),
    ("chef_hot2", "123456", "侯焱", "chef", "HOT"),
    ("chef_stm", "123456", "沈蒸", "chef", "STM"),
    ("chef_cld", "123456", "梁凉", "chef", "CLD"),
    ("runner_a", "123456", "阮传", "runner", None),
    ("runner_b", "123456", "饶达", "runner", None),
    ("manager", "123456", "管掌柜", "manager", None),
]


def _recipe_for(d: dict) -> list[dict]:
    """多组件菜取显式菜谱；普通菜派生单一主件组件，复用原工位/耗时/等待规则。"""
    if d["code"] in RECIPES:
        return RECIPES[d["code"]]
    return [{
        "component_code": f'{d["code"]}-MAIN',
        "component_name": d["name"],
        "role": "main",
        "station": d["station"],
        "cook_seconds": d["cook_seconds"],
        "qty_per_plate": 1,
        "max_wait_seconds": d["max_wait_seconds"],
        "seq": 1,
    }]


def seed():
    with session_scope() as db:
        if db.scalar(select(Dish).limit(1)) is None:
            for d in DISHES:
                db.add(
                    Dish(
                        code=d["code"],
                        name=d["name"],
                        station=d["station"],
                        cook_seconds=d["cook_seconds"],
                        max_wait_seconds=d["max_wait_seconds"],
                        daily_total=d["daily_total"],
                        reserved=0,
                        consumed=0,
                        price=d["price"],
                        spec_options=json.dumps(d["spec_options"], ensure_ascii=False),
                        plate_seconds=d.get("plate_seconds", 0),
                        deadline_seconds=d.get("deadline_seconds", 0),
                    )
                )
            db.flush()

        # 菜谱组件：仅在空表时写入，避免重复
        if db.scalar(select(RecipeComponent).limit(1)) is None:
            for d in DISHES:
                for rc in _recipe_for(d):
                    db.add(RecipeComponent(dish_code=d["code"], **rc))

        existing = {s.username for s in db.scalars(select(Staff)).all()}
        for username, pw, name, role, station in STAFF:
            if username not in existing:
                db.add(
                    Staff(
                        username=username,
                        password=pw,
                        name=name,
                        role=role,
                        station=station,
                    )
                )
        get_now(db)
