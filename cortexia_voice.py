"""cortexia_voice.py — 语音输入模块

用法:
    from cortexia_voice import VoiceInput
    vi = VoiceInput(model_dir="./minimind-o-master/model/SenseVoiceSmall")
    text = vi.record_and_transcribe()  # 录音直到按回车，返回文字
"""
import os, sys, threading, time, queue
import numpy as np

# 延迟导入（只在真正用时才加载 ASR 模型）
_asr_model = None
_asr_lock = threading.Lock()


def _load_asr(model_dir: str):
    global _asr_model
    if _asr_model is not None:
        return _asr_model
    with _asr_lock:
        if _asr_model is not None:
            return _asr_model
        try:
            from funasr import AutoModel
            from funasr.utils.postprocess_utils import rich_transcription_postprocess
        except ImportError:
            print(f"{_DIM}  [voice] 需要 funasr: pip install funasr{_RST}")
            return None
        try:
            print(f"{_DIM}  [voice] 加载语音识别模型...{_RST}")
            _asr_model = AutoModel(
                model=model_dir,
                trust_remote_code=True,
                device="cpu",
                disable_update=True,
            )
            # 绑定后处理函数
            _asr_model._postprocess = rich_transcription_postprocess
            print(f"{_DIM}  [voice] 语音识别就绪{_RST}")
        except Exception as e:
            print(f"{_DIM}  [voice] 加载失败: {e}{_RST}")
            _asr_model = None
    return _asr_model


class VoiceInput:
    def __init__(self, model_dir: str = "./minimind-o-master/model/SenseVoiceSmall",
                 device_index: int | None = None):
        self.model_dir = os.path.abspath(model_dir)
        self.device_index = device_index  # None = 默认输入设备
        self._asr = None

    # ---- 录音 ----

    def record_until_keypress(self, sample_rate: int = 16000) -> np.ndarray | None:
        """录音直到用户按回车，返回 numpy 音频数组 (float32, -1~1)。"""
        try:
            import pyaudio
        except ImportError:
            print(f"{_DIM}  [voice] 需要 pyaudio: pip install pyaudio{_RST}")
            return None

        CHUNK = 1024
        FORMAT = pyaudio.paInt16
        CHANNELS = 1

        p = pyaudio.PyAudio()
        try:
            dev_idx = self.device_index
            if dev_idx is None:
                # 自动选第一个有输入通道的设备
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if info["maxInputChannels"] > 0:
                        dev_idx = i
                        break
                if dev_idx is None:
                    print(f"{_DIM}  [voice] 未找到麦克风{_RST}")
                    return None

            stream = p.open(
                format=FORMAT, channels=CHANNELS, rate=sample_rate,
                input=True, input_device_index=dev_idx,
                frames_per_buffer=CHUNK,
            )
        except Exception as e:
            print(f"{_DIM}  [voice] 打开麦克风失败: {e}{_RST}")
            p.terminate()
            return None

        print(f"  [voice] 录音中...按 Enter 停止", end="", flush=True)

        frames = []
        stop_flag = threading.Event()

        def _wait_enter():
            input()
            stop_flag.set()

        waiter = threading.Thread(target=_wait_enter, daemon=True)
        waiter.start()

        try:
            while not stop_flag.is_set():
                try:
                    data = stream.read(CHUNK, exception_on_overflow=False)
                    frames.append(np.frombuffer(data, dtype=np.int16))
                except Exception:
                    break
        finally:
            stream.stop_stream()
            stream.close()
            p.terminate()

        if not frames:
            print()  # 换行
            return None

        audio = np.concatenate(frames).astype(np.float32) / 32768.0
        dur = len(audio) / sample_rate
        print(f"{_DIM}\r  [voice] 录音结束 ({dur:.1f}s){_RST}")
        return audio

    # ---- ASR ----

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        """将音频数组转写为文字。"""
        if self._asr is None:
            self._asr = _load_asr(self.model_dir)
        if self._asr is None:
            return ""
        try:
            result = self._asr.generate(
                input=audio, cache={}, language="auto", use_itn=True
            )
            if result and len(result) > 0:
                text = result[0].get("text", "").strip()
                if hasattr(self._asr, "_postprocess"):
                    text = self._asr._postprocess(text)
                return text
            return ""
        except Exception as e:
            print(f"{_DIM}  [voice] 转写失败: {e}{_RST}")
            return ""

    def record_and_transcribe(self) -> str:
        """一键录音 → 转文字。返回文字，失败返回空字符串。"""
        audio = self.record_until_keypress()
        if audio is None or len(audio) < 1600:  # < 0.1s 视为无效
            return ""
        return self.transcribe(audio)


# ---- 便捷单次调用 ----
def voice_input(model_dir: str = "./minimind-o-master/model/SenseVoiceSmall",
                device_index: int | None = None) -> str:
    """录音并返回文字（单次调用）。"""
    vi = VoiceInput(model_dir=model_dir, device_index=device_index)
    return vi.record_and_transcribe()
