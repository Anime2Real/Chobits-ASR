# docs/contracts —— 跨服务契约（机器可读单一事实源）

本目录是 Chobits 家族 **LLM 门面 ↔ ASR 门面** 跨服务契约的机器可读定义，
为两服务契约的**单一事实源（single source of truth）**（2026-10-06 起）。
契约的人类可读说明分散在：

- `Chobits-Chii-LLM` 各路线分支（`prompt/*` / `vllm/*`）`README.md`「服务接口」节
  （X-6 错误码表）——LLM 的 `main` 同样只是分支索引页
- `Chobits-ASR` 各模型分支（`fun-asr-nano-0.8b` / `qwen3-asr-1.7b`）`README.md`
  「与 Qwen3-ASR 方案的切换」节内的错误码表（ASR WS 错误帧表）——
  `main` 的 README 已精简为导航页，不再承载协议细节
- `Chobits-Chii-ServerDeploy` `origin/cloud` 分支 `docs/compatibility.md`
  （最完整的契约文档，含兼容矩阵与上线顺序约束）

内容冲突时以本目录 schema 为准；上述文档中的契约表格是本目录的人类可读镜像。

## 文件

| 文件 | 内容 |
|---|---|
| `errors.schema.json` | X-6 服务端错误码枚举：LLM HTTP 错误体 `code`（11 值）与 ASR WS 错误帧 `code`（7 值，`internal_error` 共享），顶层枚举为两者并集（17 值） |
| `asr-ticket.schema.json` | ASR 流式 WS 票据格式：旧版 3 段 `<exp>.<jti>.<sig>` 与新版 4 段 `<exp>.<jti>.<idb64>.<sig>`，含身份取值与兼容矩阵 |
| `VERSION` | 契约版本号（语义化版本，见下） |

## ASR 批量转写 HTTP 错误状态（不使用 X-6 `code`）

`POST /v1/audio/transcriptions` 的错误体沿用 `{"error": "..."}`，按 HTTP 状态区分：

- **400**：门面预检判定客户端输入错误——空文件、非音频/损坏上传、soundfile
  不支持的格式；请求不触引擎；
- **401/429/413**：门面拒绝（鉴权失败 / 限流 / 上传超限），不触引擎；
- **引擎 4xx（含 400/422）**：引擎拒绝（如未知 model），门面保留引擎状态码并回通用文案，
  不带引擎内部路径/栈细节；
- **502**：真正引擎故障——引擎 5xx 或不可达。

预检以 soundfile（libsndfile）探容器头：支持 WAV/FLAC/MP3/OGG/AIFF/AU/CAF/W64/RF64；
m4a/mp4、webm、裸 AAC、WMA、AMR 等 soundfile 不支持的容器按客户端输入错误 400
拒收（门面保守以 soundfile 可解码为准；qwen3-asr 的 librosa/audioread 兜底可能
支持更多格式，但不同引擎路径下支持集会漂移，不纳入本契约）。soundfile 不可用的
旧部署降级为容器签名校验（只认
WAV/FLAC/MP3/OGG/AIFF/AU 等签名；损坏的 FLAC/OGG 等仍可能到引擎并按 5xx→502）；
安装 soundfile 后消除该差异。非音频/不可解码上传曾因引擎侧音频解码抛异常
（FastAPI 500）被误映射为 502；2026-11-28 起门面在转发前预检并直接 400，
引擎故障与客户端输入错误不再混淆。

## 修改规则

契约总原则：**错误响应只加不改**；修改任一协议时先上兼容新旧的一侧，
再上只产生新格式的一侧（详见 ServerDeploy `docs/compatibility.md`）。

1. **先改本目录 schema 与 VERSION，再改实现。** 实现侧落点：
   - 错误码：`Chobits-Chii-LLM/tools/provision/errors.py`、
     `Chobits-ASR/tools/backend_funasr.py`（`ERROR_CODES`）、
     Mascot `packages/common/errors/server-error.ts` 白名单（含三语文案）。
     新增取值必须三端同步，单侧添加视为协议破坏。
   - ASR 票据：签发方 `Chobits-Chii-LLM/tools/provision/state.py`（`issueAsrTicket`）、
     验签方 `Chobits-ASR/tools/server.py`（`_ticket_verify` / `_ticket_mark_used`）。
2. **只增不改不删**：已有枚举值的语义不得改变；废弃取值保留在枚举中并在
   `x-code-meanings` 标注废弃，不得直接移除（旧客户端仍可能收到）。
3. 修改后同步更新各 README 中的人类可读镜像表格。

## 版本号规则（VERSION 文件）

语义化版本 `MAJOR.MINOR.PATCH`：

- **MAJOR**：破坏性变更（删除/改义已有取值、票据格式不兼容变更）——需要跨端发版协调；
- **MINOR**：向后兼容的新增（新增错误码取值、新增可选字段）；
- **PATCH**：纯文档/描述修订，不改变协议语义。

当前版本：**1.0.4**（2026-11-30，PATCH：仓库由 `Chobits-Chii-ASR` 更名为 `Chobits-ASR`，
schema `$id` 与文档引用同步到新 URL；配置前缀新增 `CHOBITS_ASR_`（旧 `CHII_ASR_*` 仍兼容读取），
无 X-6 枚举值、错误体结构或票据格式变更）。
上一版本：**1.0.3**（2026-11-28，PATCH：补充并修正 ASR 批量转写错误状态分类——
空/非音频/不可解码上传由引擎 500→门面 502 改为门面预检直接 400 且不触引擎；
soundfile 不支持（门面保守以 soundfile 可解码为准）的 m4a/webm 等容器按 400
拒收；真正引擎故障仍 502；无 X-6 枚举值、错误体结构或票据格式变更）。
更早版本：**1.0.2**（2026-11-28，PATCH：补充 ASR 门面可选鉴权说明——
未配置 `CHII_ASR_API_KEY` 时默认免鉴权，无效/缺失票据不拒绝连接，票据仅用于
按身份分摊流式并发配额；无协议格式变更）。
更早版本：**1.0.1**（2026-10-20，PATCH：修正 `asr-ticket.schema.json` 的 sig 字段描述
为实际口径——HMAC-SHA256 `hexdigest()` 前 32 位小写 hex（原误写 base64url），
无协议语义变更）。
更早版本：**1.0.0**（2026-10-06 首次落地，内容为既有线上契约的固化，无协议变更）。
