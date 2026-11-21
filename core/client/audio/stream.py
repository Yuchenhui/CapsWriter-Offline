# coding: utf-8
"""
音频流管理模块

提供 AudioStreamManager 类用于管理音频输入流，包括流的创建、
启动、停止和设备检测。
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections import deque
import sys
import time
import threading
from typing import TYPE_CHECKING, Optional

import numpy as np
import sounddevice as sd

from config_client import ClientConfig as Config
from core.client.state import console
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from ..app import CapsWriterClient



class AudioStreamManager:
    """
    音频流管理器

    负责管理音频输入流的生命周期，包括：
    - 检测和选择音频设备
    - 创建和启动音频流
    - 处理音频数据回调
    - 流的重启和关闭

    Attributes:
        state: 客户端状态实例
        sample_rate: 采样率（默认 48000Hz）
        block_duration: 每个数据块的时长（秒，默认 0.05s）
    """

    SAMPLE_RATE = 48000
    BLOCK_DURATION = 0.05  # 50ms

    def __init__(self, app: CapsWriterClient):
        """
        初始化音频流管理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._channels = 1
        self._running = False  # 标志是否应该运行
        self._last_cb = 0.0    # 本地改 F5: 最近一次音频回调的时刻 (monotonic), 判断流是"活着但不送数据"
        self._lock = threading.RLock()   # 本地改 F5: 结束回调 / 按键唤醒 / 默认设备跟随 可能同时重开
        self.device_name = ''  # 本地改: 最近一次开流时 PortAudio 报的设备名 = 真正在录的麦克风 (不是 Windows 默认, 两者会差几秒)
        # 与设备生命周期锁分离：close() 会等待回调退出，不能持回调锁关流。
        self._audio_lock = threading.RLock()
        self._generation = 0
        self._pre_roll = deque()
        self._pre_roll_frames = 0

    def clear_pre_roll(self) -> None:
        """设置禁用、设备关闭和短按取消时立即丢弃内存中的录音前音频。"""
        with self._audio_lock:
            self._pre_roll.clear()
            self._pre_roll_frames = 0

    def _pre_roll_limit(self) -> int:
        if not getattr(Config, 'pre_roll_enabled', False):
            return 0
        if not float(getattr(Config, 'mic_idle_release_sec', 0) or 0) <= 0:
            return 0
        if not self._running or self.state.stream is None or self.is_stale(1.0):
            return 0
        raw = getattr(Config, 'pre_roll_seconds', 0.5)
        try:
            seconds = float(raw) if not isinstance(raw, bool) else 0.5
        except (TypeError, ValueError, OverflowError):
            seconds = 0.5
        if not math.isfinite(seconds):
            seconds = 0.5
        return int(max(0.1, min(3.0, seconds)) * self.SAMPLE_RATE)

    def _trim_pre_roll(self, limit: int) -> None:
        while self._pre_roll_frames > limit:
            data, stamp = self._pre_roll[0]
            excess = self._pre_roll_frames - limit
            if len(data) <= excess:
                self._pre_roll.popleft()
                self._pre_roll_frames -= len(data)
            else:
                # copy 避免一个小切片仍持有整块输入内存。
                self._pre_roll[0] = (data[excess:].copy(), stamp)
                self._pre_roll_frames -= excess

    def begin_recording(self, start_time: float) -> asyncio.Queue:
        """原子交接 begin -> 预录 -> 实时音频；每句队列独立，隔离迟到的取消/finish。"""
        with self._audio_lock:
            limit = self._pre_roll_limit()
            self._trim_pre_roll(limit)
            queue = self.state.queue_in = asyncio.Queue()
            asyncio.run_coroutine_threadsafe(
                queue.put({'type': 'begin', 'time': start_time, 'data': None}), self.app.loop)
            for data, stamp in self._pre_roll:
                asyncio.run_coroutine_threadsafe(
                    queue.put({'type': 'data', 'time': stamp, 'data': data}), self.app.loop)
            self.clear_pre_roll()
            self.state.start_recording(start_time)
            return queue

    def end_recording(self, cancel: bool = False) -> float:
        """与最后一个实时块串行结束；取消不把旧前缀留给下一次按键。"""
        with self._audio_lock:
            duration = self.state.stop_recording()
            self.clear_pre_roll()
            if not cancel:
                asyncio.run_coroutine_threadsafe(
                    self.state.queue_in.put({'type': 'finish', 'time': time.time(), 'data': None}),
                    self.app.loop)
            return duration

    def current_device_name(self) -> str:
        """当前(或最近一次)实际在录的设备名; 从没成功开过流则空串"""
        return self.device_name

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    def _audio_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info,
        status: sd.CallbackFlags
    ) -> None:
        """
        音频数据回调函数

        当音频流接收到新数据时调用，将数据放入异步队列中。
        """
        with self._audio_lock:
            if self.is_stale(1.0):
                self.clear_pre_roll()
            self._last_cb = time.monotonic()
            limit = self._pre_roll_limit()
            self._trim_pre_roll(limit)
            if not self.state.recording:
                if limit and len(indata):
                    # 最多复制窗口大小，异常大回调也不临时保留超出上限的音频。
                    data = indata[-limit:].copy()
                    self._pre_roll.append((data, time.time()))
                    self._pre_roll_frames += len(data)
                    self._trim_pre_roll(limit)
                return

            # 首个真实音频块才算就绪，避免冷启动时提前开口。
            try:
                from core.client.ui.recording_toast import ready_active
                ready_active()
            except Exception:
                pass

            try:
                from core.ui.recording_level import set_level
                set_level(float(np.sqrt(np.mean(np.square(indata)))))
            except Exception:
                pass

            if self.app.loop and self.state.queue_in:
                asyncio.run_coroutine_threadsafe(
                    self.state.queue_in.put({
                        'type': 'data',
                        'time': time.time(),
                        'data': indata.copy(),
                    }),
                    self.app.loop
                )

    def _device_callback(self, generation, indata, frames, time_info, status) -> None:
        with self._audio_lock:
            if generation != self._generation:
                return
            self._audio_callback(indata, frames, time_info, status)

    def _on_stream_finished(self) -> None:
        """音频流结束回调"""
        if not threading.main_thread().is_alive():
            return
        if not self._running:
            return

        logger.info("音频流意外结束，正在尝试重启...")
        # 本地改 F5 (参考上游 PR #460): 这里在 PortAudio 的回调线程里, 不能就地关流重建 (还会卸载正在执行回调的库),
        # 交给独立线程做
        threading.Thread(target=self.reopen, daemon=True, name='mic-reopen').start()

    def is_stale(self, max_age: float = 1.0) -> bool:
        """本地改 F5: 流标着在运行, 但超过 max_age 秒没有任何回调 (锁屏/睡眠/驱动重置后常见), 视为失效"""
        return self._running and time.monotonic() - self._last_cb > max_age

    def start(self) -> Optional[sd.InputStream]:
        """
        启动音频流

        Returns:
            创建的音频输入流，如果失败返回 None
        """
        with self._lock:
            return self._start_locked()

    def _start_locked(self) -> Optional[sd.InputStream]:
        if self._running:
            logger.debug("音频流已在运行，跳过启动")
            return self.state.stream

        with self._audio_lock:
            self.clear_pre_roll()
            self._generation += 1
            generation = self._generation

        # 检测音频设备
        try:
            device = sd.query_devices(kind='input')
            self._channels = min(2, device['max_input_channels'])
            device_name = device.get('name', '未知设备')
            self.device_name = device_name   # 本地改: 记住真正在录的设备, 校准/设置页按它显示
            # 本地改 2026-11-08: kind='input' 取的是 MME 名, 被 PortAudio 硬截到 31 字符
            # ('Microphone (ATK N9V2 ULTIMATE d', 右括号都丢了). 给胶囊/UI 发 WASAPI 全名:
            # 用截断名反查 Windows 端点友好名, 查不到才退回 MME 名 (display_name 现在也能剥截断名)
            full = device_name
            try:
                from core.client.audio import mic_select
                hit = mic_select.resolve_capture(device_name)
                if hit:
                    full = hit[1]
            except Exception:
                pass
            try:
                from core.ui.recording_level import set_device_name
                set_device_name(full)   # 本地改 2026-11-08: 供录音胶囊「麦克风区」展示
            except Exception:
                pass
            console.print(
                f'使用默认音频设备：[italic]{full}，声道数：{self._channels}',
                end='\n\n'
            )
            logger.info(f"找到音频设备: {full}, 声道数: {self._channels}")
        except UnicodeDecodeError:
            logger.warning("无法获取音频设备名称（编码问题）")
        except sd.PortAudioError:
            # 本地改: 原来 input() 等回车再退出; 无窗口运行 stdin 不可用会直接崩. 改为返回 None, 下次按键/换设备时再试
            logger.error("未找到麦克风设备, 稍后重试 (插上麦克风或在系统里选默认录音设备)")
            return None

        # 创建音频流
        try:
            stream = sd.InputStream(
                samplerate=self.SAMPLE_RATE,
                blocksize=int(self.BLOCK_DURATION * self.SAMPLE_RATE),
                device=None,
                dtype="float32",
                channels=self._channels,
                callback=lambda *args: self._device_callback(generation, *args),
                finished_callback=self._on_stream_finished,
            )
            stream.start()

            self.state.stream = stream
            self._last_cb = time.monotonic()   # 刚开的流给 1 个判定周期, 别被当成失效
            self._running = True
            logger.debug(
                f"音频流已启动: 采样率={self.SAMPLE_RATE}, "
                f"块大小={int(self.BLOCK_DURATION * self.SAMPLE_RATE)}"
            )
            return stream

        except sd.PortAudioError as e:
            logger.error(f"创建音频流失败: {e}", exc_info=True)
            if '-9999' in str(e):
                console.print("""
[bold red]检测到麦克风被占用或权限异常（错误码 -9999）[/bold red]
请尝试以下解决方案：

  1. 设置 > 隐私和安全性 > 麦克风，将「允许桌面应用访问麦克风」打开
  2. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「允许应用程序独占控制该设备」
  3. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「增强效果」
""")
            return None
        except Exception as e:
            logger.error(f"创建音频流失败: {e}", exc_info=True)
            return None

    def stop(self, refresh: bool = False) -> None:
        """停止音频流. refresh=True 时顺带刷新 PortAudio 设备表 (闲置释放用: 趁没人按键时做,
        下次开流 / 日志设备名 / 麦克风优先级探测看到的才是当前设备, 而不是启动那一刻的快照)"""
        with self._lock:
            self._stop_locked()
            if refresh:
                self._reload_portaudio()

    @staticmethod
    def _reload_portaudio() -> None:
        # 本地改 F5 (参考上游 PR #460): 不再 dlclose/dlopen 卸载共享库 —— 旧流的 CFFI 回调可能仍引用它
        # 本地改 2026-11-21: terminate/initialize 会拆掉整个 PortAudio, 必须和麦克风探测线程互斥.
        # 今天两次 0xc0000374 (10:20:57 / 11:58:12) 都是"watch 线程正在 _alive() 开关探针流" +
        # "本函数在另一线程 terminate" 并发造成的 C 层堆损坏. guard 会先排空待关的探针流再拿锁.
        guard = contextlib.nullcontext()
        probe_guard = None
        try:
            from core.client.audio.default_device_watch import portaudio_reload_guard
            probe_guard = portaudio_reload_guard()
            guard = probe_guard
        except Exception as e:
            logger.debug(f"获取 PortAudio 重载互斥锁失败 (不阻塞重载): {e}")
        try:
            with guard:
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception as e:
                    logger.warning(f"重载 PortAudio 时发生警告: {e}")
        finally:
            del probe_guard

    def _stop_locked(self) -> None:
        with self._audio_lock:
            self._generation += 1
            self.clear_pre_roll()
            self._running = False
        if self.state.stream is not None:
            try:
                self.state.stream.close()
                logger.debug("音频流已停止")
            except Exception as e:
                logger.debug(f"停止音频流时发生错误: {e}")
            finally:
                self.state.stream = None

    def reopen(self) -> Optional[sd.InputStream]:
        """
        重新启动音频流

        Returns:
            新创建的音频输入流
        """
        with self._lock:
            logger.info("正在重启音频流...")

            # 停止旧流
            self._stop_locked()

            # 重新初始化 PortAudio，更新设备列表
            self._reload_portaudio()

            # 等待设备稳定
            time.sleep(0.1)

            # 启动新流
            return self._start_locked()
