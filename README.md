# 星越L车控桥 · geely-car-bridge

> 非官方的吉利汽车（星越L / 24 款长风版）车况查询、远程控车与每日自动签到桥接服务。
> 纯 Python 标准库实现，本机只监听 `127.0.0.1:8899`，通过自己的 Nginx + HTTPS 暴露给手机网页、Siri 快捷指令和 Home Assistant。

> ⚠️ **仅供个人自用、学习交流**：本项目对接的是吉利汽车官方 App 的私有接口，接口、字段和签名参数随时可能变化或失效；请只用于自己的车辆，不要用于他人车辆或商业用途。远程控车具有一定的安全风险，所有操作后果自负。

仓库里**不含任何个人敏感信息**：车牌、VIN、手机号、域名、登录 token / cookie、设备编号、签名盐值、API 密钥均已去除或改为环境变量占位符。

---

## 功能

- **车况查询**：锁车状态、车门/后备箱/引擎盖、车窗/天窗、胎压、油量/续航、车内温度、电瓶电压、总里程、平均油耗、空调/座椅加热/方向盘加热、发动机、保养提醒、位置等。
- **远程控车**：锁车（`RDL_2`）、解锁（`RDU_2`）、极速升温 / 极速降温（`ZAF`，`zaf.model=2/1`）。
- **手机车况页**：`/car`，单页展示车况 + 一键控制按钮 + 每日签到卡片，支持深色模式，60 秒自动刷新。
- **每日自动签到**：后台线程每天北京时间 00:10 后自动执行「点赞 1 篇社区内容 → TOC 网关签到 → 复查状态」，失败 30 分钟重试，最多 5 次；也可通过接口/网页手动签到。
- **快捷指令 / Siri**：`/shortcut/*` JSON 接口，配合同步鉴权 token 实现锁车、解锁、车况播报。
- **Home Assistant**：自带 `geely_tsp_lock` 自定义 Lock 组件，可接入 HA 与 HomeKit。
- **自动刷新登录态**：GRIC access token 到期前 36 小时自动用 refreshToken 续期并原子写回 `state.json`。

## 目录结构

```
geely-car-bridge/
├── server.py                 # 主服务（HTTP API + 车况解析 + 远程控制 + 自动签到 + 车况页）
├── Dockerfile                # 可选：容器化部署
├── deploy/
│   └── nginx-geely.conf      # Nginx 反向代理片段（/geely/* → 127.0.0.1:8899）
├── ha/
│   └── custom_components/
│       └── geely_tsp_lock/   # Home Assistant 自定义门锁组件
└── README.md
```

## 运行文件（不进仓库，需自行准备）

以下文件包含你的个人登录态，放在 `server.py` 同目录，**不要提交到 Git**：

| 文件 | 内容 | 来源 |
| --- | --- | --- |
| `state.json` | GRIC 登录态：`authorization`、`refreshToken`、`accessExpiresTimestamp` 等、`appSignSecret`、设备标识 | 从官方 App 登录态导出 |
| `tsp_session.json` | 签到用会话：`token`（uspToken）、`txCookie`、`glUserId`、`deviceSN` 等 | 从官方 App 会话文件导出 |
| `api_token.txt` | 自设 API 口令（`X-Auth-Token`），建议 32 位以上随机串 | 自己生成 |
| `sign_state.json` | 自动签到运行状态（程序自动写入） | 自动生成 |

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

> 签名盐值 / cId / CA 密钥属于官方 App 的私有常量，仓库不提供，需要从自己的官方 App / H5 中提取。

## 快速开始

### 方式一：Docker（推荐）

```bash
# 把运行文件放到 /home/user/geely-tsp 下：state.json、tsp_session.json、api_token.txt
docker run -d --name geely-tsp --network host --restart unless-stopped \
  -e GEELY_SIGN_SALT='...' -e GEELY_SIGN_CID='...' \
  -e GEELY_CA_KEY='...' -e GEELY_CA_SECRET='...' \
  -v /home/user/geely-tsp:/app \
  python:3.12-slim python3 /app/server.py
```

### 方式二：直接运行

```bash
cd geely-car-bridge
export GEELY_SIGN_SALT='...' GEELY_SIGN_CID='...' GEELY_CA_KEY='...' GEELY_CA_SECRET='...'
python3 server.py
```

要求 Python 3.9+，无第三方依赖。

### 对外暴露（Nginx + HTTPS）

把 `deploy/nginx-geely.conf` 里的 `location = /geely/...` 片段放进你已有的 HTTPS `server { }` 中，把 `127.0.0.1:8899` 反代出去即可；建议配合已有登录页/访问控制，不要直接裸露接口。

## 接口一览

本机 `127.0.0.1:8899`（Nginx 映射前缀 `/geely`）：

| 方法 | 本机路径 | 公网路径 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/health` | - | 无 | 健康检查 |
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

鉴权方式任选其一：`X-Auth-Token: <api_token>`、`Authorization: Bearer <api_token>`、`?token=<api_token>`（车况页会写入 cookie）、或 `geely_auth` cookie。

### Siri 快捷指令示例

1. 「获取 URL 内容」：URL 填 `https://你的域名/geely/lock`，方法 `POST`，头部 `X-Auth-Token: <api_token>`。
2. 「获取词典值」：取返回 JSON 的 `msg` 字段。
3. 「显示通知」：播报 `msg`。

签到同理，POST 到 `/geely/sign`，`msg` 会返回「签到成功（连续 N 天，积分 X）」或「今日已签到（连续 N 天，积分 X）」。

## 每日自动签到规则

- 后台线程每 90 秒醒来一次，只在**北京时间 00:10–23:40** 之间执行。
- 当天已成功（`sign_state.json` 中 `date==今天 && ok==true`）或已失败 5 次则跳过。
- 流程：查 `getSignMsg` → 若今天未签且未点赞，则从社区内容列表取 3 条依次调用 `likeOrDisLike` 直到 `likedToday=true` → POST TOC `/api/v1/userSign/sign/risk`（带 `x-data-sign`、阿里云 CA 签名、`sweet_security_info`）→ 1.5 秒后复查 `toDaySign`。
- 失败后间隔 30 分钟重试，最多 5 次。
- 车况页「每日签到」卡片：已签显示「今日已签到 + 签到时间 + 连续天数 + 积分余额」；未签显示「立即签到」按钮。

## Home Assistant 集成

把 `ha/custom_components/geely_tsp_lock` 拷到 HA 的 `/config/custom_components/` 下，在 `configuration.yaml` 增加：

```yaml
lock:
  - platform: geely_tsp_lock
    name: 星越L
    host: 127.0.0.1
    port: 8899
```

重启 HA 后会出现一个 `lock` 实体，可接入 HomeKit / 自动化。

## 已知限制

- 极速升温 / 极速降温（`ZAF`）实测在电瓶电压偏低或车辆深度休眠时，车端会返回 `10035 执行失败`，官方 App 操作也可能失败；电量充足时再试。
- 若在官方 App 中退出登录或重新登录，`state.json` / `tsp_session.json` 的会话可能失效，需要重新导出并同步。
- 车况页的「登录态」是本地 tokens，不会上传到任何第三方服务器，所有请求只发往吉利官方网关。

## 免责声明

本项目与吉利汽车官方无关，未获官方授权。所有接口路径、签名算法与常量来自对官方 App 的公开流量分析，仅用于个人车辆的自用自动化。请勿用于任何违法用途，因使用本项目导致的账号风控、车辆异常、数据丢失等后果由使用者自行承担。
