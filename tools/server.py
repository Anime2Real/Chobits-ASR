#!/usr/bin/env python3
"""Chobits-ASR 服务门面: 每 IP 限流 + OpenAI 兼容门面 + 统一流式 WS 网关。

本服务与角色无关：同一套门面与引擎供 Chii、Sumomo 等全部角色共用。
2026-11 由 Chobits-Chii-ASR 更名；配置前缀 CHOBITS_ASR_ 为新名，
旧前缀 CHII_ASR_ 继续兼容读取（新名优先）。

架构与家族其他服务一致: 推理引擎跑在 Docker 容器内 (见 docker/), 本脚本跑在宿主机,
对客户端屏蔽引擎细节。后端经 CHOBITS_ASR_BACKEND 切换 (funasr | qwen3),
HTTP 批量转写两侧均原生兼容 OpenAI 协议, 切换零改动; 流式协议差异由
tools/backend_funasr.py / tools/backend_qwen3.py 吸收。

对外端点 (客户端 baseUrl 填 http(s)://<IP>:9881/v1):
    GET  /healthz                  → 200 (浅探活)
    GET  /healthz/deep             → 200/503 深度检查 (真实转写探测, 见下方健康检查)
    GET  /v1/models                → 返回 chobits-asr（兼容别名 chii-asr）
    POST /v1/audio/transcriptions  → OpenAI 批量转写, 原样透传引擎 (multipart 文件上传;
                                      非音频/不可解码上传门面直接 400, 不触引擎)
    WS   /v1/realtime              → 统一流式协议 (start/音频帧/stop → partial/final,
                                     详见 tools/backend_funasr.py docstring)

鉴权:
  默认不鉴权, 任何人可直接调用; 访问控制依赖每 IP 限流与 WS 并发上限。
  需要收紧时设置 CHOBITS_ASR_API_KEY, 届时 HTTP 须带 `Authorization: Bearer <key>`,
  WS 须带 Bearer key 或 Chobits-Chii-LLM 门面签发的短时票据。

健康检查:
  - GET /healthz        → 进程级浅探活 (不触引擎, 不暴露指纹);
  - GET /healthz/deep   → 深度检查: 用一小段内置静音 WAV 走与批量转写相同的引擎 HTTP
    路径发一次真实转写探测 (不经 WS 票据, 直连引擎层), 能发现"进程活着但引擎变砖/
    不可达"的状态; 探测超时 CHOBITS_ASR_DEEP_PROBE_TIMEOUT 秒 (默认 15),
    结果缓存 CHOBITS_ASR_DEEP_PROBE_TTL 秒 (默认 30) 避免监控高频探测烧引擎;
    引擎不可用/超时/回包异常 → 503, 正常 → 200 + ok/backend 字段。
    探测体积极小 (~16KB) 且与真实转写同路径同连接池, 引擎忙到探测超时时
    由探测自身超时快速 503 (degraded), 不排队、不抢占真实流量 (并发取舍见端点注释)。

配置走环境变量 (生产环境经 /etc/chobits-asr.env 注入；旧路径
/etc/chobits-chii-asr.env 仍可读, env 模板见部署分支 deploy/):
    CHOBITS_ASR_API_KEY          可选; 设置后客户端 Bearer 鉴权, 留空则不鉴权
    CHOBITS_ASR_TICKET_SECRET    流式 WS 票据签名密钥 (与签发方 Chobits-Chii-LLM 门面共享的独立
                              密钥, 非 API_KEY 派生; 未设置时票据一律验签失败, 仅直连可用)
    CHOBITS_ASR_BACKEND          引擎后端: funasr (默认) | qwen3
    CHOBITS_ASR_ENGINE_HTTP_URL  引擎 HTTP 地址, 默认 http://127.0.0.1:9001
    CHOBITS_ASR_ENGINE_WS_URL    引擎 WS 地址, 默认 ws://127.0.0.1:10095
    CHOBITS_ASR_ENGINE_MODEL     引擎注册的模型名 (funasr --model-path 模式为 custom), 默认 custom
    CHOBITS_ASR_RATE_LIMIT       每 IP 每分钟限流次数 (转写与流式), 默认 60, 设 0 关闭
    CHOBITS_ASR_MAX_UPLOAD_BYTES 批量转写上传上限 (字节), 默认 25MB
    CHOBITS_ASR_WS_MAX_PER_CLIENT  流式每客户端并发连接上限, 默认 4 (按票据身份计数,
                                无身份时回退按 IP; 旧名 CHOBITS_ASR_WS_MAX_PER_IP 兼容读取)
    CHOBITS_ASR_WS_MAX_GLOBAL    流式全局并发连接上限, 默认 32
    CHOBITS_ASR_WS_SESSION_MAX   流式会话最长秒数, 默认 300
    CHOBITS_ASR_WS_IDLE_SECONDS  流式空闲超时秒数 (无帧即断), 默认 60
    CHOBITS_ASR_WS_MAX_AUDIO_BYTES 流式单会话音频总量上限 (字节), 默认 10MB
    CHOBITS_ASR_WS_MAX_FRAME_BYTES 流式客户端单帧音频上限 (字节), 默认 1MB, 超限 error 帧 + close 1009
    CHOBITS_ASR_DEEP_PROBE_TTL    /healthz/deep 探测结果缓存秒数, 默认 30
    CHOBITS_ASR_DEEP_PROBE_TIMEOUT /healthz/deep 单次真实转写探测的超时秒数, 默认 15
    CHOBITS_ASR_SSL_CERTFILE / CHOBITS_ASR_SSL_KEYFILE  同时设置则以 HTTPS/WSS 启动
    CHOBITS_ASR_PORT             门面监听端口, 默认 9881 (命令行显式传端口时优先于本变量)
    兼容: 以上所有 CHII_ASR_* 旧名仍可读取（新名优先），用于渐进迁移。

用法:
    python3 tools/server.py [端口, 默认取 CHOBITS_ASR_PORT 否则 9881]   (默认绑 127.0.0.1, 生产由 Caddy 反代;
                                     显式绑非回环地址须同时配 TLS, 否则拒绝启动)

注意: 默认免鉴权, 公网部署须依赖每 IP 限流与 WS 并发上限防滥用;
若设置 CHOBITS_ASR_API_KEY 且未启用 TLS, key 会明文过网, 仅适合内网/反代终结 TLS 的场景。
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import re
import sys
import time
import wave
from collections import defaultdict

from chii_facade_common import (
    ApiKeyAuth,
    EnvConfig,
    SlidingWindowRateLimiter,
    client_ip as _client_ip,
    engine_error_body,
    extract_bearer_token,
    filter_response_headers,
)
from asr_compat import NEW_PREFIX, migrate_legacy_env

# 公共逻辑（env 容错解析 / XFF 真实 IP / key 校验 / 限流桶 / 错误通用化 / 响应头白名单）
# 源自共享库 chii_facade_common（ServerDeploy 仓库 tools/chii-facade-common，兄弟目录 editable 安装）：
# 安全加固只改共享库一处，两门面同步生效，勿在本地重建副本。

# 批量转写音频预检：与引擎批量 vLLM 路径同一解码库（funasr-server 的 sf.read）；
# AutoModel 兜底路径虽还会尝试 torchaudio/ffmpeg，门面仍以 soundfile 可解码为准，
# 避免把 vLLM 路径解不了的格式送进引擎变成 502。旧 venv 未装或 libsndfile
# 加载失败时降级为容器签名校验，不阻断门面启动（启动 warning 见 main()）
def _load_soundfile():
    try:
        import soundfile
        return soundfile
    except (ImportError, OSError):
        # OSError：soundfile 已装但 libsndfile 找不到/加载失败（精简镜像常见）
        return None


_soundfile = _load_soundfile()

# 2026-11 更名：新前缀 CHOBITS_ASR_ 优先，旧 CHII_ASR_* 仍兼容（新名优先）
migrate_legacy_env()
_env = EnvConfig(NEW_PREFIX)
_getenv = _env.get
_getenv_int = _env.get_int
_getenv_float = _env.get_float


API_KEY = _getenv("API_KEY", "")
_auth = ApiKeyAuth(API_KEY) if API_KEY else None

# 与签发服务 (newapi_provision.py) 共享的 WS 票据签名密钥：
# app 先经 LLM 门面 /v1/asr/ticket 换短时票据，再用票据直连 /v1/realtime，
# 门面本地验签即可，无需回调 New API。免鉴权模式下票据仅用于按身份
# 分摊 WS 并发配额，缺失/无效票据不拒绝连接。
TICKET_SECRET = _getenv("TICKET_SECRET")
BIND = _getenv("BIND", "127.0.0.1")  # 默认只绑本机（生产由 Caddy 反代）；显式改绑公网见下方 TLS 守卫


def _ticket_verify(ticket: str) -> tuple[bool, str | None, tuple[str, int] | None]:
    """校验短时票据（不核销）：HMAC-SHA256 签名 + 60 秒有效 + jti 查重
    （已核销的 jti 拒收，防 60s 窗口内重放/一票多开）。两种格式均兼容：
      旧版 "<exp>.<jti>.<sig>"（无身份）
      新版 "<exp>.<jti>.<idb64>.<sig>"（idb64 = base64url(调用方身份)，被签名覆盖）
    返回 (是否有效, 身份或 None, 核销凭据 (jti, exp) 或 None)。凭据不在这里写入
    _used_tickets：仅验签与查重前置，真正的核销由 _ticket_mark_used 在
    ws.accept() 之后执行，保证并发超限等拒绝路径不消耗一次性票据。
    身份供按客户端并发计数，无身份时回退按 IP。"""
    if not TICKET_SECRET:
        return False, None, None
    parts = ticket.split(".")
    if len(parts) == 3:
        exp_str, jti, sig = parts
        idb64 = ""
    elif len(parts) == 4:
        exp_str, jti, idb64, sig = parts
    else:
        return False, None, None
    try:
        exp = int(exp_str)
    except ValueError:
        return False, None, None
    now = int(time.time())
    if exp <= now:
        return False, None, None
    if not jti or len(jti) > 64 or len(idb64) > 256:
        return False, None, None
    # 签名形态前置校验：合法 sig 恒为 hexdigest()[:32]（32 位小写 hex）。
    # 非 ASCII 或形态不符直接拒 —— hmac.compare_digest 对含非 ASCII 字符的 str
    # 抛未捕获 TypeError，会把握手打成 500
    if not sig.isascii() or not re.fullmatch(r"[0-9a-f]{32}", sig):
        return False, None, None
    signed = f"asr-realtime.{exp}.{jti}" + (f".{idb64}" if idb64 else "")
    expected = hmac.new(TICKET_SECRET.encode(),
                        signed.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        return False, None, None
    identity = None
    if idb64:
        try:
            identity = base64.urlsafe_b64decode(idb64 + "=" * (-len(idb64) % 4)).decode()
        except Exception:
            return False, None, None
    # 查重（不写入）：顺手清掉过期项，再查 jti 是否已核销
    for used_jti in [k for k, used_exp in _used_tickets.items() if used_exp <= now]:
        del _used_tickets[used_jti]
    if jti in _used_tickets:
        return False, None, None
    return True, identity, (jti, exp)


def _ticket_mark_used(jti: str, exp: int) -> None:
    """ws.accept() 之后核销一次性票据（写入 _used_tickets）。
    验签与查重已在 _ticket_verify 前置；验签到核销之间仍有竞态窗口 —— 同一张
    票的两个连接可在窗口内先后通过查重并双双准入。残余窗口可接受：它只在
    客户端主动一票多开时出现，远好于旧语义（先烧后拒，第 5 个并发连接被 4429
    拒绝时票据已作废，换票重连风暴必失败）。"""
    _used_tickets[jti] = exp

RATE_LIMIT = _getenv_int("RATE_LIMIT", 60)
MAX_UPLOAD_BYTES = _getenv_int("MAX_UPLOAD_BYTES", 25 * 1024 * 1024)
# 流式每客户端身份并发上限（语义 2026-09-14 由每 IP 改为每客户端身份；
# 旧名 CHII_ASR_WS_MAX_PER_IP 的兼容读取已下线，生产 env 已确认不再使用）
WS_MAX_PER_CLIENT = _getenv_int("WS_MAX_PER_CLIENT", 4)
WS_MAX_GLOBAL = _getenv_int("WS_MAX_GLOBAL", 32)
WS_SESSION_MAX = _getenv_float("WS_SESSION_MAX", 300.0)
# 非正值会让流式功能静默瘫痪（0 → 全拒 / 秒断），启动即报错而非运行期谜之行为
for _name, _val in (("WS_MAX_PER_CLIENT", WS_MAX_PER_CLIENT),
                    ("WS_MAX_GLOBAL", WS_MAX_GLOBAL),
                    ("WS_SESSION_MAX", WS_SESSION_MAX)):
    if _val <= 0:
        sys.exit(f"[错误] {NEW_PREFIX}{_name} 必须为正数, 当前值 {_val!r}")
ENGINE_TIMEOUT = _getenv_float("ENGINE_TIMEOUT", 300.0)
BACKEND = _getenv("BACKEND", "funasr")
ENGINE_HTTP_URL = _getenv("ENGINE_HTTP_URL", "http://127.0.0.1:9001").rstrip("/")
ENGINE_WS_URL = _getenv("ENGINE_WS_URL", "ws://127.0.0.1:10095")
# 引擎侧注册的模型名: funasr-server 按加载方式注册 (--model-path → "custom", --model → 别名),
# 不认门面对外名 chobits-asr（兼容旧名 chii-asr）, 透传批量转写时改写 model 字段为该值
ENGINE_MODEL = _getenv("ENGINE_MODEL", "custom")

# TLS: 两个变量都设置时以 HTTPS/WSS 启动 (自签名证书见 docs/deployment.md)
SSL_CERTFILE = _getenv("SSL_CERTFILE")
SSL_KEYFILE = _getenv("SSL_KEYFILE")
if bool(SSL_CERTFILE) != bool(SSL_KEYFILE):
    sys.exit(f"[错误] {NEW_PREFIX}SSL_CERTFILE 与 {NEW_PREFIX}SSL_KEYFILE 必须同时设置")
# 明文 HTTP 绑非回环地址 = Bearer key 明文过网：拒绝启动（生产应由 Caddy 终结 TLS，
# 门面绑回环；确需内网明文直连时请自行评估后再改 BIND）
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
if BIND not in _LOOPBACK and not SSL_CERTFILE:
    sys.exit(f"[错误] BIND={BIND} 为非回环地址但未配置 TLS（{NEW_PREFIX}SSL_CERTFILE/KEYFILE），"
             "明文 HTTP 会泄露 API Key，拒绝启动")

if BACKEND == "funasr":
    import backend_funasr as backend
elif BACKEND == "qwen3":
    import backend_qwen3 as backend
else:
    sys.exit(f"[错误] 未知后端 {NEW_PREFIX}BACKEND={BACKEND!r} (可选: funasr | qwen3)")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request, WebSocket  # noqa: E402
from fastapi.responses import JSONResponse, Response  # noqa: E402
from starlette.datastructures import UploadFile  # noqa: E402

ASR_MODEL = "chobits-asr"
LEGACY_ASR_MODEL = "chii-asr"

app = FastAPI(title="chobits-asr", docs_url=None, redoc_url=None)
_engine = httpx.AsyncClient(base_url=ENGINE_HTTP_URL, timeout=httpx.Timeout(300.0))
_used_tickets: dict[str, int] = {}  # jti -> exp，核销集合（过期即清）
_ws_active: dict[str, int] = defaultdict(int)  # 并发桶 ("id:<身份>" 或 "ip:<ip>") -> 在途流式连接数
_ws_active_total = 0

# 滑动窗口限流桶（共享库 SlidingWindowRateLimiter）；RATE_LIMIT 在检查路径上
# 同步进 limiter，保持 monkeypatch 模块常量即时生效的行为不变
_rate_limiter = SlidingWindowRateLimiter(RATE_LIMIT)


def _authorized(request: Request) -> bool:
    # 只认 Authorization 头；不再接受 ?api_key=（query string 会进访问日志）。
    # 未配置 API_KEY 时门面不鉴权。
    if _auth is None:
        return True
    return _auth.key_ok(extract_bearer_token(request.headers))


def _rate_ok(ip: str) -> bool:
    """滑动窗口限流: 每 IP 每分钟 RATE_LIMIT 次, 0 关闭。"""
    if RATE_LIMIT <= 0:
        return True
    _rate_limiter.limit = RATE_LIMIT
    return _rate_limiter.allow(ip)


@app.get("/healthz")
async def healthz():
    # 不回 backend 字段（免鉴权端点不暴露引擎指纹）
    return {"status": "ok", "model": ASR_MODEL}


# --- 深度健康检查 -----------------------------------------------------------
# /healthz 是进程级浅探活；/healthz/deep 用一小段内置静音 WAV 走与批量转写相同的
# 引擎 HTTP 路径发一次真实转写探测（不经 WS 票据，直连引擎层），能发现"进程活着但
# 引擎变砖/不可达"的状态。结果缓存 DEEP_PROBE_TTL 秒，单飞锁防并发探测叠加。
# 并发取舍（与 TTS 门面对齐思路但按 ASR 拓扑简化）：门面看不到引擎侧排队深度，
# 不设独立信号量——探测走与真实转写完全相同的 httpx 连接池进引擎（批量路径，
# 生产拓扑里跑 CPU，流式 GPU 会话不受影响），体积 ~16KB，最坏情况只是每 TTL 秒
# 多一条微型请求；引擎忙到探测超时即按 degraded/503 上报由监控重试，不排队、
# 不抢占真实流量。TTL 缓存过期瞬间并发探测：已有缓存吃缓存（过期也回，防监控
# 在探测窗口内抖 503），无缓存（刚启动）快速 503 probe in progress。
DEEP_PROBE_TTL = _getenv_float("DEEP_PROBE_TTL", 30.0)
DEEP_PROBE_TIMEOUT = _getenv_float("DEEP_PROBE_TIMEOUT", 15.0)
_deep_probe: dict = {"at": 0.0, "ok": False, "engine": "not probed yet"}
_deep_probe_lock = asyncio.Lock()


def _make_probe_wav(seconds: float = 0.5) -> bytes:
    """内置深检探测音频：16kHz 16bit 单声道静音 WAV（标准库生成，确定性、无外部资源）。
    静音是对引擎最温和的输入；探测判据是引擎完成转写管线并回良性 JSON（含 text 字段），
    而非识别出具体文字——对静音返回空串 text 属于正常应答，强求出字会让监控必 503。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buf.getvalue()


PROBE_WAV = _make_probe_wav()


async def _probe_engine() -> dict:
    """向引擎发一次真实转写探测, 返回 {"ok", "engine"} (engine 为状态简述, 脱敏)。"""
    data = {"model": ENGINE_MODEL}
    files = {"file": ("healthz_probe.wav", PROBE_WAV, "audio/wav")}
    try:
        resp = await _engine.post("/v1/audio/transcriptions", data=data, files=files,
                                  timeout=DEEP_PROBE_TIMEOUT)
    except httpx.HTTPError as exc:
        return {"ok": False, "engine": f"unreachable: {exc.__class__.__name__}"}
    except Exception as exc:
        # 非预期异常（连接池怪错等）归入 degraded 而非透出成端点 500；
        # CancelledError 继承 BaseException 不受此兜捕获
        return {"ok": False, "engine": f"probe error: {exc.__class__.__name__}"}
    if resp.status_code != 200:
        return {"ok": False, "engine": f"http_{resp.status_code}"}
    try:
        result = json.loads(resp.content)
    except ValueError:
        return {"ok": False, "engine": "bad response"}
    if not isinstance(result, dict) or "text" not in result:
        return {"ok": False, "engine": "bad response"}
    return {"ok": True, "engine": "ok"}


def _deep_probe_response() -> JSONResponse:
    ok = _deep_probe["ok"]
    return JSONResponse(
        status_code=200 if ok else 503,
        content={"ok": ok, "status": "ok" if ok else "degraded",
                 "backend": BACKEND, "engine": _deep_probe["engine"]})


@app.get("/healthz/deep")
async def healthz_deep(request: Request):
    # 与其余端点同一鉴权语义：配置了 API_KEY 才校验，未配置则开放
    if not _authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if time.time() - _deep_probe["at"] < DEEP_PROBE_TTL:
        return _deep_probe_response()
    # 单飞：上一次探测还在等引擎时不并发重入。locked() 只是 fast-path 预判——
    # 获取锁本身是 await，检查与获取之间并不原子；防重入的正确性由持锁后的
    # TTL 二次校验（下方 async with 块内）保证
    if _deep_probe_lock.locked():
        if _deep_probe["at"] > 0:
            return _deep_probe_response()  # 过期缓存也回，防监控在探测窗口内抖 503
        return JSONResponse(status_code=503, content={
            "ok": False, "status": "degraded", "backend": BACKEND,
            "engine": "probe in progress"})
    async with _deep_probe_lock:
        if time.time() - _deep_probe["at"] < DEEP_PROBE_TTL:
            return _deep_probe_response()  # 拿到锁后二次校验：等待期间已被刷新
        result = await _probe_engine()
        _deep_probe.update(result, at=time.time())
        if not result["ok"]:
            sys.stderr.write(f"[healthz] deep probe degraded: {result['engine']}\n")
    return _deep_probe_response()


@app.get("/v1/models")
async def models(request: Request):
    if not _authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"object": "list", "data": [
        {"id": ASR_MODEL, "object": "model", "created": 0, "owned_by": "chobits"},
        {"id": LEGACY_ASR_MODEL, "object": "model", "created": 0, "owned_by": "chobits"},
    ]}


# 转写透传的表单字段白名单（其余字段一律丢弃，防引擎特有参数被滥用）
TRANSCRIPTION_ALLOWED_FIELDS = {"model", "language", "prompt", "response_format",
                                "temperature", "timestamp_granularities[]"}
# 引擎响应头白名单（content-type 以外一律不回，防泄露引擎指纹）见共享库
# filter_response_headers 的默认白名单


def _sanitize_filename(name: str) -> str:
    """上传文件名净化：basename + 字符白名单，防容器内路径穿越/控制字符。"""
    base = os.path.basename(name or "")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    return cleaned or "audio.bin"


# --- 批量转写音频预检 ---------------------------------------------------------
# FunASR 批量 vLLM 路径对非音频/不可解码上传在 sf.read 处抛 LibsndfileError，
# FastAPI 兜成 500；门面若按 5xx 映射就是 502 —— 客户端输入错误被误报成上游故障。
# 门面在转发前按 soundfile 口径只探容器头（不解码整段音频），不合格直接 400
# 且不触引擎；真正引擎故障仍走下方 502 路径。
#
# 门面以 soundfile 可解码为准：AutoModel 兜底路径虽还能用 torchaudio/ffmpeg 解
# m4a/webm 等格式，但生产 vLLM 路径（sf.read）解不了，放行只会变成 502；这些
# 格式按客户端输入错误 400 拒收，支持范围见 docs/contracts/README.md。
AUDIO_EMPTY_ERROR = "audio file is empty"
AUDIO_INVALID_ERROR = "audio file is not decodable"


def _wav_container_ok(data: bytes) -> bool:
    """RIFF/WAVE 结构预检：wave 能读头即通过。浮点/扩展格式 stdlib 不认识
    但引擎 soundfile 认识，按 unknown format 放行，避免误杀合法 WAV。"""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            w.getframerate()
            w.getnchannels()
            w.getsampwidth()
        return True
    except wave.Error as exc:
        return "unknown format" in str(exc)
    except (EOFError, RuntimeError):
        # wave 对截断 chunk / seek 越界抛裸 RuntimeError，属损坏输入
        return False


def _has_audio_container(data: bytes) -> bool:
    """soundfile 缺失时的保守容器判定：只认引擎可解码的常见音频签名，
    文本/JSON/HTML/随机字节与明显损坏的 WAV 头都会被拦下。"""
    if len(data) < 12:
        return False
    if data[:4] in (b"RIFF", b"RF64") and data[8:12] == b"WAVE":
        return data[:4] == b"RF64" or _wav_container_ok(data)
    if data[:4] == b"fLaC":
        # 首个 metadata block 必须是 34 字节的 STREAMINFO
        return (len(data) >= 42 and (data[4] & 0x7F) == 0
                and int.from_bytes(data[5:8], "big") == 34)
    if data[:4] == b"OggS":
        return data[4] == 0
    if data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC"):
        return True
    if data[:4] == b".snd":
        return len(data) >= 24
    if data[:4] == b"caff":
        return True
    if data[:4] == b"riff":  # W64 GUID 前缀
        return True
    if data[:3] == b"ID3":
        # ID3v2 头（10 字节，synchsafe 长度）+ 其后至少一段音频数据
        size_bytes = data[6:10]
        return (len(data) >= 10 and data[3] in (2, 3, 4)
                and data[4] != 0xFF and data[5] != 0xFF
                and all(b < 0x80 for b in size_bytes)
                and 10 + int.from_bytes(size_bytes, "big") < len(data))
    # MPEG 音频帧同步（MP3）：版本/层/码率/采样率索引均须合法
    return (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
            and ((data[1] >> 3) & 0x03) != 0x01
            and ((data[1] >> 1) & 0x03) != 0x00
            and ((data[2] >> 4) & 0x0F) not in (0x00, 0x0F)
            and ((data[2] >> 2) & 0x03) != 0x03)


def _audio_reject_reason(data: bytes) -> str | None:
    """返回 None 表示可交给引擎；否则返回面向客户端的 400 文案。

    soundfile 可用时按它的口径只探容器头（与引擎批量 vLLM 路径同一库）：
    打不开即判为不可解码。旧 venv 未装或 libsndfile 加载失败时退化为容器
    签名校验。两路径的错误文案保持一致，客户端无需区分。"""
    if not data:
        return AUDIO_EMPTY_ERROR
    if _soundfile is not None:
        try:
            _soundfile.info(io.BytesIO(data))
        except _soundfile.LibsndfileError:
            return AUDIO_INVALID_ERROR
        return None
    return None if _has_audio_container(data) else AUDIO_INVALID_ERROR


@app.post("/v1/audio/transcriptions")
async def transcriptions(request: Request):
    """OpenAI 批量转写门面: 透传 multipart 表单, 仅把 model 字段改写为引擎注册名。

    引擎只认自己注册的模型名 (见 ENGINE_MODEL), 对外统一暴露 chobits-asr
    （兼容旧名 chii-asr）;
    文件与表单字段白名单 (language/prompt 等) 转发, 响应原样回传。"""
    # 限流前置：鉴权失败也计桶，在线爆破与未鉴权消耗都有成本
    if not _rate_ok(_client_ip(request.client.host if request.client else "unknown",
                               request.headers)):
        return JSONResponse({"error": "rate limit exceeded"}, status_code=429)
    if not _authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    # 审计日志（journald 自带时间戳）：key 哈希（未鉴权记 -）+ 客户端 IP + 请求体长度，
    # 不记明文 key；格式与 TTS 门面中间件审计行一致，同一套 grep/journalctl 可查
    digest = _auth.key_digest(extract_bearer_token(request.headers)) if _auth else "-"
    print(f"[audit] /v1/audio/transcriptions"
          f" key={digest}"
          f" ip={_client_ip(request.client.host if request.client else 'unknown', request.headers)}"
          f" len={request.headers.get('content-length', '?')}", file=sys.stderr)
    # 上传大小上限：Content-Length 预检 + 读入累计兜底（ chunked 可不带长度；
    # 不设限时整文件会双份驻留门面内存，并发大文件即内存/CPU DoS）
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_UPLOAD_BYTES:
                return JSONResponse({"error": "file too large"}, status_code=413)
        except ValueError:
            pass  # 非法 Content-Length 交给累计兜底
    data: dict = {}
    files: dict = {}
    total = 0
    for key, value in (await request.form()).multi_items():
        if key == "model":
            data[key] = ENGINE_MODEL
        elif isinstance(value, UploadFile):
            content = await value.read()
            total += len(content)
            if total > MAX_UPLOAD_BYTES:
                return JSONResponse({"error": "file too large"}, status_code=413)
            files[key] = (_sanitize_filename(value.filename), content, value.content_type)
        elif key in TRANSCRIPTION_ALLOWED_FIELDS:
            data[key] = value
    if "model" not in data:
        data["model"] = ENGINE_MODEL
    # 客户端输入预检：非音频/不可解码文件不得进引擎（vLLM 路径 sf.read 会抛
    # LibsndfileError → 500 → 被误映射成 502，并留下误导性内部栈）
    upload = files.get("file")
    if upload is not None:
        reason = _audio_reject_reason(upload[1])
        if reason:
            sys.stderr.write(f"[asr] rejected audio upload: {reason}"
                             f" ({len(upload[1])} bytes)\n")
            return JSONResponse({"error": reason}, status_code=400)
    try:
        resp = await _engine.post("/v1/audio/transcriptions", data=data, files=files,
                                  timeout=ENGINE_TIMEOUT)
    except httpx.HTTPError as e:
        return JSONResponse({"error": f"upstream error: {type(e).__name__}"},
                            status_code=502)
    # 引擎错误体不原样回传（含容器内路径/栈细节）：5xx 回写通用错误（对齐 TTS 门面
    # 做法），4xx 保留状态码语义但不带引擎内部细节；原文进门面日志排障
    if resp.status_code >= 400:
        sys.stderr.write(f"[asr] engine {resp.status_code}: {resp.content[:200]!r}\n")
        if resp.status_code >= 500:
            return JSONResponse(engine_error_body("asr"), status_code=502)
        return JSONResponse({"error": "transcription request rejected"},
                            status_code=resp.status_code)
    headers = filter_response_headers(resp.headers)
    return Response(content=resp.content, status_code=resp.status_code, headers=headers)


@app.websocket("/v1/realtime")
async def realtime(ws: WebSocket):
    """统一流式识别入口: 鉴权/限流/并发准入后交给当前后端的适配层。

    资源防护（引擎流式会话独占 GPU，不设防时挂死连接即可拖垮全服务）：
    每客户端身份（无身份回退每 IP）/ 全局并发上限、会话最长 WS_SESSION_MAX 秒；
    空闲超时与音频总量上限在适配层逐帧执行（backend_funasr）。"""
    # 限流前置（失败也计桶）；验签前置但此刻不核销 —— 见下方 accept 后的说明
    ip = _client_ip(ws.client.host if ws.client else "unknown", ws.headers)
    if not _rate_ok(ip):
        await ws.close(code=4429)
        return
    # WS 只认 Authorization 头与一次性票据；不再接受 ?api_key=（会进访问日志）。
    # 未配置 API_KEY 时不鉴权；票据仅用于携带身份、分摊并发配额，无效票据忽略。
    identity = None
    ticket_pending: tuple[str, int] | None = None  # 验签通过，accept 后才核销
    if _auth is None:
        ok, identity, ticket_pending = _ticket_verify(ws.query_params.get("ticket", ""))
        if not ok:
            identity, ticket_pending = None, None
    else:
        auth = ws.headers.get("Authorization", "")
        if not (auth.lower().startswith("bearer ") and _auth.key_ok(auth[7:].strip())):
            ok, identity, ticket_pending = _ticket_verify(ws.query_params.get("ticket", ""))
            if not ok:
                await ws.close(code=4401)
                return
    # 并发准入：票据携带身份时按身份计数（同一 NAT/出口 IP 下各客户端独立配额），
    # 无身份（旧票据 / API key 直连）回退按 IP 计数；全局上限不变。
    # 注意：此处拒绝（4429）不得消耗一次性票据，否则客户端并发重连风暴下
    # 被拒连接的票据已被烧掉，换票必然失败
    bucket = f"id:{identity}" if identity else f"ip:{ip}"
    global _ws_active_total
    # .get() 而非 defaultdict[bucket]：直接取值会在拒绝路径上留下 0 值残留项
    if _ws_active_total >= WS_MAX_GLOBAL or _ws_active.get(bucket, 0) >= WS_MAX_PER_CLIENT:
        await ws.close(code=4429)
        return
    # accept 在计数自增之前执行：弱网握手途中断连时 starlette 的 accept 会抛异常
    # ("Cannot call accept once disconnect message has been received")，此刻计数未动，
    # 无泄漏；票据同样不核销（与 mark_used 放在 accept 后同一语义）
    try:
        await ws.accept()
    except Exception:
        return
    # accept 后二次校验：accept 本身是 await（前置检查与自增之间的挂起点），并发
    # 握手可在前置检查后同时越过它——不在此处复核，每客户端/全局上限会被并发
    # 突发放大（每条连接独占一条引擎流式会话）。复核与自增之间无 await，单事件
    # 循环内原子完成；此刻拒绝在自增之前，同样不计数、不核销票据，与前置 4429
    # 路径同一语义
    if _ws_active_total >= WS_MAX_GLOBAL or _ws_active.get(bucket, 0) >= WS_MAX_PER_CLIENT:
        await ws.close(code=4429)
        return
    # accept 成功且复核通过后才占并发槽位并核销：任何路径计数配平（finally 必配平一次自增），
    # 并发超限/验签失败/accept 失败的拒绝路径一律不计数不烧票。
    # 剩余竞态窗口（验签→核销之间同 jti 一票多开可双双准入）见 _ticket_mark_used
    _ws_active[bucket] += 1
    _ws_active_total += 1
    if ticket_pending is not None:
        _ticket_mark_used(*ticket_pending)
    try:
        await asyncio.wait_for(backend.handle_realtime(ws, ENGINE_WS_URL),
                               timeout=WS_SESSION_MAX)
    except Exception as e:  # 适配层异常/会话超时都不暴露内部细节
        sys.stderr.write(f"[asr] realtime aborted: {type(e).__name__}: {e}\n")
        try:
            await ws.close(code=1011)
        except Exception:
            pass
    finally:
        _ws_active_total -= 1
        if _ws_active[bucket] <= 1:
            _ws_active.pop(bucket, None)
        else:
            _ws_active[bucket] -= 1


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else _getenv_int("PORT", 9881)
    scheme = "https" if SSL_CERTFILE else "http"
    if _auth is None:
        print("[warn] 未配置 CHOBITS_ASR_API_KEY，门面以无鉴权模式启动；"
              "公网部署请依赖每 IP 限流与 WS 并发上限", file=sys.stderr)
    if _soundfile is None:
        print("[warn] soundfile 不可用（未安装或 libsndfile 加载失败），"
              "批量转写音频预检降级为容器签名校验；安装后"
              "（pip install -r requirements.txt）恢复与引擎批量 vLLM 路径同库预检",
              file=sys.stderr)
    print(f"[asr] {scheme}://{BIND}:{port}  backend={BACKEND}"
          f"  /healthz /healthz/deep /v1/models /v1/audio/transcriptions /v1/realtime"
          f" → {ENGINE_HTTP_URL} / {ENGINE_WS_URL}", file=sys.stderr)
    uvicorn.run(app, host=BIND, port=port,
                ssl_certfile=SSL_CERTFILE or None, ssl_keyfile=SSL_KEYFILE or None,
                limit_concurrency=128, timeout_keep_alive=30)


if __name__ == "__main__":
    main()
