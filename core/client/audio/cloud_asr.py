# coding: utf-8
"""
在线识别 (本地改 2026-09-25): 流式 (CloudStream, 边说边出字) 与非流式 (BatchASR, 松开后整段上传)
两者接口相同: feed() 录音块 -> finish(timeout) 取文字 / cancel(); 由 create() 按托盘「识别」的选择创建, 本地返回 None.

流式 - 千问:

按住快捷键期间把 16 kHz 音频实时推给百炼 qwen-audio-3.1-asr-flash-streaming (DashScope run-task 协议),
中间结果回调给界面显示; 松开后取最终结果交给服务端 (AudioMessage.text), 服务端据此跳过本地识别.
任何失败 (没 key / 连不上 / 报错 / 超时) 都只返回 None, 由本地识别兜底, 不阻塞录音.

实测 (2026-09-25, 同一段 55s 录音): 文字刷新间隔中位 0.92s, 说完后 0.09s 出最后一句; 准确度高于本地 Qwen3-ASR.
qwen3-asr-flash-realtime 固定 2s 刷新一次, 太卡, 不用.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
import uuid
from typing import Callable, Optional

import numpy as np

from config_client import ClientConfig as Config
from . import logger

URL = 'wss://dashscope.aliyuncs.com/api-ws/v1/inference'
_CONNECT_TIMEOUT = 2.0


# 托盘「识别」的选项: key -> (菜单名, 类型, 模型, 需要的 key 环境变量). 价格见 core/tools/asr_usage.PRICES
ENGINES = {
    'qwen-stream': ('千问 qwen-audio-3.1', 'stream', 'qwen-audio-3.1-asr-flash-streaming', 'DASHSCOPE_API_KEY'),
    'doubao-stream': ('豆包 Seed-ASR 2.0', 'stream', 'doubao-seed-asr-2.0', 'VOLC_ASR_API_KEY'),
    'doubao-batch': ('豆包 Seed-ASR 2.0', 'batch', 'doubao-seed-asr-2.0-nostream', 'VOLC_ASR_API_KEY'),
    'qwen-batch': ('千问 qwen3-asr-flash', 'batch', 'qwen3-asr-flash', 'DASHSCOPE_API_KEY'),
    'zhipu-batch': ('智谱 glm-asr-2512', 'batch', 'glm-asr-2512', 'ZHIPU_API_KEY'),
    'mimo-batch': ('小米 mimo-v2.5-asr', 'batch', 'mimo-v2.5-asr', 'MIMO_API_KEY'),
    'step-batch': ('阶跃 stepaudio-2.5-asr（余额）', 'batch', 'stepaudio-2.5-asr', 'STEP_API_KEY'),
    'step-plan-batch': ('阶跃 stepaudio-2.5-asr（订阅）', 'batch', 'stepaudio-2.5-asr', 'STEP_API_KEY'),
    'minimax-batch': ('MiniMax asr-1.0', 'batch', 'asr-1.0', 'MINIMAX_API_KEY'),
    'local': ('本地（托盘「模型」里选）', 'local', '', ''),
}
_ALIASES = {'cloud': 'qwen-stream'}   # 旧配置值


def engine_key() -> str:
    k = getattr(Config, 'asr_engine', 'local')
    k = _ALIASES.get(k, k)
    return k if k in ENGINES else 'local'


def _has_key(env: str) -> bool:
    pid = {'MINIMAX_API_KEY': 'minimax', 'MIMO_API_KEY': 'mimo', 'ZHIPU_API_KEY': 'zhipu', 'KIMI_API_KEY': 'kimi'}.get(env)
    if pid:          # 与二次整理共用 key
        from core.tools.polish_providers import api_key
        try:
            return bool(api_key(pid))
        except RuntimeError:
            return False
    from core.tools.polish_providers import env_key
    return bool(env_key(env))


def available() -> bool:
    _, kind, _, env = ENGINES[engine_key()]
    return kind != 'local' and _has_key(env)


# ---- 失败提示: 云端出问题时在胶囊下方的气泡里提示 (不只写日志). 同一引擎同一类错误 10 分钟内只提示一次 ----
_ALERT_GAP = 600
_alerted: dict = {}
_HINTS = {'balance': ('余额不足', '去控制台充值，或在设置里换引擎'),
          'auth': ('key 无效或服务没开通', '检查环境变量里的 key，或在设置里换引擎'),
          'nokey': ('没设置 key', '在用户环境变量里加上 key，或在设置里换引擎'),
          'rate': ('请求太频繁被限流', '稍后会自动恢复'),
          'timeout': ('响应超时', '网络慢或服务繁忙，下一句会再试'),
          'net': ('连不上服务', '检查网络，下一句会再试'),
          'error': ('接口报错', '详情见 logs/client_latest.log')}


def classify(code, text: str = '') -> str:
    """HTTP 状态码 / 厂商错误码 + 错误文字 -> 错误类别 (_HINTS 的键)"""
    t = f'{code} {text}'.lower()
    # 'left credit' = 阶跃 Step Plan 订阅额度用尽时返回 429 {"message":"you have no left credit for step plan"}; 不算限流
    if any(k in t for k in ('1113', '余额', 'balance', 'insufficient', 'quota', 'arrearage', '欠费', 'left credit')):
        return 'balance'
    if code in (401, 403) or any(k in t for k in ('not granted', 'invalid api', 'invalidapikey', 'unauthorized', 'access denied', '鉴权')):
        return 'auth'
    if code == 429 or 'too many' in t or 'rate limit' in t:
        return 'rate'
    return 'error'


def classify_exc(e: BaseException) -> tuple:
    """异常 -> (类别, 给日志的详情). HTTPError 读出响应体里的厂商错误码"""
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read()[:300].decode('utf-8', 'replace')
        except Exception:
            body = ''
        return classify(e.code, body), f'HTTP {e.code} {body}'
    status = getattr(getattr(e, 'response', None), 'status_code', None)   # websockets 握手被拒 (InvalidStatus)
    if status:
        return classify(status, f'{type(e).__name__}: {e}'), f'HTTP {status} {e}'[:200]
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
        return 'timeout', type(e).__name__
    if isinstance(e, (ConnectionError, OSError)):
        return 'net', f'{type(e).__name__}: {e}'
    return 'error', f'{type(e).__name__}: {e}'


_PERSISTENT = {'balance', 'auth', 'nokey'}      # 不会自己好的: 每句都提示 (用户 2026-09-26: 只提示一次就不知道后面都在用本地)


def vendor(model_or_key: str) -> str:
    """引擎 key 或模型名 -> 厂商名 (提示里用)"""
    for k, (name, _, model, _) in ENGINES.items():
        if model_or_key in (k, model):
            return name.split()[0]
    return model_or_key


_chain_running = False       # 候补链进行中: 失败提示说"换候补", 不说"改用本地"


def alert(kind: str, model: str = '') -> None:
    """胶囊下方气泡提示. 10 分钟内首次: 两行 (原因 + 怎么办) 停 5 秒;
    之后: 余额 / key 类每句一行短提示停 2 秒, 超时 / 网络类不再提示 (偶发, 下一句多半就好了)"""
    vendor_name = vendor(model or engine_key())
    now = time.monotonic()
    first = now - _alerted.get((vendor_name, kind), -_ALERT_GAP) >= _ALERT_GAP
    if not first and kind not in _PERSISTENT:
        return
    if first:
        _alerted[(vendor_name, kind)] = now
    what, todo = _HINTS.get(kind, _HINTS['error'])
    then = '换候补' if _chain_running else '改用了本地识别'
    text, sec = (f'{vendor_name}：{what}，这句{then}\n{todo}', 5.0) if first else (f'{vendor_name}不可用（{what}），这句{then}', 2.0)
    try:
        from core.ui import live_bubble      # 胶囊下方的小气泡 (琥珀色字), 不弹大框
        live_bubble.notice(text, seconds=sec)
    except Exception as e:
        logger.debug(f'弹失败提示失败: {e}')


def end_punc(text: str) -> str:
    """云端结果结尾没有标点时补上 (阶跃 / 智谱 / MiniMax 常不带句末标点; 延迟补标点只补被删掉的, 补不了本来就没有的).
    以 吗 / 呢 结尾补问号, 其余补句号; 末尾已有任何标点或符号的不动"""
    t = text.rstrip()
    if not t or not (t[-1].isalnum() or '一' <= t[-1] <= '鿿'):
        return text
    return t + ('？' if t[-1] in '吗呢' else '。')


def fallback_keys() -> list:
    """候补链: 设置里的顺序, 去掉主力 / 流式 / 没 key 的, 走到第一个本地模型为止 (本地一定出结果, 后面的用不到)"""
    out = []
    for k in getattr(Config, 'asr_fallback', None) or []:
        if k.startswith('local:'):
            break
        if k != engine_key() and k in ENGINES and ENGINES[k][1] == 'batch' and _has_key(ENGINES[k][3]):
            out.append(k)
    return out


def _make(key: str, on_partial):
    _, kind, model, _ = ENGINES[key]
    if model.startswith('doubao'):
        return VolcStream(on_partial, model)
    return BatchASR(model, step_plan=(key == 'step-plan-batch')) if kind == 'batch' else CloudStream(on_partial, model)


def create(on_partial: Callable[[str], None]):
    """按当前选择建一句话的识别实例; 有候补时包成 Chain; 本地 (或主力没 key 又没候补) 返回 None"""
    key = engine_key()
    if ENGINES[key][1] == 'local':
        return None
    primary = _make(key, on_partial) if available() else None
    if primary is None:
        alert('nokey')
    fbs = fallback_keys()
    if not fbs:
        return primary
    return Chain(key, primary, fbs)


def finish_timeout() -> float:
    """松开后等在线结果的上限: 流式只等收尾 (快); 非流式要上传 + 整段识别 (55s 录音实测 1.7~2.1s)"""
    if ENGINES[engine_key()][1] == 'stream':
        return getattr(Config, 'asr_cloud_timeout', 1.5)
    return getattr(Config, 'asr_batch_timeout', 6.0)


class CloudStream:
    """一句话一个实例: start() -> feed() ... -> finish() / cancel()"""

    def __init__(self, on_partial: Callable[[str], None], model: str = 'qwen-audio-3.1-asr-flash-streaming'):
        self._on_partial, self._model = on_partial, model
        self._ws = None
        self._tid = uuid.uuid4().hex
        self._pending: list[bytes] = []       # 连上之前录到的音频
        self._started = asyncio.Event()
        self._finished = asyncio.Event()
        self._failed = False
        self._sentences: list[str] = []       # 已结束的句子
        self._current = ''                    # 正在说的这句 (会被改写)
        self._shown = ''
        self._usage, self._samples, self._recorded = None, 0, False   # 计费: 最后一次报的累计 usage / 送出的样点数
        self._t0 = time.perf_counter()
        self._tasks = [asyncio.create_task(self._run())]

    # ---- 对外 ----
    def feed(self, pcm16k: np.ndarray) -> None:
        """16 kHz float32 单声道 -> int16 字节, 连上前先攒着"""
        if self._failed:
            return
        data = (np.clip(pcm16k, -1, 1) * 32767).astype(np.int16).tobytes()
        self._samples += len(pcm16k)
        if self._started.is_set() and self._ws is not None:
            self._tasks.append(asyncio.create_task(self._send(data)))
        else:
            self._pending.append(data)

    async def finish(self, timeout: float) -> Optional[str]:
        """松开后调用: 通知结束, 最多等 timeout 秒拿最终结果; 失败 / 超时返回 None"""
        t = time.perf_counter()
        try:
            await asyncio.wait_for(self._started.wait(), timeout)
            if self._failed:
                return None
            await self._send_finish()
            await asyncio.wait_for(self._finished.wait(), max(0.05, timeout - (time.perf_counter() - t)))
        except Exception as e:
            logger.warning(f'在线识别未在 {timeout}s 内给出结果, 用本地识别 ({type(e).__name__}: {e})')
            if not self._failed:          # 已失败的 (_run 里弹过) 不重复弹
                alert(classify_exc(e)[0])
            self.cancel()
            return None
        ok, text = not self._failed, self._text()
        self.cancel()                         # 收尾关连接 (会置 _failed, 所以先记下 ok)
        if not ok:
            return None
        logger.info(f'在线识别 松开后 {time.perf_counter() - t:.2f}s 出结果 ({len(text)} 字)')
        return end_punc(text)

    def cancel(self) -> None:
        if not self._recorded and self._samples:   # 每句只记一次账 (正常结束 / 超时 / 静音取消都经过这里)
            self._recorded = True
            try:
                from core.tools import asr_usage
                asr_usage.add(self._model, self._usage, self._samples / 16000)
            except Exception as e:
                logger.debug(f'记录在线识别用量失败: {e}')
        self._failed = True
        for tk in self._tasks:
            tk.cancel()
        if self._ws is not None:
            asyncio.create_task(self._close())

    # ---- 内部 ----
    def _text(self) -> str:
        return ''.join(self._sentences) + self._current

    async def _close(self):
        try:
            await self._ws.close()
        except Exception:
            pass

    async def _send(self, data: bytes):
        try:
            await self._ws.send(self._pack(data))
        except Exception:
            pass

    def _pack(self, data: bytes) -> bytes:
        return data

    async def _send_finish(self):
        await self._ws.send(json.dumps({'header': {'action': 'finish-task', 'task_id': self._tid, 'streaming': 'duplex'},
                                        'payload': {'input': {}}}))

    async def _run(self):
        from websockets.asyncio.client import connect
        try:
            self._ws = await asyncio.wait_for(connect(URL, additional_headers={
                'Authorization': f'bearer {_dashscope_key()}'}, max_size=2 ** 20), _CONNECT_TIMEOUT)
            await self._ws.send(json.dumps({
                'header': {'action': 'run-task', 'task_id': self._tid, 'streaming': 'duplex'},
                'payload': {'task_group': 'audio', 'task': 'asr', 'function': 'recognition',
                            'model': self._model,
                            'parameters': {'format': 'pcm', 'sample_rate': 16000}, 'input': {}}}))
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    continue
                ev = json.loads(raw)
                name = ev.get('header', {}).get('event')
                if name == 'task-started':
                    logger.debug(f'在线识别已连接 {time.perf_counter() - self._t0:.2f}s, 补发 {len(self._pending)} 块')
                    for d in self._pending:
                        await self._ws.send(d)
                    self._pending.clear()
                    self._started.set()
                elif name == 'result-generated':
                    if ev['payload'].get('usage'):
                        self._usage = ev['payload']['usage']      # 整段累计值, 取最后一次
                    s = ev['payload'].get('output', {}).get('sentence') or {}
                    if s.get('heartbeat'):
                        continue
                    if s.get('sentence_end'):
                        self._sentences.append(s.get('text', '')); self._current = ''
                    else:
                        self._current = s.get('text', '')
                    text = self._text()
                    if text != self._shown:
                        self._shown = text
                        try:
                            self._on_partial(text)
                        except Exception as e:
                            logger.debug(f'显示中间结果失败: {e}')
                elif name == 'task-finished':
                    self._finished.set()
                    return
                elif name == 'task-failed':
                    code, msg = ev['header'].get('error_code'), ev['header'].get('error_message')
                    logger.warning(f'在线识别失败: {code} {msg}')
                    alert(classify(code, msg or ''))
                    break
        except asyncio.CancelledError:
            return
        except Exception as e:
            kind, detail = classify_exc(e)
            logger.warning(f'在线识别连接失败, 用本地识别: {detail}')
            alert(kind)
        self._failed = True
        self._started.set()      # 唤醒 finish() 的等待, 让它立刻走兜底
        self._finished.set()


class VolcStream(CloudStream):
    """豆包流式语音识别 2.0 (火山引擎 bigmodel_async 二进制协议). 开二遍识别: 边说边出字, 每个分句停顿后用非流式模型重识别.
    2026-09-26 实测同一段 20s 录音: 刷新中位 0.42s, 松开后 0.85s 出最终结果; 准确度不如千问 (PostgreSQL -> Postgres Circle).
    非流式 (model 以 -nostream 结尾): 同一资源的 bigmodel_nostream 接口, 录音时照样边录边传但不出字, 松开后一次给结果, 更准;
    实测同一段 20s 录音松开后 0.96s. 录音文件识别极速版 (volc.bigasr.auc_turbo) 更合适但未开通 (403)."""
    URL = 'wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async'
    URL_NOSTREAM = 'wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream'
    RESOURCE = 'volc.seedasr.sauc.duration'      # 流式 2.0 小时版; 控制台里的实例名不用管
    CHUNK = 3200                                  # 攒够 200ms 再发 (官方: 双向流式 200ms 一包性能最好)

    def __init__(self, on_partial, model='doubao-seed-asr-2.0'):
        self._buf, self._nostream = [], model.endswith('-nostream')
        super().__init__((lambda _t: None) if self._nostream else on_partial, model)

    def feed(self, pcm16k: np.ndarray) -> None:
        self._buf.append(pcm16k)
        if sum(len(x) for x in self._buf) >= self.CHUNK:
            super().feed(np.concatenate(self._buf))
            self._buf = []

    @staticmethod
    def _frame(mtype: int, flags: int, serial: int, payload: bytes) -> bytes:
        import gzip
        body = gzip.compress(payload)
        return bytes([0x11, (mtype << 4) | flags, (serial << 4) | 1, 0]) + len(body).to_bytes(4, 'big') + body

    def _pack(self, data: bytes) -> bytes:
        return self._frame(0b0010, 0, 0, data)

    async def _send_finish(self):
        rest, self._buf = self._buf, []
        tail = (np.clip(np.concatenate(rest), -1, 1) * 32767).astype(np.int16).tobytes() if rest else b''
        self._samples += len(tail) // 2
        await self._ws.send(self._frame(0b0010, 0b0010, 0, tail))       # 最后一包 (可为空)

    async def _run(self):
        import gzip
        from websockets.asyncio.client import connect
        from core.tools.polish_providers import env_key
        from core.tools.terms import load_terms
        try:
            self._ws = await asyncio.wait_for(connect(self.URL_NOSTREAM if self._nostream else self.URL, additional_headers={
                'X-Api-Key': env_key('VOLC_ASR_API_KEY'), 'X-Api-Resource-Id': self.RESOURCE,
                'X-Api-Connect-Id': self._tid}, max_size=2 ** 22), _CONNECT_TIMEOUT)
            req = {'user': {'uid': 'capswriter'}, 'audio': {'format': 'pcm', 'rate': 16000, 'bits': 16, 'channel': 1},
                   'request': {'model_name': 'bigmodel', 'enable_itn': True, 'enable_punc': True,
                               'enable_nonstream': not self._nostream, 'result_type': 'full'}}
            words = [w.strip() for w in load_terms().split(',') if w.strip()][:5000 if self._nostream else 30]  # 热词上限: 双向流式 100 token, nostream 5000 词
            if words:
                req['request']['corpus'] = {'context': json.dumps({'hotwords': [{'word': w} for w in words]}, ensure_ascii=False)}
            await self._ws.send(self._frame(0b0001, 0, 0b0001, json.dumps(req).encode()))
            logger.debug(f'豆包在线识别已连接 {time.perf_counter() - self._t0:.2f}s '
                         f'logid={self._ws.response.headers.get("X-Tt-Logid")}, 补发 {len(self._pending)} 块')
            for d in self._pending:
                await self._ws.send(self._pack(d))
            self._pending.clear()
            self._started.set()
            async for raw in self._ws:
                mtype, flags, comp = raw[1] >> 4, raw[1] & 0x0F, raw[2] & 0x0F
                if mtype == 0b1111:                               # 错误帧: 错误码 + 长度 + 消息
                    msg = raw[12:12 + int.from_bytes(raw[8:12], 'big')]
                    code, text = int.from_bytes(raw[4:8], 'big'), (gzip.decompress(msg) if comp else msg).decode('utf-8', 'replace')[:200]
                    logger.warning(f'豆包在线识别失败: {code} {text}')
                    alert(classify(code, text))
                    break
                p = 8 if flags & 1 else 4                          # 带 sequence 时多 4 字节
                body = raw[p + 4:p + 4 + int.from_bytes(raw[p:p + 4], 'big')]
                res = json.loads((gzip.decompress(body) if comp else body) or b'{}')
                text = (res.get('result') or {}).get('text', '')
                if text and text != self._shown:
                    self._current = self._shown = text
                    try:
                        self._on_partial(text)
                    except Exception as e:
                        logger.debug(f'显示中间结果失败: {e}')
                if flags & 0b0010:                                 # 最后一包的响应 = 最终结果
                    self._current = text or self._current
                    self._finished.set()
                    return
        except asyncio.CancelledError:
            return
        except Exception as e:
            status = getattr(getattr(e, 'response', None), 'status_code', None)   # websockets 握手被拒
            kind = classify(status, str(e)) if status else classify_exc(e)[0]
            logger.warning(f'豆包在线识别连接失败, 用本地识别: {type(e).__name__}: {e}')
            alert(kind)
        self._failed = True
        self._started.set()
        self._finished.set()


# 各非流式引擎的接口主机 (预连接用)
_HOSTS = {'asr-1.0': 'api.minimaxi.com', 'glm-asr-2512': 'open.bigmodel.cn', 'qwen3-asr-flash': 'dashscope.aliyuncs.com',
          'stepaudio-2.5-asr': 'api.stepfun.com', 'mimo-v2.5-asr': 'token-plan-cn.xiaomimimo.com'}


class Preconn:
    """录音开始时就建好到识别接口的 HTTPS 连接: TCP + TLS 握手 (实测 0.1s, 偶尔 0.4-0.7s) 与说话同时进行, 松开后直接发.
    约束 (用户要求别让连接变多): 全局同时最多一条 (新建时先关掉上一条); 每句只用一次, 松开后识别完 / 没说话 / 取消都关;
    连接还没建好就松开了、设了系统代理、建连失败 -> 不用它, 走原来的 urlopen."""
    _current = None
    _glock = threading.Lock()

    def __init__(self, host: str):
        self.host, self._conns, self._taken, self._closed = host, [], False, False
        self._lock = threading.Lock()
        with Preconn._glock:
            prev, Preconn._current = Preconn._current, self
        if prev is not None:                  # 锁外关 (close 里还要拿 _glock)
            prev.close()
        threading.Thread(target=self._connect, daemon=True, name='asr-preconn').start()

    def _connect(self):
        import http.client
        c = http.client.HTTPSConnection(self.host, timeout=30)
        try:
            c.connect()
        except OSError as e:
            logger.debug(f'预连接 {self.host} 失败, 松开后照常新建连接: {e}')
            c.close()
            return
        with self._lock:
            if self._closed:
                c.close()
            else:
                self._conns.append(c)

    def take(self):
        """第一个调用者拿走建好的连接; 还没建好 / 已关 / 已被拿走 -> None"""
        with self._lock:
            if self._closed or self._taken or not self._conns:
                return None
            self._taken = True
            return self._conns[0]

    def adopt(self, conn) -> None:
        """重连出来的新连接也登记, 统一由 close() 关"""
        with self._lock:
            self._conns.append(conn)
            if self._closed:
                conn.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        with Preconn._glock:
            if Preconn._current is self:
                Preconn._current = None

    @staticmethod
    def open_count() -> int:
        """测试用: 当前挂着几条预连接"""
        with Preconn._glock:
            cur = Preconn._current
        if cur is None:
            return 0
        with cur._lock:
            return len(cur._conns)


class Chain:
    """主力 + 候补 (设置里拖拽排序): 主力报错 -> 立刻发给下一个; 主力 hedge 秒还没结果 -> 同时发给下一个, 谁先出用谁.
    候补都是非流式, 用松开时的整段录音. 全部失败返回 None, 由本地识别兜底. 接口同 CloudStream / BatchASR"""

    def __init__(self, key: str, primary, fallbacks: list):
        self._key, self._primary, self._fallbacks = key, primary, fallbacks
        self._pcm, self._live, self._done = [], [], False
        # 本地改 2026-11-18: 所有实际应答过的引擎都返回空文字 = 本句大概率没说话 (区别于超时/断网).
        # recorder 用它在这种短句上跳过本地识别, 避免本地模型把词库整份复读成结果.
        self.no_speech = False

    def feed(self, pcm16k: np.ndarray) -> None:
        if self._done:
            return
        self._pcm.append(pcm16k)
        if self._primary is not None:
            self._primary.feed(pcm16k)

    def cancel(self) -> None:
        self._done = True
        for e in [self._primary, *self._live]:
            if e is not None:
                e.cancel()

    async def finish(self, timeout: float) -> Optional[str]:
        global _chain_running
        if self._done or not self._pcm:
            self.cancel()
            return None
        self._done = True
        pcm = np.concatenate(self._pcm)
        audio = len(pcm) / 16000
        hedge = getattr(Config, 'asr_hedge_sec', 2.0) + audio / 10 * 0.5
        deadline = time.perf_counter() + 8.0 + audio * 0.2     # 整条链的上限. 30s 长句给 14s. 2026-09-30 反推: 旧 10s+0.05*audio 太短, stepaudio timeout 后 chain 余量不够候补完成
        queue, pending, primary_failed = list(self._fallbacks), {}, self._primary is None
        batch_timeout = getattr(Config, 'asr_batch_timeout', 6.0) + audio * 0.05

        def start_next():
            k = queue.pop(0)
            b = BatchASR(ENGINES[k][2], preconnect=False, step_plan=(k == 'step-plan-batch'))
            b.feed(pcm)
            self._live.append(b)
            pending[asyncio.ensure_future(b.finish(batch_timeout))] = (k, b)

        _chain_running = True
        net_fail = 0                     # 累计 timeout/net 类失败; ≥2 判网络层问题, 不再试后续候补
        answered = answered_empty = 0    # 正常应答过的引擎数 / 其中返回空文字的 (判「没说话」用)
        try:
            if self._primary is not None:
                pending[asyncio.ensure_future(self._primary.finish(timeout))] = (self._key, self._primary)
            else:
                start_next()
            while pending:
                left = deadline - time.perf_counter()
                if left <= 0:
                    break
                done, _ = await asyncio.wait(list(pending), timeout=min(hedge, left) if queue else left,
                                             return_when=asyncio.FIRST_COMPLETED)
                for d in done:
                    k, b = pending.pop(d)
                    text = None if d.cancelled() or d.exception() is not None else d.result()
                    _kind = None if b is None else getattr(b, '_last_kind', None)
                    if _kind in ('timeout', 'net'):
                        net_fail += 1
                    elif not text:
                        answered += 1
                        if _kind == 'empty':
                            answered_empty += 1
                    if not text and k == self._key:
                        primary_failed = True     # 主力报错时它自己已提示过原因, 候补接上后不再提示
                    if text:
                        if k != self._key:
                            logger.info(f'候补 {k} 先出结果, 用它 (主力 {self._key} {"失败" if primary_failed else "太慢"})')
                            if not primary_failed:
                                try:
                                    from core.ui import live_bubble
                                    live_bubble.notice(f'{vendor(self._key)}太慢，这句用了{vendor(k)}', seconds=2.0)
                                except Exception:
                                    pass
                        return text
                if net_fail >= 2:           # 同窗口多家都 timeout/net → 网络层问题, 不再试后续候补
                    logger.warning(f'{self._key} 主力 + 候补同窗口内 {net_fail} 次网络类失败, 跳过后续候补走本地识别')
                    break
                if queue:                     # 超过 hedge 秒没人出结果, 或有人失败了: 再拉一个候补
                    start_next()
            self.no_speech = bool(answered) and answered == answered_empty and net_fail == 0
            if self.no_speech:
                logger.warning(f'{self._key} 与候补全部正常应答但没有文字 (应答 {answered} 次), 判本句没说话')
            else:
                logger.warning(f'主力 {self._key} 与候补 {self._fallbacks} 都没出结果, 用本地识别')
            return None
        finally:
            _chain_running = False
            for t in pending:
                t.cancel()
            self.cancel()


class BatchASR:
    """非流式: 录音时只攒 16 kHz 样点, 松开后编成 wav 整段上传. 同步 HTTP 放线程里跑, 不堵事件循环"""

    def __init__(self, model: str, preconnect: bool = True, step_plan: bool = False):
        self._model, self._chunks, self._done = model, [], False
        self._step_plan = step_plan
        self._usage_model = 'stepaudio-2.5-asr-plan' if step_plan else model
        self._last_kind = None     # Chain 用: 区分 timeout/net vs balance/auth, 同窗口多家都 timeout = 网络层问题
        import urllib.request
        host = _HOSTS.get(model) if preconnect else None     # 候补不预连接: 全局只留一条, 新建会关掉主力正在用的
        self._pre = Preconn(host) if host and not urllib.request.getproxies().get('https') else None

    def feed(self, pcm16k: np.ndarray) -> None:
        if not self._done:
            self._chunks.append((np.clip(pcm16k, -1, 1) * 32767).astype(np.int16))

    def cancel(self) -> None:
        self._done = True
        if self._pre is not None:
            self._pre.close()

    async def finish(self, timeout: float) -> Optional[str]:
        if self._done or not self._chunks:
            self.cancel()
            return None
        self._done = True
        pcm = np.concatenate(self._chunks)
        t = time.perf_counter()
        try:
            rec = self._zhipu if self._model == 'glm-asr-2512' else (lambda x: self._recognize(_wav(x)))
            text, billed = await asyncio.wait_for(asyncio.to_thread(rec, pcm), timeout)
        except Exception as e:
            kind, detail = classify_exc(e)
            self._last_kind = kind
            logger.warning(f'在线识别 {self._model} 失败, {"换候补" if _chain_running else "用本地识别"} ({detail})')
            alert(kind, self._model)
            return None
        finally:
            self.cancel()                     # 用完即关 (超时时后台线程还在读, 关掉连接让它立刻结束)
        try:
            from core.tools import asr_usage
            asr_usage.add(self._usage_model, {'seconds': billed}, len(pcm) / 16000)
        except Exception as e:
            logger.debug(f'记录在线识别用量失败: {e}')
        if not re.sub(r'[\W_]+', '', text):      # 空或只有标点 / 符号 = 没识别到
            self._last_kind = 'empty'            # 本地改 2026-11-18: 引擎正常应答但无文字 = 大概率没说话. Chain 靠它区分「没声音」和「没连上」
            logger.warning(f'在线识别 {self._model} {time.perf_counter() - t:.2f}s 后返回空文字, 用本地识别 '
                           f'(音频 {len(pcm) / 16000:.1f}s, 峰值 {int(np.abs(pcm).max()) if len(pcm) else 0})')
            return None
        logger.info(f'在线识别 {self._model} 松开后 {time.perf_counter() - t:.2f}s 出结果 ({len(text)} 字)')
        return end_punc(text)

    def _zhipu(self, pcm: np.ndarray) -> tuple:
        """智谱单次限 30 秒: 超长的在最安静处切段, 各段并行识别再拼接"""
        from concurrent.futures import ThreadPoolExecutor
        parts = _split(pcm)
        if len(parts) == 1:
            return self._recognize(_wav(pcm))
        with ThreadPoolExecutor(len(parts)) as ex:
            res = list(ex.map(lambda x: self._recognize(_wav(x)), parts))
        return ''.join(t for t, _ in res), sum(b for _, b in res)

    def _open(self, req):
        """代替 urllib.request.urlopen: 有预连接且主机对得上就用它 (省一次 TCP + TLS 握手), 否则照旧新建"""
        import http.client
        import io
        import urllib.error
        import urllib.parse
        import urllib.request
        u = urllib.parse.urlsplit(req.full_url)
        conn = self._pre.take() if self._pre is not None and u.hostname == self._pre.host else None
        if conn is None:
            return urllib.request.urlopen(req, timeout=30)
        path = u.path + (f'?{u.query}' if u.query else '')
        headers = dict(req.header_items())
        for attempt in (1, 2):
            try:
                conn.request(req.get_method(), path, body=req.data, headers=headers)
                resp = conn.getresponse()
                break
            except (http.client.CannotSendRequest, OSError) as e:   # RemoteDisconnected / WinError 10053 等都是 OSError
                conn.close()                  # 录音太久, 服务器把空闲连接断了: 重建一次
                if attempt == 2 or isinstance(e, TimeoutError):     # 超时不重试 (否则等两倍时间)
                    raise
                logger.debug(f'预连接已被服务器断开 ({type(e).__name__}), 重建后再发')
                conn = http.client.HTTPSConnection(u.hostname, timeout=30)
                self._pre.adopt(conn)
        if resp.status >= 400:
            body = resp.read()
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, resp.headers, io.BytesIO(body))
        return resp

    def _recognize(self, wav: bytes) -> tuple:
        """-> (文字, 计费秒数)"""
        import urllib.request
        if self._model == 'asr-1.0':            # MiniMax: multipart 上传, 不支持上下文
            from core.tools.polish_providers import api_key
            b = uuid.uuid4().hex
            head = lambda name, extra='': f'--{b}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n'   # noqa: E731
            body = b''.join([(head('model') + '\r\nasr-1.0\r\n').encode(),
                             (head('response_format') + '\r\njson\r\n').encode(),
                             (head('file', '; filename="a.wav"') + 'Content-Type: audio/wav\r\n\r\n').encode(),
                             wav, f'\r\n--{b}--\r\n'.encode()])
            req = urllib.request.Request('https://api.minimaxi.com/v1/speech_to_text', body,
                                         {'Authorization': 'Bearer ' + api_key('minimax'),
                                          'Content-Type': f'multipart/form-data; boundary={b}'})
            r = json.load(self._open(req))
            if not r.get('text'):   # 诊断 (2026-09-25 实测连续 3 句返回空, 离线重放同接口却正常): 记下原始返回和送出的音频
                logger.warning(f'MiniMax 返回空文字: {json.dumps(r, ensure_ascii=False)[:300]}')
                try:
                    with open(os.path.join('logs', 'asr_debug_last.wav'), 'wb') as f:
                        f.write(wav)
                except OSError:
                    pass
            return r.get('text', ''), r.get('duration', 0)
        if self._model == 'glm-asr-2512':       # 智谱: 按量计费 0.06 元/分钟, 不在 Coding Plan 内 (走 coding 地址也扣余额); 术语表作热词 (2026-09-26 实测加了明显更准)
            from core.tools.polish_providers import api_key
            from core.tools.terms import load_terms
            b = uuid.uuid4().hex
            words = [w.strip() for w in load_terms().split(',') if w.strip()][:100]   # 官方建议热词不超过 100 个
            fields = [('model', self._model), ('stream', 'false')] + ([('hotwords', json.dumps(words, ensure_ascii=False))] if words else [])
            body = b''.join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields)
            body += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                     'Content-Type: audio/wav\r\n\r\n').encode() + wav + f'\r\n--{b}--\r\n'.encode()
            req = urllib.request.Request('https://open.bigmodel.cn/api/coding/paas/v4/audio/transcriptions', body,
                                         {'Authorization': 'Bearer ' + api_key('zhipu'),
                                          'Content-Type': f'multipart/form-data; boundary={b}'})
            r = json.load(self._open(req))
            text = re.sub(r'\s*#+\s*$', '', r.get('text') or '')     # 几乎没声音时会吐出 "#" (2026-09-26 实测)
            return text, (len(wav) - 44) / 32000
        if self._model.startswith('stepaudio'):  # 阶跃 StepFun: HTTP + SSE, 整段上传, 余额/Step Plan 双通道; 术语表作热词
            from core.tools.polish_providers import env_key
            from core.tools.terms import load_terms
            words = [w.strip() for w in load_terms().split(',') if w.strip()]
            body = {'audio': {'data': base64.b64encode(wav).decode(), 'input': {
                'transcription': {'model': self._model, 'language': 'zh', 'enable_itn': True, **({'hotwords': words} if words else {})},
                'format': {'type': 'wav'}}}}
            url = 'https://api.stepfun.com/step_plan/v1/audio/asr/sse' if self._step_plan else 'https://api.stepfun.com/v1/audio/asr/sse'
            req = urllib.request.Request(url, json.dumps(body).encode(), {
                'Authorization': 'Bearer ' + env_key('STEP_API_KEY'), 'Content-Type': 'application/json', 'Accept': 'text/event-stream'})
            text = ''
            with self._open(req) as r:
                for raw in r:
                    line = raw.decode('utf-8', 'replace').strip()
                    if not line.startswith('data:'):
                        continue
                    ev = json.loads(line[5:].strip() or '{}')
                    if ev.get('type') == 'transcript.text.delta':
                        text += ev.get('delta', '')
                    elif ev.get('type') == 'transcript.text.done':
                        text = ev.get('text', text)
                        break
                    elif ev.get('type') == 'error':
                        raise RuntimeError(f"阶跃识别报错: {ev.get('message')}")
            return text, (len(wav) - 44) / 32000
        if self._model == 'mimo-v2.5-asr':      # 小米: Token Plan 的 OpenAI 兼容 chat 接口 (同二次整理的 key).
            from core.tools.polish_providers import PROVIDERS, api_key   # 不传术语表: 2026-09-26 实测传了反而更差
            req = urllib.request.Request(PROVIDERS['mimo']['url'], json.dumps({
                'model': self._model, 'asr_options': {'language': 'auto'},
                'messages': [{'role': 'user', 'content': [{'type': 'input_audio', 'input_audio': {
                    'data': 'data:audio/wav;base64,' + base64.b64encode(wav).decode()}}]}]}).encode(),
                {'Authorization': 'Bearer ' + api_key('mimo'), 'Content-Type': 'application/json'})
            r = json.load(self._open(req))
            return r['choices'][0]['message']['content'] or '', (r.get('usage') or {}).get('seconds', 0)
        from core.tools.terms import load_terms  # 千问 qwen3-asr-flash: OpenAI 兼容, 术语表放 system 作上下文
        messages = [{'role': 'user', 'content': [{'type': 'input_audio', 'input_audio': {
            'data': 'data:audio/wav;base64,' + base64.b64encode(wav).decode()}}]}]
        terms = load_terms()
        if terms:
            messages.insert(0, {'role': 'system', 'content': [{'text': terms}]})
        req = urllib.request.Request('https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions',
                                     json.dumps({'model': self._model, 'messages': messages, 'stream': False,
                                                 'asr_options': {'enable_itn': True}}).encode(),
                                     {'Authorization': 'Bearer ' + _dashscope_key(),
                                      'Content-Type': 'application/json'})
        r = json.load(self._open(req))
        return r['choices'][0]['message']['content'] or '', (r.get('usage') or {}).get('seconds', 0)


def _dashscope_key() -> str:
    from core.tools.polish_providers import env_key
    return env_key('DASHSCOPE_API_KEY')


def _split(pcm: np.ndarray, limit: float = 29.0, lo: float = 20.0) -> list:
    """切成每段 <= limit 秒: 在 [lo, limit] 秒区间里找能量最低的 100ms 处下刀"""
    sr, win, parts = 16000, 1600, []
    while len(pcm) > limit * sr:
        seg = pcm[int(lo * sr):int(limit * sr)].astype(np.float32)
        n = len(seg) // win
        e = (seg[:n * win].reshape(n, win) ** 2).mean(axis=1)
        cut = int(lo * sr) + int(e.argmin()) * win + win // 2
        parts.append(pcm[:cut])
        pcm = pcm[cut:]
    return parts + [pcm]


def _wav(pcm: np.ndarray) -> bytes:
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm.tobytes())
    return buf.getvalue()


# ---- 连通性测试 (2026-10-12): 向一个引擎发一次极短的真实请求, 判断它此刻是否可用 ----
class _ProbeFail(Exception):
    """测试里能直接给出类别 / 详情的失败 (流式的错误帧 / task-failed), 交给 probe 记录"""

    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind, self.detail = kind, detail


def _probe_stream(model: str, timeout: float) -> None:
    """流式 / 豆包引擎的连通性: 只建连 + 发初始请求 + 读首个响应, 不发音频 (不计费).
    成功返回; 失败抛 _ProbeFail (已知类别) 或原异常 (由 classify_exc 分类)"""
    async def run():
        from websockets.asyncio.client import connect
        if model.startswith('doubao'):
            from core.tools.polish_providers import env_key
            nostream = model.endswith('-nostream')
            async with connect(VolcStream.URL_NOSTREAM if nostream else VolcStream.URL, additional_headers={
                    'X-Api-Key': env_key('VOLC_ASR_API_KEY'), 'X-Api-Resource-Id': VolcStream.RESOURCE,
                    'X-Api-Connect-Id': uuid.uuid4().hex}, max_size=2 ** 22) as ws:
                req = {'user': {'uid': 'capswriter'}, 'audio': {'format': 'pcm', 'rate': 16000, 'bits': 16, 'channel': 1},
                       'request': {'model_name': 'bigmodel', 'enable_itn': True, 'enable_punc': True,
                                   'enable_nonstream': not nostream, 'result_type': 'full'}}
                await ws.send(VolcStream._frame(0b0001, 0, 0b0001, json.dumps(req).encode()))
                raw = await ws.recv()
                if isinstance(raw, bytes) and raw[1] >> 4 == 0b1111:      # 错误帧: code(4) + len(4) + msg
                    import gzip
                    n = int.from_bytes(raw[8:12], 'big')
                    msg = raw[12:12 + n]
                    text = (gzip.decompress(msg) if raw[2] & 0x0F else msg).decode('utf-8', 'replace')
                    code = int.from_bytes(raw[4:8], 'big')
                    raise _ProbeFail(classify(code, text), f'{code} {text}'[:120])
            return
        async with connect(URL, additional_headers={'Authorization': f'bearer {_dashscope_key()}'}, max_size=2 ** 20) as ws:
            await ws.send(json.dumps({'header': {'action': 'run-task', 'task_id': uuid.uuid4().hex, 'streaming': 'duplex'},
                                      'payload': {'task_group': 'audio', 'task': 'asr', 'function': 'recognition',
                                                  'model': model, 'parameters': {'format': 'pcm', 'sample_rate': 16000},
                                                  'input': {}}}))
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                ev = json.loads(raw)
                name = ev.get('header', {}).get('event')
                if name == 'task-started':                               # 建连 + 鉴权通过
                    return
                if name == 'task-failed':
                    code, msg = ev['header'].get('error_code'), ev['header'].get('error_message')
                    raise _ProbeFail(classify(code, msg or ''), f'{code} {msg}'[:120])
    asyncio.run(asyncio.wait_for(run(), timeout))


def probe(key: str, timeout: float = 10.0) -> dict:
    """连通性测试: 向一个引擎发一次极短的真实请求, 判断它此刻是否可用.
    返回 {'key', 'name', 'ok', 'kind', 'detail', 'ms'}; kind 见 _HINTS ('' = 正常).
    订阅制引擎 (如阶跃 Step Plan) 没有余额查询接口, 只有真发一次请求才知道额度是否耗尽 —— 这正是本功能的目的.
    非流式发约 0.5 秒音频 (阶跃 ¥0.15/小时 ≈ 0.00002 元), 流式只握手不发音频 (不计费)."""
    name, kind, model, env = ENGINES.get(key, (key, 'local', '', ''))
    r = {'key': key, 'name': name, 'ok': False, 'kind': '', 'detail': '', 'ms': 0}
    if key not in ENGINES or kind == 'local':
        return r
    if not _has_key(env):
        r.update(kind='nokey', detail=f'缺 {env}')
        return r
    t = time.perf_counter()
    try:
        if kind == 'stream' or model.startswith('doubao'):
            _probe_stream(model, timeout)
        else:
            wav = _wav(((np.random.default_rng(0).random(8000) - 0.5) * 100).astype(np.int16))   # 0.5 秒低电平噪声
            BatchASR(model, preconnect=False, step_plan=(key == 'step-plan-batch'))._recognize(wav)
        r['ok'] = True
    except _ProbeFail as e:
        r.update(kind=e.kind, detail=e.detail)
    except Exception as e:
        kind2, detail = classify_exc(e)
        r.update(kind=kind2, detail=detail)
    r['ms'] = int((time.perf_counter() - t) * 1000)
    return r


if __name__ == '__main__':   # 自检: python -m core.client.audio.cloud_asr <16k 单声道 wav> [引擎 key]  (按真实语速回放, 真调接口)
    import sys, wave
    logger.addHandler(__import__('logging').StreamHandler()); logger.setLevel('DEBUG')
    Config.asr_engine = sys.argv[2] if len(sys.argv) > 2 else 'cloud'     # 顺带测旧值 cloud 的兼容

    async def main():
        with wave.open(sys.argv[1]) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        n = [0]
        cs = create(lambda t: (n.__setitem__(0, n[0] + 1), print(f'  中间 {len(t):3d} 字: …{t[-24:]}')))
        assert cs is not None, f'{engine_key()} 不可用 (缺 key?)'
        for i in range(0, len(x), 800):                       # 50ms 一块, 与录音回调同节奏
            cs.feed(x[i:i + 800]); await asyncio.sleep(0.05)
        text = await cs.finish(finish_timeout())
        stream = ENGINES[engine_key()][1] == 'stream'
        assert text and (n[0] > 3 if stream else n[0] == 0), (text, n[0])
        print(f'[{engine_key()}] 中间结果 {n[0]} 次')
        print('最终:', text)
        print('cloud_asr selftest ok')
    asyncio.run(main())
