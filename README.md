# 星越L车控桥 · geely-car-bridge

> 非官方的吉利汽车（星越L）车况查询、远程控车与每日自动签到桥接服务。
> 纯 Python 标准库实现，本机只监听 `127.0.0.1:8899`，通过自己的 Nginx + HTTPS 暴露给手机网页、**Siri 语音快捷指令** 和 Home Assistant。

> 📌 **测试车型**：**吉利 星越L 2024 款 长风版**。本项目仅在该车型上做过完整实测，**其他车型请自行测试**，详见 [适配车型](#适配车型)。

> ⚠️ **仅供个人自用、学习交流**：本项目对接的是吉利汽车官方 App 的私有接口，接口、字段和签名参数随时可能变化或失效；请只用于自己的车辆，不要用于他人车辆或商业用途。远程控车具有一定的安全风险，所有操作后果自负。

仓库里**不含任何个人敏感信息**：车牌、VIN、手机号、域名、登录 token / cookie、设备编号、签名盐值、API 密钥均已去除或改为环境变量占位符。

---

## 目录

- [适配车型](#适配车型)
- [它能做什么](#它能做什么)
- [架构与数据流](#架构与数据流)
- [目录结构](#目录结构)
- [运行文件（不进仓库，需自行准备）](#运行文件不进仓库需自行准备)
- [环境变量](#环境变量)
- [快速开始](#快速开始)
- [Siri 语音控制（重点）](#siri-语音控制重点)
- [手机车况页](#手机车况页)
- [接口一览与返回示例](#接口一览与返回示例)
- [每日自动签到规则](#每日自动签到规则)
- [Home Assistant / HomeKit 集成](#home-assistant--homekit-集成)
- [登录态维护与失效处理](#登录态维护与失效处理)
- [签名与协议细节](#签名与协议细节)
- [故障排查](#故障排查)
- [安全建议](#安全建议)
- [已知限制](#已知限制)
- [免责声明](#免责声明)

## 适配车型

| 车型 | 适配状态 | 实测情况 |
| --- | --- | --- |
| **吉利 星越L 2024 款 长风版** | ✅ 已实测 | 本项目的开发与验证车型：车况查询、锁车、解锁、手机车况页、Siri 快捷指令、Home Assistant 门锁实体、每日自动签到均已跑通；极速升温 / 降温指令可下发，但实测车端返回 `10035 执行失败`（见「已知限制」） |
| 其他吉利 / 领克 / 银河等车型 | ⚠️ 未验证，请自行测试 | 若同属 GRIC / TOC 接口体系，接口路径可能相近，但车况字段、控车服务代码、签到活动 `cId`、`x-data-sign` 盐值、`x-ca-key` / `appcode` 等常量与风控参数可能随品牌、车型、年款、App 版本不同，需要自行抓包核对并修改环境变量或代码 |

> **请注意**：本项目仅在 **星越L 2024 款 长风版** 上验证过，不对其他车型做开箱即用的保证。不同车型 / 年款 / 车机或 App 版本下，部分车况字段可能缺失（页面会忽略缺失项）、控车服务码（`RDL_2` / `RDU_2` / `ZAF` 等）或签到接口可能不同。**其他车型请自行测试，因车型差异导致的接口报错、控车失败、字段异常或账号风控等后果由使用者自行承担。**

## 它能做什么

| 场景 | 用法 |
| --- | --- |
| 对着手机/手表说话锁车 | 「嘿 Siri，锁车」→ Siri 快捷指令 POST `/geely/lock` |
| 解锁车辆 | 「嘿 Siri，解锁车辆」→ POST `/geely/unlock`（有确认弹窗） |
| 语音播报车况 | 「嘿 Siri，车况怎么样」→ GET `/geely/car.json`，取 `brief` 朗读 |
| 语音/手动签到 | 「嘿 Siri，每日签到」→ POST `/geely/sign` |
| 手机网页看车况 + 一键控制 | 浏览器打开 `/geely/car`（锁车 / 解锁 / 极速升温 / 极速降温 / 签到） |
| 每天自动签到不用管 | 服务内置后台线程，北京时间 00:10 后自动点赞 + 签到 |
| 接入家庭 App / HA 自动化 | Home Assistant 自定义 `lock` 实体（可再桥接到 HomeKit） |

车况数据包含：锁车状态、四门 + 后备箱 + 引擎盖、四窗 + 天窗 + 遮阳帘、四轮胎压/胎温、油量/续航、车内温度、电瓶电压、总里程、平均油耗、空调/前挡除霜/座椅加热通风/方向盘加热、发动机状态、保养提醒、GPS 位置（带高德地图链接）。

## 架构与数据流

```
┌──────────────────────┐      ┌───────────────────────────┐      ┌──────────────────────────┐
│ iPhone / Apple Watch │      │  Nginx (HTTPS, /geely/*)  │      │  geely-car-bridge        │
│  Siri / 快捷指令      │─────▶│  反代 → 127.0.0.1:8899     │─────▶│  server.py (stdlib HTTP) │
│  手机浏览器 /car      │      │  （可加你的登录页/访问控制）  │      │  token 鉴权 / 指令串行化   │
│  Home Assistant      │      └───────────────────────────┘      └───────────┬──────────────┘
└──────────────────────┘                                                     │
                                                                             ├─▶ GRIC 网关 (gric-hf-api / gric-api.geely.com)
                                                                             │    车况查询 / 锁车 RDL_2 / 解锁 RDU_2 / ZAF 极速控温
                                                                             ├─▶ app.geely.com
                                                                             │    签到状态 getSignMsg / 点赞 likeOrDisLike / 积分查询
                                                                             └─▶ api-gw-toc.geely.com (阿里云 API 网关)
                                                                                  签到提交 sign/risk（CA 签名 + x-data-sign）
```

本地状态文件：
- `state.json`（600 权限）：GRIC access/refresh token、`appSignSecret` 等，access token 剩余 <36 小时自动刷新并原子写回。
- `tsp_session.json`：签到会话（`token`、`txCookie`、`glUserId`、`deviceSN`）。
- `api_token.txt`（600）：自设 API 口令。
- `sign_state.json`：当天签到结果（`date/ok/attempts/lastAttempt/msg/at`）。

## 目录结构

```
geely-car-bridge/
├── server.py                 # 主服务（HTTP API + 车况解析 + 远程控制 + 自动签到 + 车况页）
├── Dockerfile                # 可选：容器化部署
├── docker-compose.yml        # 可选：docker compose 一键起服务
├── deploy/
│   └── nginx-geely.conf      # Nginx 反向代理片段（/geely/* → 127.0.0.1:8899）
├── ha/
│   └── custom_components/
│       └── geely_tsp_lock/   # Home Assistant 自定义门锁组件
└── README.md
```

## 运行文件（不进仓库，需自行准备）

以下文件包含你的个人登录态，放在 `server.py` 同目录（或通过环境变量指定路径），**不要提交到 Git**，`.gitignore` 已默认忽略：

| 文件 | 内容 | 来源 |
| --- | --- | --- |
| `state.json` | GRIC 登录态：`authorization`（JWT）、`refreshToken`、`accessExpiresTimestamp`、`refreshExpiresTimestamp`、`appSignSecret`、设备标识等 | 从官方 App 登录态导出 |
| `tsp_session.json` | 签到用会话：`token`（uspToken）、`txCookie`、`glUserId`、`deviceSN`、`ucRefreshToken` 等 | 从官方 App 会话文件导出 |
| `api_token.txt` | 自设 API 口令（`X-Auth-Token`），建议 32 位以上随机串（如 `openssl rand -hex 24`） | 自己生成 |
| `sign_state.json` | 自动签到运行状态 | 程序首次执行后自动生成 |

> `state.json` 的其余字段保持服务自动刷新后的原样即可，不要手工改动 token；`deviceSN` 需与 `tsp_session.json` 中的一致。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `GEELY_TSP_PORT` | `8899` | 本机监听端口（固定绑定 `127.0.0.1`） |
| `GEELY_TSP_STATE` | `./state.json` | GRIC 状态文件路径 |
| `GEELY_TSP_TOKEN_FILE` | `./api_token.txt` | API 口令文件路径 |
| `GEELY_TSP_SESSION` | `./tsp_session.json` | 签到会话文件路径 |
| `GEELY_TSP_SIGN_STATE` | `./sign_state.json` | 签到状态文件路径 |
| `GEELY_SIGN_SALT` | 空 | `x-data-sign` 签名盐值（app.geely.com 写接口用） |
| `GEELY_SIGN_CID` | 空 | 签到活动 `cId`（从官方 H5/App 提取） |
| `GEELY_CA_KEY` | 空 | 阿里云 API 网关 `x-ca-key` |
| `GEELY_CA_SECRET` | 空 | 阿里云 API 网关签名密钥 |
| `GEELY_CA_APPCODE` | `GEELY_APPCODE_MAIN` | 阿里云 API 网关 `x-ca-appcode` |
| `GEELY_HOME_COOKIE_VALUE` | 空 | 可选：门户登录 cookie 值，用于从个人导航页免 token 进入车况页；留空关闭 |

> 签名盐值 / cId / CA 密钥属于官方 App 的私有常量，仓库不提供，需要从自己的官方 App / H5 中提取；未配置时签到接口会返回明确的「缺少签到配置」提示，其余车况/控车功能不受影响。

## 快速开始

### 方式一：Docker（推荐）

```bash
# 1) 准备运行目录（state.json / tsp_session.json / api_token.txt 放这里）
mkdir -p /opt/geely-tsp && cd /opt/geely-tsp
#    cp 你的运行文件到这里；确认权限：
chmod 600 state.json tsp_session.json api_token.txt

# 2) 启动（--network host 使容器内 127.0.0.1:8899 即宿主机 127.0.0.1:8899）
docker run -d --name geely-tsp --network host --restart unless-stopped \
  -e GEELY_SIGN_SALT='...' -e GEELY_SIGN_CID='...' \
  -e GEELY_CA_KEY='...' -e GEELY_CA_SECRET='...' \
  -v /opt/geely-tsp:/app \
  python:3.12-slim python3 /app/server.py

# 3) 看日志确认启动
docker logs -f geely-tsp
```

也可用 `docker-compose.yml`：把 `server.py` 与运行文件放同一目录，`docker compose up -d`。

### 方式二：直接运行

```bash
cd geely-car-bridge
export GEELY_SIGN_SALT='...' GEELY_SIGN_CID='...' GEELY_CA_KEY='...' GEELY_CA_SECRET='...'
python3 server.py
```

要求 Python 3.9+，无第三方依赖。启动后会打印 `starting geely-tsp bridge on 127.0.0.1:8899`。

### 验证

```bash
curl -s http://127.0.0.1:8899/health
curl -s -H "X-Auth-Token: <api_token>" http://127.0.0.1:8899/shortcut/status
```

### 对外暴露（Nginx + HTTPS）

把 `deploy/nginx-geely.conf` 里的 `location = /geely/...` 片段放进你已有的 HTTPS `server { }` 中，把 `127.0.0.1:8899` 反代出去即可；建议配合已有登录页/访问控制，不要直接裸露接口。iOS 快捷指令建议用 HTTPS（自签证书需在手机上信任）。

## Siri 语音控制（重点）

原理：Siri 本身不会直接调 HTTP，需要先在「快捷指令」App 里创建快捷指令，再给每条快捷指令起一个名字（或在「嘿 Siri」里设置触发短语）。之后对 iPhone / Apple Watch / HomePod 说这个名字，就会执行对应操作并播报结果。

### 前置准备

1. 手机能访问你的 `https://<域名>/geely/...`（先浏览器验证 `/geely/car?token=<api_token>` 能打开车况页）。
2. 创建 6 条快捷指令，分别命名：
   - `锁车`、`解锁车辆`
   - `车况怎么样`（或“查看车况”）
   - `每日签到`
   - `极速升温`、`极速降温`

### 通用模板：锁车 / 解锁 / 签到 / 极速控温

以 `锁车` 为例，在「快捷指令」App 新建：

1. **获取 URL 内容**
   - URL：`https://<你的域名>/geely/lock`
   - 方法：`POST`
   - 头部：新增 `X-Auth-Token`，值填你的 `api_token`
   - 请求体：`无`
2. **获取词典值**（从上一步输出中取）：
   - 获取 `msg`（文本）
   - 可选：再取 `elapsedSec` 或 `ok` 用于判断
3. **显示通知**：文本填上一步的 `msg`（或直接用「朗读文本」）

其他指令只需换 URL 和方法：

| 快捷指令 | 方法 | URL | 语音说法示例 |
| --- | --- | --- | --- |
| 锁车 | POST | `https://<域名>/geely/lock` | “嘿 Siri，锁车” |
| 解锁车辆 | POST | `https://<域名>/geely/unlock` | “嘿 Siri，解锁车辆” |
| 每日签到 | POST | `https://<域名>/geely/sign` | “嘿 Siri，每日签到” |
| 极速升温 | POST | `https://<域名>/geely/act`（请求体 JSON：`{"action":"rapid_heat"}`，Content-Type `application/json`） | “嘿 Siri，极速升温” |
| 极速降温 | POST | `https://<域名>/geely/act`（请求体 JSON：`{"action":"rapid_cool"}`） | “嘿 Siri，极速降温” |
| 车况怎么样 | GET | `https://<域名>/geely/car.json` | “嘿 Siri，车况怎么样” |

解锁建议加一步「确认」或直接播报返回的 `msg`（返回里会包含提醒）。`/geely/unlock` 返回示例：

```json
{
  "ok": true,
  "action": "unlock",
  "locked": false,
  "msg": "解锁指令已执行（约1分钟未开门会自动回锁）",
  "result": {"ok": true, "service": "RDU_2", "sessionId": "...", "result": {"code": "RDU_2_1_1"}}
}
```

锁车成功返回示例：

```json
{
  "ok": true,
  "action": "lock",
  "locked": true,
  "msg": "锁车指令已执行",
  "result": {"ok": true, "service": "RDL_2", "sessionId": "...", "result": {"code": "RDL_2_1_1"}}
}
```

### 车况语音播报

`GET /geely/car.json` 返回完整 JSON，其中 `brief` 是已经拼好的一句话摘要（包含锁车状态、续航、油量、车内温度、电压等），适合直接朗读：

1. 「获取 URL 内容」：GET `https://<你的域名>/geely/car.json`，头部 `X-Auth-Token: <api_token>`
2. 「获取词典值」：取 `brief`
3. 「朗读文本」或「显示通知」：使用上一步结果

示例返回（数值为示例）：

```json
{
  "ok": true,
  "locked": true,
  "brief": "已闭锁，续航 468 km，油量 100%，车内 23.7°C",
  "fuel": {"rangeKm": 468, "levelPct": 100, "liters": 52.4, "avgConsumption": 8.6},
  "battery": {"voltage": 12.42},
  "climate": {"interiorTempC": 23.7},
  "updateTimeText": "2026-12-22 19:30:00",
  "ageSec": 32
}
```

> `brief` 由服务端拼好：锁车状态 + 续航 + 油量 + 车内温度，有车门/后备箱/引擎盖未关时追加「开启：主驾门、…」；完整字段（doors/windows/tyres/service/position 等）以实际返回为准。

### 让 Siri 直接应答的小技巧

- 在快捷指令里把「显示通知」换成「朗读文本」，可以说出完整一句车况；
- 说快捷指令名称前先打开一次，iOS 会提示“允许 Siri 使用此快捷指令”，点允许；
- 「嘿 Siri，锁车」首次可能弹确认，选择“总是允许”即可；
- 手表上需要同步快捷指令（Watch App → 快捷指令 → 显示在 Apple Watch 打开）。

### 返回的 JSON 字段速查

| 字段 | 说明 |
| --- | --- |
| `ok` | 是否成功（`true`/`false`），失败时看 `msg` |
| `msg` | 中文结果，直接给用户看/播报最合适 |
| `brief` | 车况一句话摘要（仅 `/geely/car.json`） |
| `result` | 控车指令原始返回（`service`、`sessionId`、车端结果码如 `RDL_2_1_1`） |
| `locked` | 是否已闭锁 |
| `updateTimeText` / `ageSec` | 车况快照时间 / 距现在多少秒 |

### 常见返回（Siri 播报内容）

- 锁车：`锁车指令已执行`
- 解锁：`解锁指令已执行（约1分钟未开门自动回锁）`
- 签到成功：`签到成功（连续 N 天，积分 XX.XX）`
- 今日已签：`今日已签到（连续 N 天，积分 XX.XX）`
- Token 错误：HTTP 401 `{"ok": false, "msg": "unauthorized"}`
- 极速控温被车端拒绝：HTTP 200 `{"ok": false, "msg": "...10035..."}`（`result` 里有车端原始返回）

## 手机车况页

打开 `https://<你的域名>/geely/car?token=<api_token>` 会设置 `geely_auth` cookie 并进入车况页（之后直接打开 `/geely/car` 即可，不用再带 token）。页面特性：

- **车况总览**：续航、油量、车内温度、总里程、平均油耗、电瓶电压 6 项摘要 + 锁车状态徽章；
- **远程控制卡片**：2×2 按钮（锁车 / 解锁 / 极速升温 / 极速降温），解锁有确认弹窗；执行中按钮禁用并显示“执行中…”；成功后 2.2 秒自动刷新页面；
- **每日签到卡片**：已签显示「今日已签到 + 签到时间 + 连续天数」，右侧显示「积分余额」；未签显示「今日未签到」和主色「立即签到」按钮；
- 其余卡片：车门、车窗/天窗、胎压、空调与舒适、车辆（发动机/油量/保养/位置+高德地图链接）；
- 深色模式自适应；60 秒自动刷新（执行指令期间暂停刷新）；结果用底部 toast 提示，失败红色停留 6 秒。

如果同一台机器还有个人导航页，可设置 `GEELY_HOME_COOKIE_VALUE` 与你导航页的登录 cookie 值相同，已登录导航页后点「爱车」卡片可直接进车况页，无需再带 token。

## 接口一览与返回示例

本机 `127.0.0.1:8899`（Nginx 映射前缀 `/geely`）：

| 方法 | 本机路径 | 公网路径 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/health` | - | 无 | 健康检查（返回 `{"ok": true, "service": "geely-tsp"}`） |
| GET | `/status` | - | 无（仅本机） | 锁车状态简要信息 |
| POST | `/lock` `/unlock` | - | 无（仅本机） | 锁车 / 解锁 |
| GET | `/shortcut/status` | `/geely/status` | token/cookie | 锁车状态 |
| GET | `/shortcut/full` | `/geely/car.json` | token/cookie | 全量车况 JSON（含 `brief` 摘要） |
| GET | `/car` | `/geely/car` | token/cookie/`?token=` | 手机车况页 |
| POST | `/shortcut/lock` | `/geely/lock` | token/cookie | 锁车 |
| POST | `/shortcut/unlock` | `/geely/unlock` | token/cookie | 解锁 |
| POST | `/shortcut/act` | `/geely/act` | token/cookie | 车身动作：`{"action":"rapid_heat"}` / `"rapid_cool"` |
| GET | `/shortcut/sign` | `/geely/sign` | token/cookie | 查询今日签到状态 + 积分 |
| POST | `/shortcut/sign` | `/geely/sign` | token/cookie | 立即签到（已签则返回已签） |

鉴权方式任选其一：`X-Auth-Token: <api_token>`、`Authorization: Bearer <api_token>`、`?token=<api_token>`（车况页会写入 cookie）、或 `geely_auth` cookie（仅车况页/快捷接口；`/lock`、`/unlock` 仅本机无鉴权）。

示例：

```bash
TOKEN=$(cat api_token.txt)

# 锁车
curl -s -X POST -H "X-Auth-Token: $TOKEN" https://<域名>/geely/lock
# 解锁
curl -s -X POST -H "X-Auth-Token: $TOKEN" https://<域名>/geely/unlock
# 极速升温
curl -s -X POST -H "X-Auth-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"rapid_heat"}' https://<域名>/geely/act
# 车况
curl -s -H "X-Auth-Token: $TOKEN" https://<域名>/geely/car.json
# 查签到状态 / 立即签到
curl -s -H "X-Auth-Token: $TOKEN" https://<域名>/geely/sign
curl -s -X POST -H "X-Auth-Token: $TOKEN" https://<域名>/geely/sign
```

签到状态返回示例：

```json
{
  "ok": true,
  "toDaySign": true,
  "likedToday": true,
  "continuousSignDay": 1,
  "lastSignDate": "2026-12-22 00:00:00",
  "lastSignTime": "2026-12-22 19:38:08",
  "points": "87.00",
  "msg": "今日已签到（连续 1 天，积分 87.00）"
}
```

## 每日自动签到规则

- 后台线程每 90 秒醒来一次，只在**北京时间 00:10–23:40** 之间执行。
- 当天已成功（`sign_state.json` 中 `date==今天 && ok==true`）或已失败 5 次则跳过；失败后间隔 30 分钟重试，最多 5 次。
- 流程：
  1. `getSignMsg` 查今日状态（`toDaySign` / `likedToday` / `continuousSignDay` / `lastSignDate`）；
  2. 若未签且 `likedToday=false`：从 `queryForSquare` 取内容列表，最多取 3 个 id 依次调用 `likeOrDisLike`（`sourceType=1`），每次等 1.5 秒复查 `likedToday`，直到为 true；注意该点赞接口是**开关式**，对同一内容调两次会取消点赞，所以只对每条内容调一次；
  3. 向 TOC 网关 `POST /api/v1/userSign/sign/risk` 提交签到（`cId`、`ts`，带 `x-data-sign`、阿里云 CA 签名头、`sweet_security_info`）；
  4. 1.5 秒后复查 `toDaySign`，成功则写 `sign_state.json` 并在日志打印 `auto sign [日期] attempt N ok=True msg=...`。
- 跨天保护：`toDaySign=true` 时还要求 `lastSignDate` 是今天，避免 0 点后服务端状态未刷新导致误判“今天已签”。
- 车况页「每日签到」卡片：已签显示「今日已签到 + 签到时间 + 连续天数 + 积分余额」；未签显示「立即签到」按钮。
- 签到状态查询带 30 秒缓存，签到成功后自动失效。

`sign_state.json` 示例：

```json
{
 "date": "2026-12-22",
 "ok": true,
 "attempts": 1,
 "lastAttempt": 1797940068.81,
 "msg": "签到成功（连续 1 天，积分 87.00）",
 "at": "2026-12-22 00:10:05"
}
```

查看自动签到日志：

```bash
docker logs geely-tsp | grep "auto sign"
```

手动触发一次签到（不影响当天已签状态）：

```bash
curl -s -X POST -H "X-Auth-Token: $TOKEN" https://<域名>/geely/sign
```

## Home Assistant / HomeKit 集成

把 `ha/custom_components/geely_tsp_lock` 拷到 HA 的 `/config/custom_components/` 下，在 `configuration.yaml` 增加：

```yaml
lock:
  - platform: geely_tsp_lock
    name: 星越L
    host: 127.0.0.1
    port: 8899
```

重启 HA 后会出现 `lock.xingyue_l` 实体（图标 `mdi:car-key`，默认轮询 `/status`），可接入 HomeKit / 自动化。

接入 HomeKit（HomeKit Bridge）踩坑提示：

1. 组件用 legacy YAML 平台，`async_setup_platform` 里必须 `update_before_add=True`，否则初始状态 `unknown` 会被 HomeKit 跳过；
2. 新版 HA 的 HomeKit Bridge 默认 `exclude_accessory_mode=true` 会把 `lock` 跳过 → 在 `.storage/core.config_entries` 对应 homekit 条目里把 `data.exclude_accessory_mode` 改为 `false`，并在 `options.filter.include_entities` 里加上 `lock.xingyue_l`；
3. 重启 HA 后日志出现 `Add "lock.xingyue_l" as "Lock"` 即成功；
4. 解锁后车辆约 1 分钟未开门会自动回锁，属车辆自身行为。

## 登录态维护与失效处理

- **GRIC token**：`state.json` 里的 `authorization` 是 JWT，剩余有效期小于 36 小时时，服务会在锁内自动用 `refreshToken` 调刷新接口并原子写回（`state.json.tmp` → `save` 600 权限）。
- **签到会话**：`tsp_session.json` 的 `token`（uspToken）用于 `app.geely.com` 的读接口，`txCookie` + `glUserId` 用于 TOC 网关。二者与官方 App 同源，**在官方 App 里退出登录/重新登录会让服务器这边会话失效或互相顶号**，届时重新导出这两个文件覆盖即可，无需改代码。
- **判断是否失效**：车况接口返回 `{"ok": false, "msg": "unauthorized"}` 或签到接口提示 token 校验失败，即会话过期。
- **同步新会话后**：重启容器（`docker restart geely-tsp`）加载新文件即可；`state.json` 中 `accessExpiresTimestamp` 应大于当前时间。
- 会话文件只存在你的服务器上，服务只向吉利官方网关发请求，不经过任何第三方。

## 签名与协议细节

方便排查或移植到其他语言：

- **`x-data-sign`**（app.geely.com 写接口 / TOC 业务体）：取请求体 JSON 中值非空的字段，按 key 字典序排序，拼成 `k=v` 用 `&` 连接，末尾直接拼盐值（无分隔符），取 MD5 十六进制小写。`ts` 为秒级时间戳。
- **阿里云 CA 签名**（TOC 网关）：`StringToSign = POST\n{accept}\n{base64(md5(body))}\n{content-type}\n{date}\n` + 5 个签名头按 key 排序的 `k:v`（`gl_user_id, x-ca-appcode, x-ca-key, x-ca-nonce, x-ca-timestamp`，`\n` 连接）+ `\n{path}`；用 `CA_SECRET` 做 HMAC-SHA256 后 base64；`date` 格式为 `Tue, 22 Dec 2026 11:22:42 GMT`。请求头还需带 `x-ca-signature-headers` 列出参与签名的头。
- **车况/控车（GRIC）**：请求头带 `authorization`、`x-device-id`、`appSignSecret` 相关签名头；控车为异步指令，提交后轮询 `queryProcessResult` 直到返回 `RDL_2_1_1` 类结果或超时；所有控车指令用进程内锁串行化，避免并发冲突。
- **签到新版要求**：先点赞 1 篇内容（`likedToday=true`）才允许签到，H5 文案为「今日签到还差一步：点赞 1 篇内容，返回后即可完成签到」；别再走老接口 `/api/v1/userSign/sign/`（会被拒）。

## 故障排查

| 现象 | 可能原因 / 处理 |
| --- | --- |
| 快捷指令返回 HTTP 401 `unauthorized` | `X-Auth-Token` 与 `api_token.txt` 不一致，或 header 名字写错 |
| 车况/锁车返回 `unauthorized`/token 失效 | `state.json` 会话过期或被 App 顶号，重新导出并重启 |
| 锁车/解锁一直卡住或超时 | 车辆深度休眠/地库无信号，稍后重试；指令 20 秒内无结果视为失败 |
| 极速升温/降温返回 `10035 执行失败` | 车端拒绝，常见于电瓶电压偏低（<12.5V）或远程启动次数限制；车辆行驶充电后再试，官方 App 也可能失败 |
| 签到不执行/提示缺少配置 | 未设置 `GEELY_SIGN_*` / `GEELY_CA_*` 环境变量，补齐后重启 |
| 签到一直失败 | 看 `docker logs geely-tsp | grep -i sign`；多为 `tsp_session.json` 会话过期，或当天内容点赞未生效（接口是开关式，重复调会取消） |
| 车况页打开是登录页/401 | 链接没带 `?token=` 或 cookie 过期；重新访问 `/geely/car?token=<api_token>` |
| 手机打不开 HTTPS | 证书不受信任或端口未放行；iOS 需用受信任证书 |

## 安全建议

- `api_token.txt` 用足够长的随机串，不要用 `token=123456` 这类弱口令；
- `state.json` / `tsp_session.json` / `api_token.txt` 权限 `600`，目录权限 `700`，不要放公开 Web 目录；
- 公网只暴露 Nginx HTTPS 端口，服务本体只监听 `127.0.0.1:8899`；
- 如域名公开，建议再加一层访问控制（登录页、IP 白名单、Basic Auth、Cloudflare Access 等）；
- 不要把运行文件、抓包文件、代理抓包里的 token 发到任何仓库/群聊；如已泄露，立刻在官方 App 重新登录并在服务器替换会话文件；
- 解锁接口有安全确认（车况页有确认弹窗），快捷指令解锁后记得确认车辆已锁。

## 已知限制

- **车型适配**：仅实测吉利星越L 2024 款长风版，其他车型请自行测试（见 [适配车型](#适配车型)）。
- 极速升温 / 极速降温（`ZAF`）实测在电瓶电压偏低或车辆深度休眠时，车端会返回 `10035 执行失败`，官方 App 操作也可能失败；电量充足时再试。
- 若在官方 App 中退出登录或重新登录，`state.json` / `tsp_session.json` 的会话可能失效，需要重新导出并同步。
- 车况数据依赖吉利云端缓存，`ageSec` 可能滞后几十秒到几分钟，属正常现象。
- 模拟器或非官方环境构造的 `sweet_security_info` 设备信息仅用于通过风控，若官方升级风控可能需重新调整。
- 暂无后台常驻 Web 管理界面，车况页即主页。

## Roadmap

- [ ] 更多车身动作（车窗、后备箱、空调温度设定）
- [ ] 车况变化推送（Home Assistant 通知 / Bark / 邮件）
- [ ] 登录态失效自动告警
- [ ] 可选的 Web 配置页（不再手改环境变量）

## 免责声明

本项目与吉利汽车官方无关，未获官方授权。所有接口路径、签名算法与常量来自对官方 App 的公开流量分析，仅用于个人车辆的自用自动化。项目仅在 **星越L 2024 款长风版** 上完成实测，其他车型请自行测试。请勿用于任何违法用途，因使用本项目导致的账号风控、车辆异常、数据丢失等后果由使用者自行承担。
