# 体育赛事编排调度服务

赛程主管、裁判组和代表队通过调度服务管理比赛项目、场次编排、成绩录入和排名计算，确保每个赛项的赛程不冲突、成绩可溯源。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 接力检录

代表队名册支持核定接力替补名单（`接力替补名单`、`接力候补名单`、`替补人数上限`）：常规替补与候补各不超过 2 人、合计不超过 4 人（与棒次数一致），登记与审核名册时核定，亦可经 `PUT /api/relay/rosters/{代表队}/substitutes` 核定；替补必须来自本队已审核的本赛项名单。运动员登记接力赛项后，登记接口在返回中附带关联的本场接力检录场次。

接力最多四个有效棒次，同一运动员不能同时占用两个棒次。检录流程：

```sh
curl -X PUT http://127.0.0.1:8000/api/relay/sessions/1/lineup -H 'Content-Type: application/json' -d '{"预报棒次":{"1":"甲一","2":"乙二","3":"丙三","4":"丁四"}}'
curl -X POST http://127.0.0.1:8000/api/relay/sessions/1/receipts -H 'Content-Type: application/json' -d '{"棒次":4,"运动员":"沈替补","类别":"常规替补"}'
curl -X POST http://127.0.0.1:8000/api/relay/receipts/{回执编号}/confirm
```

开具检录资格回执（候场条）时完成身份核验与资格核验；到检录入口 `confirm` 依次确认后生效，同一棒最终只有一名参赛人，被替换或被拒绝的回执均留痕可追溯（`GET /api/relay/sessions/{id}/receipts`）。交棒前每棒有一次改报机会；回执可被扣留（`hold`）并重送（`resend`），棒次已起跑后重送的迟到回执会被拒绝且不能换人。发令台经 `GET /api/relay/sessions/{id}/starter-sheet` 获取棒次表，按当前版本申请锁定棒次（`lock`），版本过期返回 HTTP 409；交棒时按起跑名单快照核对实跑人（`exchange`），检录席与发令台均可经 `GET /api/relay/sessions/{id}/legs/{棒次}/runner` 核对唯一实跑人。领队经 `GET /api/relay/sessions/{id}/substitutes` 查询未签到替补是否还可补位。
