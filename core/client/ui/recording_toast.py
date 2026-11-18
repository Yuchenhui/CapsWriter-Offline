# coding: utf-8
"""
录音状态悬浮提示模块

在录音期间于屏幕中下部显示一个深色圆角胶囊（REC 红点 + 「正在聆听」+ 动态声波条）；
松开快捷键后切换为「正在转文字」处理态，直到识别结果开始可见输出才关闭。
胶囊自身在 Tk 线程内驱动动画，本模块负责开/关/状态切换。

模块级维护"当前活动实例"（同一时刻至多一个胶囊在屏）：
    松开按键后 ShortcutTask.finish 调用实例方法 processing() 切到处理态；
    识别链路在首个可见输出时调用模块级 close_active() 关闭当前胶囊。
    close_active() 线程安全、幂等，无活动实例时为 no-op。

与控制台的 spinner 动画（core.tools.my_status.Status）平行，互不影响，
可通过 config_client.ClientConfig.show_recording_toast 开关。
"""

from __future__ import annotations

import threading
from typing import Optional

from config_client import ClientConfig as Config
from . import logger


_LABEL = ''   # 本地改: 不显示中文文案

# 当前活动实例注册表（同一时刻至多一个胶囊在屏）
_active_lock = threading.Lock()
_active: Optional['RecordingToast'] = None


def close_active() -> None:
    """关闭当前活动胶囊；无活动实例时 no-op"""
    with _active_lock:
        inst = _active
    if inst is not None:
        inst.stop()


def close_processing(done: bool = False) -> None:
    """识别结果到达时用: 只关「正在转文字」的胶囊.
    本地改: 上一句结果晚到时, 当前胶囊可能已是下一句的录音胶囊, 不能关 (2026-09-24 11:23 实测关错后留下孤儿胶囊)
    done=True: 文字正常上屏 -> 播完成动画后自毁 (主题胶囊; 经典样式等同直接关)"""
    with _active_lock:
        inst = _active
    if inst is not None and inst._processing:
        inst.done() if done else inst.stop()


def preview_active(text: str) -> None:
    """在线识别中间结果 -> 当前胶囊下方的实时气泡 (本地改 2026-09-25). 任意线程可调, 无活动胶囊时 no-op"""
    with _active_lock:
        inst = _active
    if inst is not None:
        inst.preview(text)


def ready_active() -> None:
    """首个音频块到达 -> 通知当前胶囊麦克风已真正就绪。"""
    with _active_lock:
        inst = _active
    if inst is not None:
        inst.ready()


def warn_active(text: str) -> None:   # 本地改 2026-10-02: 模块级入口, 让 result_processor 可调
    """切到警示态: 复用完成态弹出动画 + 在胶囊中央画 ⚠ + text. 无活动胶囊时 no-op"""
    logger.info(f'[toast.warn] warn_active 被调, text={text!r}, 活动实例={_active is not None}')   # 本地改 2026-10-02: 全链路 log
    with _active_lock:
        inst = _active
    if inst is not None:
        inst.warn(text)
    else:
        logger.warning('[toast.warn] warn_active 无活动胶囊, no-op (toast 已被关掉或还没起)')


def hint_capsule(text: str, ok: bool = True) -> None:   # 本地改 2026-10-15: 托盘「复制最新一句」的反馈
    """弹一个一次性胶囊提示 (新建独立胶囊, 不动录音胶囊的注册状态), 固定屏幕底部居中、任务栏上方:
    ok=True  -> hint 协议: 主题胶囊播绿色对勾完成动画后自毁, 经典样式画 ✓ + text (1.8s 兜底);
    ok=False -> bwarn 协议: 琥珀 ⚠ + text (3s 自毁), 用于「还没有历史记录」。
    用户关掉录音胶囊 (show_recording_toast=False) 时退化为小号 label toast。出错只记日志。"""
    try:
        if not Config.show_recording_toast:
            from core.ui.toast import toast
            toast(text, bg=('#2D7D46' if ok else '#444444'), font_size=11, initial_width=420, duration=1500)
            return
        from core.ui.toast import ToastMessageManager, ToastMessage
        mgr = ToastMessageManager()
        # text 传给胶囊构造: 经典样式按它定胶囊宽度; 主题胶囊固定尺寸, 忽略
        msg = ToastMessage(text=text, window_type='recording', streaming=True)
        mid = mgr.add_message(msg)
        mgr.update_toast(mid, ('hint:' if ok else 'bwarn:') + text)   # 窗口未建好会自动暂存补投
    except Exception as e:
        logger.warning(f'胶囊提示失败: {e}')


def _register(inst: 'RecordingToast') -> None:
    global _active
    with _active_lock:
        _active = inst


def _unregister(inst: 'RecordingToast') -> None:
    global _active
    with _active_lock:
        if _active is inst:
            _active = None


class RecordingToast:
    """录音状态悬浮提示

    每个快捷键任务持有一个独立实例，与 Status 控制台动画一一对应。
    """

    def __init__(self) -> None:
        self._manager = None
        self._msg_id: Optional[str] = None
        self._processing = False
        self._warned = False     # 本地改 2026-11-18: 本句已切过警示态 (没声音 / 词库回显); 置位后不再接受 processing 切换

    def start(self, waiting: bool = False) -> None:
        """开始显示悬浮提示（先关掉可能残留的上一个胶囊）"""
        if not Config.show_recording_toast:
            return
        # 快速连续听写时，上一轮的「转写中」胶囊可能还在屏上，先关旧再开新
        close_active()
        if self._msg_id is not None:
            # close_active 只关注册过的实例；自身残留时兜底自关
            self.stop()

        try:
            from core.ui.toast import ToastMessageManager, ToastMessage
            from core.ui.recording_level import reset as reset_level

            reset_level()  # 清掉上次录音残留的电平
            self._manager = ToastMessageManager()
            msg = ToastMessage(
                text=_LABEL,
                streaming=True,            # 常驻，不自动消失，直到 close
                window_type='recording',
                stop_callback=self._on_window_gone,  # 胶囊超时自毁时回收注册状态
            )
            self._msg_id = self._manager.add_message(msg)
            self._processing = False
            self._warned = False
            _register(self)
            if waiting:
                self._manager.update_toast(self._msg_id, 'waiting')
            logger.debug('录音悬浮提示已显示')
        except Exception as e:
            logger.error(f'显示录音悬浮提示失败: {e}', exc_info=True)
            self._manager = None
            self._msg_id = None

    def processing(self, duration: float = 0.0) -> None:
        """切换到「正在转文字」处理态（未显示则忽略，保持注册以便后续 close_active）

        recording 窗口对任意 update_toast 文本都解释为状态切换（展示文案由窗口自持）。
        字符串携带按录音时长缩放的超时毫秒（'processing:<ms>'）：转录时延与录音
        时长成正比（实测约 0.5 倍实时），固定 15s 兜底会在长录音的识别结果到达前
        误杀胶囊，故按 0.8×时长+10s 放宽；窗口端保证不低于默认 15s。

        Args:
            duration: 本次录音时长（秒），0 表示未知（超时保持默认）。
        """
        if self._msg_id is None or self._manager is None:
            return
        if self._warned:              # 本地改 2026-11-18: 本句已判拒 (没声音 / 词库回显), 松开时的 processing 不许把警示态顶掉.
                                      # 原实现是两线程裸写窗口 _mode, 谁后写谁生效, 静音句会卡在「正在转文字」等到超时兜底.
            logger.debug('[toast.warn] 已是警示态, 忽略 processing 切换')
            return
        try:
            timeout_ms = int(duration * 800) + 10_000
            self._manager.update_toast(self._msg_id, f'processing:{timeout_ms}')
            self._processing = True
            logger.debug(f'录音悬浮提示已切换为正在转文字 (超时兜底 {timeout_ms}ms)')
        except Exception as e:
            logger.error(f'切换转写状态失败: {e}', exc_info=True)

    def preview(self, text: str) -> None:
        if self._msg_id is None or self._manager is None:
            return
        try:
            self._manager.update_toast(self._msg_id, 'preview:' + text)
        except Exception as e:
            logger.debug(f'更新实时气泡失败: {e}')

    def ready(self) -> None:
        """麦克风收到首个音频块：切回录音态并闪一次绿光。"""
        if self._msg_id is None or self._manager is None:
            return
        try:
            self._manager.update_toast(self._msg_id, 'ready')
        except Exception as e:
            logger.debug(f'切换麦克风就绪状态失败: {e}')

    def done(self) -> None:
        """切到完成态: 窗口自己播完动画后销毁 (经 stop_callback 回收注册). 期间按下一句会被 start() 直接关掉"""
        if self._msg_id is None or self._manager is None:
            return
        try:
            self._manager.update_toast(self._msg_id, 'done')
            self._processing = False
        except Exception as e:
            logger.error(f'切换完成态失败: {e}', exc_info=True)
            self.stop()

    def warn(self, text: str) -> None:
        """切到警示态: 复用完成态的弹出/自毁动画, 中央画 ⚠ + 提示文字 (本地改 2026-10-02:
        松开右 Alt 时 SNR<12 视为无声音, 不让结果 paste 到活动窗口, 走这条让用户看到反馈)"""
        logger.info(f'[toast.warn] RecordingToast.warn 被调, msg_id={self._msg_id}, text={text!r}')   # 本地改 2026-10-02: 全链路 log
        if self._msg_id is None or self._manager is None:
            logger.warning('[toast.warn] msg_id/manager 为 None, 直接 return')
            return
        try:
            self._warned = True       # 先置位再切: 另一个线程可能紧接着调 processing()
            self._manager.update_toast(self._msg_id, 'warn:' + text)
            self._processing = False
            logger.info('[toast.warn] update_toast(warn:...) 已发, 等 _tick 切到 warn mode')
        except Exception as e:
            logger.error(f'切换警示态失败: {e}', exc_info=True)
            self.stop()

    def _on_window_gone(self) -> None:
        """胶囊窗口自行销毁（如超时自关）时的回调。

        只回收模块级注册与本地句柄，不再回调 manager.close_toast（窗口已在销毁中，
        再调只会得到「未找到消息 ID」警告）。可能由 Tk 线程调用，_unregister 自带锁。
        """
        _unregister(self)
        self._manager = None
        self._msg_id = None

    def stop(self) -> None:
        """关闭悬浮提示（若未显示则忽略）"""
        if self._msg_id is None:
            return
        try:
            if self._manager is not None:
                self._manager.close_toast(self._msg_id)
        except Exception as e:
            logger.error(f'关闭录音悬浮提示失败: {e}', exc_info=True)
        finally:
            _unregister(self)
            self._manager = None
            self._msg_id = None
            logger.debug('录音悬浮提示已关闭')
