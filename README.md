# 盐田晒卤结晶台（27-saltbrine）

**所属领域**：其它垂类 · 盐业晒卤结晶与堆坨发运

## 主链路

纳潮池账登记 → 蒸发池卤度采集 → 卤度快照封存 → 结晶出盐分级 → 堆坨入库 → 发运扣坨余盐

## 技术栈

- FastAPI + SQLite（`SALTBRINE_DB`）
- Vue 3 CDN 多页前台（全中文）
- 单服务 Docker，端口 **13140**

## 一键起栈

```bash
cd projects/27-saltbrine
docker compose up -d --build
```

浏览器访问 `http://127.0.0.1:13119/login`

## 本地开发

```bash
pip install -r requirements.txt
set SALTBRINE_DB=data/saltbrine.db
uvicorn app:app --host 127.0.0.1 --port 13140
pytest
```

## 账号

| 账号 | 口令 | 权限 |
|------|------|------|
| salter | brine-demo | 写 |
| viewer | brine-demo | 只读 |

## 空桩

- `backend/refract_stub.py` 外置折光盐度计
- `backend/humidity_stub.py` 滩面湿度仪

未接通时禁止用缓存顶替 live 读数。

## 后端模块

`store` `identity` `mutex` `policy` `tide_flow` `evaporate_flow` `brine_seal_flow` `crystal_flow` `mound_flow` `ship_flow` `refract_stub` `humidity_stub` `chronicle`

## saltbrine-09 堆坨入库缺封存卤度联检

正确性口径（甲、乙统一，不混用）：

- 甲：堆坨正式入库与封存卤度快照绑定捆进同一数据库事务（`BEGIN IMMEDIATE`），缺快照则失败且正式入库零增。
- 乙：缺封存/缺联检只许影子堆坨草案并打印拒条，卤度齐套、联检过闸后原子升正，升正前正式入库区零改。
- 联检灯由规则服务同源裁决（`BrinePolicy.evaluate_joint_check`），盐田首页与堆坨页共用 `/api/mound/joint-lamps`，禁止单点假绿。
- 铜铃未满三下扫码枪锁死、门禁不放行；强制解锁须留审计；新漆未干、歇日计划缺联检章、缺班长签收、借用邻垛联检牌/拓印一律 409。
- 蒸发旁证条不得当封存快照主键；结晶分级旁证不得代替联检放行；盐仓持久服务只见证意图，不存在无快照放行开关或旁路写正式方法。

新增接口：`GET /api/mound/joint-lamps`、`GET /api/mound/shadow`、`GET /api/mound/reject-chits`、`POST /api/mound/joint-check/register`、`POST /api/mound/shadow/{id}/promote`、`POST /api/mound/scanner/force-unlock`。

测试：`tests/sb_f09_mound_seal_jia.py`、`tests/sb_f09_mound_lamp_yi.py`、`tests/sb_f09_mound_race.py`；并发脚本 `race_sb_f09_mound_seal.py`。
