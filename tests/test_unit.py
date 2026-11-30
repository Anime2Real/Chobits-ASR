"""tools/server.py 纯逻辑单元测试：票据核销 / 配置容错 / XFF（不触网络）。"""
import base64
import builtins
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import server
from asr_compat import getenv, migrate_legacy_env
from conftest import make_ticket


# --- _ticket_verify / _ticket_mark_used ---------------------------------------

def test_ticket_old_3part_format_valid():
    ok, identity, pending = server._ticket_verify(make_ticket())
    assert ok is True
    assert identity is None
    assert pending is not None


def test_ticket_new_4part_format_extracts_identity():
    ticket = make_ticket(identity="acct:user-42")
    ok, identity, pending = server._ticket_verify(ticket)
    assert ok is True
    assert identity == "acct:user-42"
    assert pending == ("jti-1", int(ticket.split(".")[0]))


def test_ticket_guest_identity():
    ok, identity, _ = server._ticket_verify(make_ticket(identity="guest:abc123"))
    assert ok is True
    assert identity == "guest:abc123"


def test_ticket_bad_signature_rejected():
    ticket = make_ticket(identity="acct:u1")
    parts = ticket.split(".")
    parts[-1] = "0" * 32
    ok, identity, pending = server._ticket_verify(".".join(parts))
    assert ok is False
    assert identity is None
    assert pending is None


def test_ticket_non_ascii_sig_rejected_not_500():
    # 非 ASCII 签名：旧实现 hmac.compare_digest 抛 TypeError → 握手 500；
    # 现必须安静拒收（4401 由 realtime()  close code 表达）
    ticket = make_ticket(identity="acct:u1")
    parts = ticket.split(".")
    parts[-1] = "签" * 16
    assert not parts[-1].isascii()
    ok, identity, pending = server._ticket_verify(".".join(parts))
    assert ok is False
    assert identity is None
    assert pending is None


def test_ticket_non_hex_ascii_sig_rejected():
    # ASCII 但非 32 位小写 hex（错长度/含字母表外字符）同样前置拒收
    ticket = make_ticket(identity="acct:u1")
    parts = ticket.split(".")
    parts[-1] = "z" * 32
    assert server._ticket_verify(".".join(parts))[0] is False
    parts[-1] = "a" * 31
    assert server._ticket_verify(".".join(parts))[0] is False


def test_ticket_wrong_secret_rejected():
    ok, _, _ = server._ticket_verify(make_ticket(secret="other-secret"))
    assert ok is False


def test_ticket_expired_rejected():
    ok, _, _ = server._ticket_verify(make_ticket(exp=int(time.time()) - 1))
    assert ok is False


def test_ticket_malformed_rejected():
    assert server._ticket_verify("")[0] is False
    assert server._ticket_verify("a.b")[0] is False
    assert server._ticket_verify("a.b.c.d.e")[0] is False
    assert server._ticket_verify("notanint.jti.sig")[0] is False


def test_ticket_empty_jti_rejected():
    exp = int(time.time()) + 60
    assert server._ticket_verify("%d..%s" % (exp, "0" * 32))[0] is False


def test_ticket_invalid_idb64_rejected():
    # 签名合法但 idb64 解不出身份 → 拒绝（构造：正常票据换掉 idb64 后重签）
    exp = int(time.time()) + 60
    jti = "jti-badid"
    idb64 = "a"  # 长度 %4==1，补 padding 也无法解码
    import hashlib
    import hmac
    signed = "asr-realtime.%d.%s.%s" % (exp, jti, idb64)
    sig = hmac.new(server.TICKET_SECRET.encode(),
                   signed.encode(), hashlib.sha256).hexdigest()[:32]
    ok, _, _ = server._ticket_verify("%d.%s.%s.%s" % (exp, jti, idb64, sig))
    assert ok is False


def test_ticket_verify_does_not_consume():
    # 验签本身不核销：同一票据在未 mark_used 前可重复通过查重
    ticket = make_ticket(jti="jti-pending")
    assert server._ticket_verify(ticket)[0] is True
    assert server._ticket_verify(ticket)[0] is True
    assert "jti-pending" not in server._used_tickets


def test_ticket_jti_single_use_after_mark_used():
    # 核销（accept 后由门面调用 _ticket_mark_used）后 60s 窗口内重放必须被拒
    ticket = make_ticket(jti="jti-once")
    ok, _, pending = server._ticket_verify(ticket)
    assert ok is True
    server._ticket_mark_used(*pending)
    assert server._ticket_verify(ticket)[0] is False


def test_ticket_distinct_jti_both_valid():
    assert server._ticket_verify(make_ticket(jti="jti-a"))[0] is True
    assert server._ticket_verify(make_ticket(jti="jti-b"))[0] is True


def test_ticket_verify_purges_expired_used_jti():
    ticket = make_ticket(jti="jti-old", exp=int(time.time()) + 1)
    ok, _, pending = server._ticket_verify(ticket)
    assert ok is True
    server._ticket_mark_used(*pending)
    server._used_tickets["jti-old"] = int(time.time()) - 1  # 模拟已过期
    server._ticket_verify(make_ticket(jti="jti-new"))
    assert "jti-old" not in server._used_tickets


def test_ticket_no_secret_rejects(monkeypatch):
    monkeypatch.setattr(server, "TICKET_SECRET", "")
    ok, _, _ = server._ticket_verify(make_ticket())
    assert ok is False


# --- _getenv_int / _getenv_float ---------------------------------------------

def test_getenv_int_valid(monkeypatch):
    monkeypatch.setenv("CHOBITS_ASR_FOO", "42")
    assert server._getenv_int("FOO", 7) == 42


def test_getenv_int_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("CHOBITS_ASR_FOO", "abc")
    assert server._getenv_int("FOO", 7) == 7


def test_getenv_int_empty_falls_back(monkeypatch):
    monkeypatch.delenv("CHOBITS_ASR_FOO", raising=False)
    assert server._getenv_int("FOO", 7) == 7


def test_getenv_float_valid(monkeypatch):
    monkeypatch.setenv("CHOBITS_ASR_BAR", "2.5")
    assert server._getenv_float("BAR", 1.0) == 2.5


def test_getenv_float_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("CHOBITS_ASR_BAR", "1.5x")
    assert server._getenv_float("BAR", 1.0) == 1.0


# --- CHOBITS_ASR_ENGINE_TIMEOUT -------------------------------------------------

def test_engine_timeout_default_300():
    # 批量透传引擎调用的默认超时（conftest 未设 CHOBITS_ASR_ENGINE_TIMEOUT）：
    # 与旧客户端硬编码 httpx.Timeout(300.0) 同口径
    assert server.ENGINE_TIMEOUT == 300.0


def test_engine_timeout_env_parse(monkeypatch):
    monkeypatch.setenv("CHOBITS_ASR_ENGINE_TIMEOUT", "600.5")
    assert server._getenv_float("ENGINE_TIMEOUT", 300.0) == 600.5


# --- WS 资源防护启动校验 ---------------------------------------------------------

@pytest.mark.parametrize("var", ["CHOBITS_ASR_WS_MAX_PER_CLIENT",
                                 "CHOBITS_ASR_WS_MAX_GLOBAL",
                                 "CHOBITS_ASR_WS_SESSION_MAX"])
@pytest.mark.parametrize("value", ["0", "-1"])
def test_ws_guard_non_positive_rejected_at_startup(var, value):
    # 资源防护非正值旧行为是 EnvConfig 静默接受，运行期才表现为流式全拒/秒断；
    # 现在必须启动即 sys.exit 明确报错（子进程重导 server.py 走模块级校验）
    env = dict(os.environ, **{var: value})
    env["PYTHONPATH"] = os.pathsep.join(
        [os.path.dirname(server.__file__), os.environ.get("PYTHONPATH", "")])
    proc = subprocess.run([sys.executable, "-c", "import server"],
                          env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert var in proc.stderr
    assert "必须为正数" in proc.stderr


# --- 命名迁移兼容（旧 CHII_ASR_* → 新 CHOBITS_ASR_*） -------------------------

def test_legacy_env_migrates_to_new_prefix():
    env = {"CHII_ASR_API_KEY": "old", "CHII_ASR_RATE_LIMIT": "7"}
    migrated = migrate_legacy_env(env)
    assert env["CHOBITS_ASR_API_KEY"] == "old"
    assert env["CHOBITS_ASR_RATE_LIMIT"] == "7"
    assert set(migrated) == {"CHII_ASR_API_KEY", "CHII_ASR_RATE_LIMIT"}


def test_new_prefix_wins_over_legacy():
    env = {"CHOBITS_ASR_API_KEY": "new", "CHII_ASR_API_KEY": "old"}
    migrate_legacy_env(env)
    assert env["CHOBITS_ASR_API_KEY"] == "new"


def test_getenv_legacy_fallback(monkeypatch):
    monkeypatch.delenv("CHOBITS_ASR_COMPAT_FOO", raising=False)
    monkeypatch.setenv("CHII_ASR_COMPAT_FOO", "legacy")
    assert getenv("COMPAT_FOO") == "legacy"
    monkeypatch.setenv("CHOBITS_ASR_COMPAT_FOO", "new")
    assert getenv("COMPAT_FOO") == "new"


def test_server_boots_with_legacy_env_only():
    # 真实启动路径：只设置旧 CHII_ASR_* 时，门面仍能读到 key/ticket，并暴露新模型名
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHOBITS_ASR_")}
    env.update({
        "CHII_ASR_API_KEY": "legacy-key",
        "CHII_ASR_TICKET_SECRET": "legacy-secret",
        "PYTHONPATH": os.pathsep.join(
            [os.path.dirname(server.__file__), os.environ.get("PYTHONPATH", "")]),
    })
    code = (
        "import server;"
        "assert server.API_KEY == 'legacy-key';"
        "assert server.TICKET_SECRET == 'legacy-secret';"
        "assert server.ASR_MODEL == 'chobits-asr';"
        "print('ok')"
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


# --- _client_ip ----------------------------------------------------------------

def test_client_ip_loopback_trusts_xff_last_hop():
    headers = {"x-forwarded-for": "1.1.1.1, 2.2.2.2, 203.0.113.9"}
    assert server._client_ip("127.0.0.1", headers) == "203.0.113.9"


def test_client_ip_loopback_without_xff():
    assert server._client_ip("127.0.0.1", {}) == "127.0.0.1"


def test_client_ip_direct_ignores_xff():
    headers = {"x-forwarded-for": "203.0.113.9"}
    assert server._client_ip("198.51.100.7", headers) == "198.51.100.7"


# --- 鉴权 helper -----------------------------------------------------------------

def test_authorized_bearer_only():
    ok_req = SimpleNamespace(headers={"Authorization": "Bearer test-asr-key"})
    assert server._authorized(ok_req) is True
    no_header = SimpleNamespace(headers={})
    assert server._authorized(no_header) is False
    basic = SimpleNamespace(headers={"Authorization": "Basic test-asr-key"})
    assert server._authorized(basic) is False
    wrong = SimpleNamespace(headers={"Authorization": "Bearer wrong"})
    assert server._authorized(wrong) is False


def test_authorized_open_when_no_key(monkeypatch):
    monkeypatch.setattr(server, "_auth", None)
    assert server._authorized(SimpleNamespace(headers={})) is True
    # 免鉴权模式下 Authorization 头不参与判定
    assert server._authorized(SimpleNamespace(
        headers={"Authorization": "Bearer wrong"})) is True


def test_main_warns_when_no_key(monkeypatch, capsys):
    monkeypatch.setattr(server, "_auth", None)
    monkeypatch.setattr(server.sys, "argv", ["server.py"])
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: None)
    server.main()
    assert "未配置 CHOBITS_ASR_API_KEY" in capsys.readouterr().err


def test_main_warns_when_soundfile_unavailable(monkeypatch, capsys):
    # soundfile 不可用（未装 / libsndfile 加载失败）时启动必须继续并明确告警
    monkeypatch.setattr(server, "_soundfile", None)
    monkeypatch.setattr(server.sys, "argv", ["server.py"])
    monkeypatch.setattr(server.uvicorn, "run", lambda *args, **kwargs: None)
    server.main()
    assert "soundfile 不可用" in capsys.readouterr().err


def test_sanitize_filename():
    assert server._sanitize_filename("../../etc/passwd") == "passwd"
    assert server._sanitize_filename("a b/c;rm -rf.wav") == "c_rm_-rf.wav"
    assert server._sanitize_filename("") == "audio.bin"
    assert server._sanitize_filename("...") == "audio.bin"


# --- 批量转写音频预检（soundfile 与容器签名两条路径） ------------------------------

# soundfile 不支持、生产 vLLM 路径（sf.read）同样解不了的容器：预检必须 400
M4A_BYTES = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32
WEBM_BYTES = b"\x1aE\xdf\xa3" + b"\x00" * 32
AAC_ADTS_BYTES = b"\xff\xf1\x50\x80\x00\x1f\xfc" + b"\x00" * 16
WMA_BYTES = (b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"
             b"\xa6\xd9\x00\xaa\x00\x62\xce\x6c" + b"\x00" * 16)
AMR_BYTES = b"#!AMR\n" + b"\x00" * 16


def _raising_import(name, exc):
    real_import = builtins.__import__

    def fake_import(module_name, *args, **kwargs):
        if module_name == name:
            raise exc
        return real_import(module_name, *args, **kwargs)

    return fake_import


def test_load_soundfile_falls_back_on_import_error(monkeypatch):
    monkeypatch.setattr(builtins, "__import__",
                        _raising_import("soundfile", ImportError("simulated missing")))
    assert server._load_soundfile() is None


def test_load_soundfile_falls_back_on_missing_libsndfile(monkeypatch):
    # soundfile 已安装但 libsndfile 加载失败时 import 抛 OSError，不得阻断启动
    monkeypatch.setattr(builtins, "__import__",
                        _raising_import("soundfile", OSError("sndfile library not found")))
    assert server._load_soundfile() is None


def test_has_audio_container_accepts_wav_and_common_formats():
    assert server._has_audio_container(server.PROBE_WAV)
    # FLAC: fLaC + STREAMINFO(34 字节) 首块
    assert server._has_audio_container(
        b"fLaC" + b"\x00" + (34).to_bytes(3, "big") + b"\x00" * 34)
    # MP3: MPEG1 Layer III 帧同步
    assert server._has_audio_container(b"\xff\xfb\x90\x64" + b"\x00" * 100)
    # OGG / AIFF / AU
    assert server._has_audio_container(b"OggS\x00" + b"\x00" * 30)
    assert server._has_audio_container(b"FORM\x00\x00\x00\x00AIFF" + b"\x00" * 8)
    assert server._has_audio_container(b".snd\x00\x00\x00\x18" + b"\x00" * 16)


def test_has_audio_container_rejects_non_audio_and_corrupt_wav():
    assert not server._has_audio_container(b"")
    assert not server._has_audio_container(b"this is not audio")
    assert not server._has_audio_container(b"<html>not audio</html>")
    assert not server._has_audio_container(
        b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 32)
    # fmt chunk 长度越界：stdlib wave 抛裸 RuntimeError，必须按损坏输入拒绝而不是 500
    huge_fmt = (server.PROBE_WAV[:16] + (0xFFFFFFF0).to_bytes(4, "little")
                + server.PROBE_WAV[20:])
    assert not server._has_audio_container(huge_fmt)


def test_has_audio_container_rejects_soundfile_unsupported_containers():
    # soundfile（及生产 vLLM 的 sf.read）解不了的容器不得按音频签名放行，
    # 否则门面会把客户端格式问题送进引擎变成 502
    for data in (M4A_BYTES, WEBM_BYTES, AAC_ADTS_BYTES, WMA_BYTES, AMR_BYTES):
        assert not server._has_audio_container(data)


def test_audio_reject_reason_fallback(monkeypatch):
    monkeypatch.setattr(server, "_soundfile", None)
    assert server._audio_reject_reason(server.PROBE_WAV) is None
    assert server._audio_reject_reason(b"") == server.AUDIO_EMPTY_ERROR
    assert server._audio_reject_reason(b"not audio") == server.AUDIO_INVALID_ERROR
    assert server._audio_reject_reason(M4A_BYTES) == server.AUDIO_INVALID_ERROR
    assert server._audio_reject_reason(WEBM_BYTES) == server.AUDIO_INVALID_ERROR


@pytest.mark.skipif(server._soundfile is None, reason="需要 soundfile 解码路径")
def test_audio_reject_reason_soundfile_rejects_unsupported_containers():
    # 生产 vLLM 路径 sf.read 也解不了 m4a/webm/aac/wma：必须 400，不能放行成 502
    for data in (M4A_BYTES, WEBM_BYTES, AAC_ADTS_BYTES, WMA_BYTES, AMR_BYTES):
        assert server._audio_reject_reason(data) == server.AUDIO_INVALID_ERROR


@pytest.mark.skipif(server._soundfile is None, reason="需要 soundfile 解码路径")
def test_audio_reject_reason_soundfile_corrupt_format_still_400():
    # soundfile 支持的格式打不开即损坏（只有容器签名不够），不得放行给引擎
    assert server._audio_reject_reason(
        b"OggS\x00" + b"\x00" * 64) == server.AUDIO_INVALID_ERROR


# --- 深检探测音频 ---------------------------------------------------------------

def test_probe_wav_is_valid_short_16k_mono_wav():
    # 内置探测音频必须是合法、极短的 16kHz 16bit 单声道 WAV（深检走引擎批量转写路径）
    import io
    import wave
    with wave.open(io.BytesIO(server.PROBE_WAV), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        assert 0 < w.getnframes() <= 16000  # ≤1s
