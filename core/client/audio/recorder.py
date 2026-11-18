# coding: utf-8
"""
音频录制模块

提供 AudioRecorder 类用于管理录音会话，包括开始录音、
发送音频数据到服务端、结束录音等功能。
"""

from __future__ import annotations

import asyncio
import base64
from core.client.voice_trace import event as trace_event
from core.client.voice_gate import vad_reasons
import uuid
from typing import TYPE_CHECKING, Optional

import numpy as np
import websockets

from config_client import ClientConfig as Config
from core.tools.terms import load_terms
from core.client.state import console
from core.client.audio import agc
from core.client.audio.file_manager import AudioFileManager
from core.client.connection import WebSocketManager
from core.protocol import AudioMessage
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient

# 日志记录器


def _window_desc() -> str:
    """前台窗口 "进程名 | 标题" (标题截 80 字), 失败返回空串"""
    try:
        from core.tools.window_detector import get_active_window_info
        w = get_active_window_info()
        return f"{w.get('process_name', '')} | {(w.get('title') or '')[:80]}".strip(' |')
    except Exception:
        return ''


class AudioRecorder:
    """
    音频录制器
    
    管理一次完整的录音会话，包括：
    - 从音频流接收数据
    - 可选地保存到本地文件
    - 将音频数据发送到识别服务端
    """
    
    def __init__(self, app: CapsWriterClient):
        """
        初始化录制器
        
        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self.task_id: Optional[str] = None
        self._file_manager: Optional[AudioFileManager] = None
        self._start_time: float = 0.0
        self._duration: float = 0.0
        self._cache: list = []
        self._vad_buf: list = []   # 本地改 2026-10-03: 攒 16k 重采样后的音频, 松开后跑 Silero VAD 判人声
        # 本地改 2026-10-27: 增益存 Config+user_state (跨句、跨重启); AudioRecorder 每句新建, 不能放实例属性
        # 2026-10-31 修: 开关关着时残留增益不能再套用. 之前 user_state 里存的 asr_agc_gain_db 被无条件
        # 还原成 _agc_gain, agc.apply 也无条件乘 (只有"更新增益"受 asr_agc 控制), 于是关掉开关后仍按
        # 上次气声实验的 +30 dB 放大, 送识别音频硬削波
        self._agc_gain = (10.0 ** (float(getattr(Config, 'asr_agc_gain_db', 0.0) or 0.0) / 20.0)
                          if getattr(Config, 'asr_agc', False) else 1.0)
        self._pending_voice = None  # 本句说话电平 (dBFS), 过了静音门限/VAD 才用于更新增益

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def _ws_manager(self) -> WebSocketManager:
        """快捷访问桥接到 app.ws"""
        return self.app.ws
    
    async def _send_message(self, message: AudioMessage) -> None:
        """发送消息到服务端"""
        if not self._ws_manager.is_connected:
            if message.is_final:
                self.state.pop_audio_file(message.task_id)
                console.print('    服务端未连接，无法发送\n')
                logger.warning("服务端未连接，无法发送音频数据")
            return
        
        # 使用 WebSocketManager 发送协议消息
        success = await self._ws_manager.send(message)
        if not success and message.is_final:
            self.state.pop_audio_file(message.task_id)
            # 具体错误日志由 WebSocketManager 记录
    
    async def record_and_send(self) -> None:
        """
        录音并发送数据

        从队列中读取音频数据，保存到文件（如果启用），
        并发送到服务端进行识别。
        """
        try:
            # 生成唯一任务 ID
            self.task_id = str(uuid.uuid1())
            logger.debug(f"创建录音任务，任务ID: {self.task_id}")
            trace_event(self.task_id, 'start', requested_engine=Config.asr_engine)

            self._start_time = 0.0
            self._duration = 0.0
            self._cache = []
            self._vad_buf = []   # 本地改 2026-10-03: VAD 音频缓冲随句清空
            self._capture_sample = bool(Config.save_audio or
                                        int(getattr(Config, 'diagnostic_capture_remaining', 0) or 0) > 0)
            self._sumsq, self._nsamp, self._peak = 0.0, 0, 0.0   # 诊断: 本句音量
            self._blk_db = []   # 每 50ms 块的电平, 算底噪 / 信噪比
            from core.client.audio.decimate import Decimator3
            self._dec = Decimator3()   # 本地改: 抗混叠降采样, 每段录音一个实例 (跨块保留滤波状态)
            self._cloud = self._cdec = None   # 本地改 2026-09-25: 千问在线流式识别 (托盘「识别」选在线时), 自带降采样器 (有状态, 不能共用)
            
            # 音频文件管理
            file_path = None
            if self._capture_sample:
                self._file_manager = AudioFileManager()
            
            # 从队列读取数据
            while task := await self.state.queue_in.get():
                self.state.queue_in.task_done()
                
                if task['type'] == 'begin':
                    self._start_time = task['time']
                    self._window = _window_desc()   # 本地改: 此时鼠标下窗口已切到前台, 就是要粘贴的目标
                    from core.client.audio import cloud_asr
                    from core.client.ui.recording_toast import preview_active
                    self._cloud = cloud_asr.create(preview_active)   # 在线识别 (流式 / 非流式, 托盘「识别」选); 本地为 None
                    if self._cloud is not None:
                        self._cdec = Decimator3()
                    logger.debug(f"录音开始，时间戳: {self._start_time}")
                    
                elif task['type'] == 'data':
                    _d = task['data']
                    if _d.size:
                        self._sumsq += float(np.sum(np.square(_d, dtype=np.float64)))
                        self._nsamp += int(_d.size)
                        self._peak = max(self._peak, float(np.max(np.abs(_d))))
                        self._blk_db.append(10 * np.log10(float(np.mean(np.square(_d, dtype=np.float64))) + 1e-12))
                    if self._cloud is not None:   # 在线识别实时推送 (不受静音门限积攒影响); 10-27: AGC 放大后送
                        self._cloud.feed(agc.apply(self._cdec.process(_d), self._agc_gain))
                    # 在阈值之前积攒音频数据 (本地改 F6: 开了静音门限时多攒到 silence_gate_hold 秒, 松开时整句判断)
                    _hold = Config.silence_gate_hold if getattr(Config, 'silence_rms_gate', 0) else 0
                    if task['time'] - self._start_time < max(Config.threshold, _hold):
                        self._cache.append(task['data'])
                        continue
                    
                    # 创建音频文件
                    if self._capture_sample and self._file_manager and file_path is None:
                        file_path, _ = self._file_manager.create(
                            task['data'].shape[1],
                            self._start_time
                        )
                        self.state.register_audio_file(self.task_id, file_path)
                        logger.debug(f"创建音频文件: {file_path}")
                    
                    # 获取音频数据
                    if self._cache:
                        data = np.concatenate((*self._cache, task['data']))
                        self._cache.clear()
                    else:
                        data = task['data']
                    _dec16 = agc.apply(self._dec.process(data), self._agc_gain)   # 本地改 2026-10-03: 降采样结果留给 VAD; 10-27: AGC 放大后送识别
                    self._vad_buf.append(_dec16.copy())
                    
                    # 保存音频至本地文件
                    self._duration += len(data) / 48000
                    if self._capture_sample and self._file_manager:
                        self._file_manager.write(data)
                    
                    # 发送音频数据用于识别
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data=base64.b64encode(
                            _dec16.tobytes()
                        ).decode('utf-8'),
                        is_final=False,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=load_terms() or Config.context,
                        polish=Config.polish, structure=Config.polish_structure,
                        translate_language=Config.translate_language if Config.translate_enabled else '',
                        translate_provider=Config.translate_provider if Config.translate_enabled else '',
                        window=getattr(self, '_window', ''),
                        language=Config.language,
                    )
                    asyncio.create_task(self._send_message(message))
                    
                elif task['type'] == 'finish':
                    trace_event(self.task_id, 'release')
                    if self._nsamp:
                        _db = lambda v: 20 * np.log10(v) if v > 0 else -120.0
                        from core.client.audio.level import noise_voice
                        _noise, _voice = noise_voice(self._blk_db)
                        logger.info(f"本句音量: 平均 {_db((self._sumsq / self._nsamp) ** 0.5):.1f} dBFS, "
                                    f"峰值 {_db(self._peak):.1f} dBFS, 底噪 {_noise:.1f} dBFS, 说话 {_voice:.1f} dBFS, "
                                    f"信噪比 {_voice - _noise:.0f} dB, 任务ID: {self.task_id}")
                        self.state.last_level = {'avg': round(float(_db((self._sumsq / self._nsamp) ** 0.5)), 1),
                                                 'peak': round(float(_db(self._peak)), 1), 'noise': round(_noise, 1),
                                                 'voice': round(_voice, 1), 'snr': round(_voice - _noise, 1),
                                                 'gain_db': round(float(20 * np.log10(self._agc_gain)), 2)
                                                 if Config.asr_agc else 0.0,
                                                 'engine': Config.asr_engine}
                    self.state.set_voice_level(self.task_id, dict(getattr(self.state, 'last_level', {}) or {}))
                    self._pending_voice = float(_voice) if self._nsamp else None   # 本地改 2026-10-27: AGC 用, 过了门限/VAD 才生效 (下面)
                    # 本地改 (审计 F6): 整句平均音量低于门限且一段都还没发 -> 丢弃.
                    # 实测 2026-09-23: 没说话时 Qwen3 会把术语表 (context) 念成一段"识别结果" (平均 -53.5 / -50.1 dBFS)
                    _gate = float(getattr(Config, 'silence_rms_gate', 0) or 0)
                    _rms = (self._sumsq / self._nsamp) ** 0.5 if self._nsamp else 0.0
                    from core.client.audio.level import is_silence   # 本地改: 平均低 且 信噪比低 才算没说话, 不误伤小声说话
                    if self._duration == 0.0 and is_silence(_rms, self._blk_db, _gate):
                        logger.info(f"判定没说话 (平均 {20 * np.log10(max(_rms, 1e-6)):.1f} dBFS < 门限, 信噪比也低), 不送识别, 任务ID: {self.task_id}")
                        trace_event(self.task_id, 'rejected', reason='silence_gate', level=self.state.last_level,
                                    rms_gate=_gate)
                        console.print('    录音太安静, 未识别')
                        from core.client import calibration
                        calibration.on_silence()
                        self._cache.clear()
                        if self._capture_sample and self._file_manager:
                            self._file_manager.finish()
                        if self._cloud is not None:
                            self._cloud.cancel()
                        from core.client.ui.recording_toast import warn_active   # 本地改 2026-10-02: 不送识别的"没声音"也要给反馈, 不能默默关 (用户反馈)
                        warn_active('no voice detected')
                        break

                    # 如果有缓存的数据未发送，先发送缓存
                    if self._cache:
                        data = np.concatenate(self._cache)
                        self._cache.clear()
                        _dec16 = agc.apply(self._dec.process(data), self._agc_gain)   # 本地改 2026-10-03: 与上面一致, 攒进 VAD 缓冲 (短句全在这条路径); 10-27: AGC
                        self._vad_buf.append(_dec16.copy())

                        self._duration += len(data) / 48000
                        if self._capture_sample and self._file_manager:
                            # 本地改: F6 攒 10s 再发, 短句从没走到"创建音频文件"那步 -> 这里补建, 否则录音全丢 ("文件未打开")
                            if file_path is None:
                                file_path, _ = self._file_manager.create(data.shape[1], self._start_time)
                                self.state.register_audio_file(self.task_id, file_path)
                            self._file_manager.write(data)

                        message = AudioMessage(
                            task_id=self.task_id,
                            source='mic',
                            data=base64.b64encode(
                                _dec16.tobytes()
                            ).decode('utf-8'),
                            is_final=False,
                            time_start=self._start_time,
                            seg_duration=Config.mic_seg_duration,
                            seg_overlap=Config.mic_seg_overlap,
                            context=load_terms() or Config.context,
                            polish=Config.polish, structure=Config.polish_structure,
                            translate_language=Config.translate_language if Config.translate_enabled else '',
                            translate_provider=Config.translate_provider if Config.translate_enabled else '',
                            window=getattr(self, '_window', ''),
                            language=Config.language,
                        )
                        asyncio.create_task(self._send_message(message))

                    # 本地改 2026-10-03: Silero VAD —— 敲桌/键盘声是真实物理声音, SNR 达标拦不住;
                    # VAD 按语音概率区分人声与非语音, 非语音整句丢弃 (2026-10-03 引入, 解决敲桌/键盘声被识别成字).
                    # 位置注意: 必须在上面缓存补发之后, 否则短句 (全程在 _cache 里) 完全绕过 VAD
                    if Config.vad_enable and self._vad_buf:
                        from core.client.audio import vad as _vad_mod
                        _t0 = __import__('time').monotonic()
                        _vinfo = _vad_mod.speech_stats(np.concatenate(self._vad_buf))
                        _vad_ms = (__import__('time').monotonic() - _t0) * 1000
                        _vsec = _vinfo.get('speech_sec')
                        _audio = np.concatenate(self._vad_buf)
                        _peak_in = float(np.max(np.abs(_audio)))
                        trace_event(self.task_id, 'vad_complete', input_dtype=str(_audio.dtype),
                                    sample_rate=16000, samples=len(_audio), input_peak=_peak_in,
                                    normalization_gain=0.9 / (_peak_in or 1e-9), level=self.state.last_level,
                                    vad=_vinfo, vad_ms=round(_vad_ms, 1),
                                    min_speech_sec=Config.vad_min_speech_sec,
                                    min_speech_ratio=Config.vad_max_speech_ratio)
                        self.state.last_level = {**(self.state.last_level or {}), 'vad_speech': _vsec, 'vad_ratio': _vinfo.get('ratio')}
                        self.state.set_voice_level(self.task_id, self.state.last_level)
                        _reasons = vad_reasons(_vinfo, Config.vad_min_speech_sec, Config.vad_max_speech_ratio)
                        if _vsec is None:
                            logger.info(f"VAD 未参与判定 (speech_sec=None, 模型缺失/音频过短/运行失败), 放行, 任务ID: {self.task_id}")   # 本地改 2026-10-03: 详细日志
                        elif _reasons:
                            logger.info(f"VAD 判定没有人声 (语音时长 {_vsec}s < {Config.vad_min_speech_sec}s 或占比 {_vinfo.get('ratio')} < {Config.vad_max_speech_ratio}, 总时长 {_vinfo['total_sec']}s, 峰值概率 {_vinfo['max_prob']}, 耗时 {_vad_ms:.0f}ms), 不送识别, 任务ID: {self.task_id}")
                            trace_event(self.task_id, 'rejected',
                                        reason='vad', duration_trigger=_vsec < Config.vad_min_speech_sec,
                                        ratio_trigger='speech_ratio' in _reasons)
                            console.print('    未检测到语音')
                            if self._capture_sample and self._file_manager:
                                self._file_manager.finish()
                            from core.client import calibration
                            calibration.on_silence()
                            if self._cloud is not None:
                                self._cloud.cancel()
                            from core.client.ui.recording_toast import warn_active
                            warn_active('no voice detected')
                            break
                        else:
                            logger.info(f"VAD 判定有人声 (语音时长 {_vsec}s, 占比 {_vinfo.get('ratio')}, 总时长 {_vinfo['total_sec']}s, 峰值概率 {_vinfo['max_prob']}, 耗时 {_vad_ms:.0f}ms), 继续识别, 任务ID: {self.task_id}")   # 本地改 2026-10-03: 详细日志
                    elif Config.vad_enable:
                        self.state.last_level = {**(self.state.last_level or {}), 'vad_speech': None, 'vad_ratio': None}
                        self.state.set_voice_level(self.task_id, self.state.last_level)
                        logger.info(f"VAD 未参与判定 (本句无音频缓冲), 放行, 任务ID: {self.task_id}")   # 本地改 2026-10-03: 详细日志

                    # 完成写入本地文件
                    if self._capture_sample and self._file_manager:
                        self._file_manager.finish()
                        logger.debug("完成音频文件写入")
                    
                    console.print(f'任务标识：{self.task_id}')
                    console.print(f'    录音时长：{self._duration:.2f}s')
                    logger.info(f"录音任务完成，任务ID: {self.task_id}, 时长: {self._duration:.2f}s")
                    
                    # 本地改 2026-10-27: AGC —— 本句已过静音门限/VAD, 按说话电平更新下一句增益 (本句用的增益早已生效, 见 audio/agc.py)
                    if Config.asr_agc and self._pending_voice is not None:
                        _new = agc.gain_linear(self._pending_voice, Config.asr_agc_target_voice_db, Config.asr_agc_max_gain_db)
                        if abs(_new - self._agc_gain) > 0.05:
                            logger.info(f"AGC: 本句说话 {self._pending_voice:.1f} dBFS, 下一句增益 {20 * np.log10(_new):+.1f} dB, 任务ID: {self.task_id}")
                        self._agc_gain = _new
                        try:   # 本地改 2026-10-27: 写回 Config 并落盘 user_state, 重启后第一句就带增益
                            from core.client import user_state
                            Config.asr_agc_gain_db = round(20 * np.log10(_new), 2)
                            user_state.save()
                        except Exception as e:
                            logger.debug(f'AGC 增益落盘失败: {e}')
                    self._pending_voice = None

                    # 在线识别结果 (本地改 2026-09-25): 拿到了服务端就跳过本地识别; 超时 / 失败为空, 服务端本地识别兜底
                    cloud_text = ''
                    _cloud_obj = self._cloud
                    if _cloud_obj is not None:
                        from core.client.audio import cloud_asr
                        cloud_text = await _cloud_obj.finish(cloud_asr.finish_timeout()) or ''
                        self._cloud = None
                    # 本地改 2026-11-18: 云端各家都正常应答却一个字都没有, 而且是很短的句子 (= 按了键没说话):
                    # 不再走本地识别 —— 本地模型会把词库整份复读成结果, 还要先等模型重新加载 (实测 5.7s).
                    # 只有「应答过」才算; 超时/断网仍照常走本地兜底.
                    if not cloud_text and getattr(_cloud_obj, 'no_speech', False) and self._duration <= 3.0:
                        trace_event(self.task_id, 'rejected', reason='cloud_empty_no_speech',
                                    duration=round(self._duration, 2), requested_engine=Config.asr_engine)
                        logger.info(f'云端全部应答但无文字 (音频 {self._duration:.1f}s), 判没说话, 不走本地识别, 任务ID: {self.task_id}')
                        from core.client.ui.recording_toast import warn_active
                        warn_active('no voice detected')
                        break
                    trace_event(self.task_id, 'asr_route', requested_engine=Config.asr_engine,
                                route='cloud' if cloud_text else 'local', cloud_chars=len(cloud_text),
                                reason='cloud_result' if cloud_text else
                                ('local_selected' if Config.asr_engine == 'local' else 'cloud_no_usable_result'))
                    if not cloud_text:   # 本句由本地识别 (本地引擎 / 在线失败兜底): 记用量 (费用 0), 统计页显示本地句数与时长
                        try:
                            import os
                            from core.client import server_launcher
                            from core.tools import asr_usage
                            asr_usage.add('local:' + server_launcher.current_model(os.getcwd()), None, self._duration)
                        except Exception as e:
                            logger.debug(f'记录本地识别用量失败: {e}')

                    # 告诉服务端音频片段结束了
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data='',
                        is_final=True,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=load_terms() or Config.context,
                        polish=Config.polish, structure=Config.polish_structure,
                        translate_language=Config.translate_language if Config.translate_enabled else '',
                        translate_provider=Config.translate_provider if Config.translate_enabled else '',
                        window=getattr(self, '_window', ''),
                        language=Config.language,
                        text=cloud_text,
                    )
                    asyncio.create_task(self._send_message(message))
                    break

        except asyncio.CancelledError:
            if getattr(self, '_cloud', None) is not None:   # 短按取消: 关掉在线识别
                self._cloud.cancel()
                self._cloud = None
            # 录音被取消（短按时间过短 / 单击模式超时取消）。
            # 此时本会话的 begin 以及阈值前积攒的 data 可能还残留在全局
            # queue_in 中，而该队列由所有录音会话共用。若不清理，下一次
            # record_and_send() 会读到带旧 task_id 语义的脏数据，导致
            # 「前文丢失 / 旧结果混入」的串线问题。
            drained = 0
            while True:
                try:
                    self.state.queue_in.get_nowait()
                    self.state.queue_in.task_done()
                    drained += 1
                except asyncio.QueueEmpty:
                    break
            logger.debug(
                f"录音任务被取消，已排空队列残留 {drained} 条，任务ID: {self.task_id}"
            )
            raise

        except Exception as e:
            trace_event(self.task_id, 'recording_error', error_type=type(e).__name__)
            logger.error(f"录音任务错误: {e}", exc_info=True)
    
    def get_file_manager(self) -> Optional[AudioFileManager]:
        """获取当前的文件管理器"""
        return self._file_manager
