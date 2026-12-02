# WhisperGUI - V2.2 双引擎版
# 功能：
#  - 引擎一：openai-whisper (whisper.load_model / model.transcribe)
#  - 引擎二：Qwen3-ASR（transformers 原生，bfloat16，权重常驻显存，全 GPU 计算）
#  - 支持从本地模型文件夹加载 .pt（通过 download_root 参数）
#  - 输出 SRT / TXT，文件名格式：name[.suffix].srt 或 .txt
#  - 长音频按能量静音自动切段，避免显存爆掉；字幕按标点做行长控制
# V2.1 修复（针对 Qwen3-ASR 偶发整句漏识别）：
#  1) 语音掩码左右各膨胀 pad_sec=0.30s：原来段首段尾零留白，短句会被整句识别成空串
#  2) min_len 0.35 -> 0.15，并按“先合并后过滤”的顺序，避免短应答被整块丢弃
#  3) 识别为空时自动扩留白 + 峰值归一化重试一次，仍为空则写入日志（不再静默丢弃）
#  4) max_len 12 -> 8，修正强制切分时 cut 可等于段尾导致段长超限的问题
#  5) 日志新增：跳过段、重试段、两次皆空段的时间清单，便于对照画面硬字幕复核
# V2.2 修复（针对带 BGM / 唱段的教学动画后半段整段跑飞）：
#  1) 静音阈值改成自适应（P20+6dB，且不高于 P50-6dB）。原来 min(-38, 中位-12) 实际
#     恒等于 -38dB，BGM 一起整条音轨都算人声，「按静音切段」退化成按 max_len 机械切，
#     切点落在字中间，实测某粤语动画 180s 里 171s 被判成有声、23 段中 9 段顶到上限。
#  2) min_silence 0.30 -> 0.45、pad 0.30、max_len 保持 8.0：只在「真停顿」处切，
#     段内保留完整句子，模型听到整句才不会把「部首」听成「步手」；
#     实测段长压到 4.5s 反而把句子切成「同日字有。/關嘅字詞喎。」这种半截话。
#  3) 新增「热词/上下文」（GUI 可填）：走 apply_chat_template 自定义 system prompt，
#     把本集生词、角色名塞进上下文，可显著减少同音错字（部首↔步手、哲哲↔這是）。
#  4) 连续两段文本完全相同（长句）判为复读幻觉，丢弃并记日志。
#  5) 转写结束打印覆盖率（已出字幕时长/有声时长），低于 85% 直接告警。
#  6) split_text 行长 18 -> 14，配合更短的段，减少「一条字幕两行字」的挤压。
# 注意：需要系统安装 ffmpeg/ffprobe（脚本使用 ffprobe 获取时长）
# 依赖：torch(cu12x) / openai-whisper / transformers>=5.13.0 / numpy / accelerate
#pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu128
#pip install -U openai-whisper transformers accelerate numpy

import os
import threading
import tkinter as tk
from tkinter import filedialog, scrolledtext, ttk
import time
import gc
from datetime import datetime
import whisper    # pip install -U openai-whisper
import torch              # GPU-CUDA 稳定版 #pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu128
                          #GPU-CUDA 测试版 pip install --pre torch --index-url https://download.pytorch.org/whl/nightly/cu128
import subprocess
import json
import wave
import tempfile
import numpy as np

# ---------------------- 全局变量 ----------------------
selected_files = []      # 列表：累积的音视频文件路径（用户选择）
current_file_index = 0   # 当前已处理的文件索引（用于进度/状态显示）
total_files = 0          # 总任务数量（len(selected_files)）
processing = False       # 标识：程序是否正在处理任务
file_durations = {}      # 用于存放当前批次文件的时长数据
supported_extensions = ( # 支持的音视频文件扩展名
    ".m4a", ".mp3", ".mp4", ".wav", ".avi", ".vob",
    ".mov", ".mkv", ".aac", ".flac", ".ogg", ".webm",
    ".flv", ".rmvb", ".wmv"
)

# ---------------------- 引擎注册表 ----------------------
WHISPER_MODELS = ["large-v3", "large-v3-turbo", "medium", "small", "base", "tiny", "large-v2"]
QWEN_MODELS = ["Qwen3-ASR-1.7B", "Qwen3-ASR-0.6B"]
QWEN_REPOS = {
    "Qwen3-ASR-1.7B": "Qwen/Qwen3-ASR-1.7B-hf",
    "Qwen3-ASR-0.6B": "Qwen/Qwen3-ASR-0.6B-hf",
}
ENGINE_WHISPER = "Whisper (GPU/CPU)"
ENGINE_QWEN = "Qwen3-ASR (显存 bf16)"
ENGINES = [ENGINE_QWEN, ENGINE_WHISPER]

# Qwen3-ASR 只认语言全名，whisper 认语言代码
QWEN_LANG = {
    "zh": "Chinese", "yue": "Cantonese", "en": "English", "ja": "Japanese",
    "ko": "Korean", "fr": "French", "de": "German", "es": "Spanish",
    "it": "Italian", "ru": "Russian",
}

SAMPLE_RATE = 16000
MAX_HOTWORDS = 6          # V2.2：热词表上限，超过会诱发「复读词表」

# 国内直连 HF 往往不通，可用环境变量覆盖（已设置则不覆盖）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

# ---------------------- 音频 / 切段工具 ----------------------
def decode_audio(path):
    """用 ffmpeg 解码为 16k 单声道 float32，避开 librosa / soundfile 依赖"""
    cmd = ["ffmpeg", "-v", "error", "-i", path,
           "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "ignore")[:300] or "ffmpeg 解码失败")
    return np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def split_by_silence(audio, frame_sec=0.03, thresh_db=-38.0, min_silence=0.45,
                     max_len=8.0, min_len=0.15, pad_sec=0.30):
    """
    按能量静音切段，返回 [(start_sec, end_sec), ...]。
    纯 numpy 实现，不需要 silero-vad。

    V2.2：阈值改成自适应。
    原来的 thr = min(thresh_db, median-12) 在带 BGM 的素材上恒等于 -38dB——
    BGM 本身就高于 -38dB，于是整条音轨全被判成人声，切段退化成「每 max_len 秒一刀」，
    切点落在字中间，模型吃半句就漏字，时间戳也跟着飘。现在用底噪分位数做自适应：
    底噪（P20）+6dB 为人声门槛，并用 P50-6dB 兜底，防止整段高能量素材切得太碎。
    V2.2 第二轮：min_silence 提到 0.45s——只在真停顿处切，段内保留完整句，
    否则 0.28s 的短气口会把「同『日』字有關嘅字詞」切成两半。
    """
    total = len(audio)
    if total == 0:
        return []
    n = max(1, int(frame_sec * SAMPLE_RATE))
    frames = total // n
    if frames < 2:
        return [(0.0, total / SAMPLE_RATE)]

    rms = np.sqrt(np.mean(audio[:frames * n].reshape(frames, n) ** 2, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms + 1e-12)

    p20, p50, p90 = (float(np.percentile(db, p)) for p in (20.0, 50.0, 90.0))
    if p90 - p20 < 8.0:
        # 动态范围太小：纯音乐 / 全程噪声，退回保守阈值，避免切得过碎
        thr = min(thresh_db, p50 - 9.0)
    else:
        thr = min(p20 + 6.0, p50 - 6.0)
    mask = (db > thr).astype(np.int8)

    # 左右膨胀：给每个语音块的段首段尾留出 pad_sec 的静音
    k = max(1, int(round(pad_sec / frame_sec)))
    grow = np.zeros_like(mask)
    for s in range(1, k + 1):
        grow[:-s] = np.maximum(grow[:-s], mask[s:])   # 向右扩
        grow[s:] = np.maximum(grow[s:], mask[:-s])    # 向左扩
    mask = np.maximum(mask, grow)

    # 填掉膨胀后仍残留的小空洞（避免一句被切成碎片）
    idx_all = np.flatnonzero(mask)
    if len(idx_all) > 1:
        for b in np.flatnonzero(np.diff(idx_all) > 1):
            if idx_all[b + 1] - idx_all[b] - 1 <= int(min_silence / frame_sec):
                mask[idx_all[b]:idx_all[b + 1] + 1] = 1

    raw, start = [], None
    for i, is_speech in enumerate(mask):
        if is_speech and start is None:
            start = i
        elif not is_speech and start is not None:
            raw.append([start * frame_sec, i * frame_sec])
            start = None
    if start is not None:
        raw.append([start * frame_sec, frames * frame_sec])

    # 先合并再按长度过滤：短促应答（嗯／係／嘅）优先并进相邻段，而不是整块丢弃
    merged = []
    for s0, s1 in raw:
        if merged and s0 - merged[-1][1] < min_silence:
            merged[-1][1] = s1
        else:
            merged.append([s0, s1])
    merged = [m for m in merged if m[1] - m[0] >= min_len]

    out = []
    for s0, s1 in merged:
        while s1 - s0 > max_len:
            nominal = s0 + max_len
            # 在名义切点 ±1.0s 内找能量最低的一帧来切，避免切在字中间
            lo = max(int((nominal - 1.0) / frame_sec), int(s0 / frame_sec) + int(0.5 / frame_sec))
            hi = min(int((nominal + 1.0) / frame_sec), int(s1 / frame_sec) - int(0.5 / frame_sec))
            if hi > lo:
                cut = (lo + int(np.argmin(db[lo:hi + 1]))) * frame_sec
            else:
                cut = nominal
            # 夹住切点：切点两侧各留 0.5s，且单段不超 max_len
            # （原版 argmin 落在 hi 时 cut 会等于 s1，段长被拉长到 12.8s）
            cut = min(max(cut, s0 + 0.5), min(s0 + max_len, s1))
            out.append((s0, cut))
            s0 = cut
        if s1 - s0 >= 0.20:
            out.append((s0, s1))
    return out


def _write_wav(path, arr):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(arr, -1.0, 1.0) * 32767).astype(np.int16).tobytes())


def split_text(text, max_chars=16):
    """按标点把一段文字拆成适合单行字幕的若干块"""
    seps = "，。！？；：、,.!?;: "
    parts, buf = [], ""
    for ch in text:
        buf += ch
        if ch in seps and len(buf.strip()) >= max(6, max_chars // 2):
            parts.append(buf.strip())
            buf = ""
        elif len(buf) >= max_chars:
            parts.append(buf.strip())
            buf = ""
    if buf.strip():
        parts.append(buf.strip())
    return [p for p in parts if p.strip("，。！？；：、,.!?;: ")]


def _looks_like_junk(text):
    """V2.2：纯拉丁字母/符号的输出，多半是音乐段的幻觉（Balan. / Chitong / Yip Hang.）"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    if cjk == 0:
        return True
    return False


def _looks_like_context_dump(text, context):
    """V2.2：判断这段输出是不是把热词表整段念出来了（Qwen3-ASR 在音乐段的老毛病）"""
    items = [x.strip() for x in context.replace("，", ",").split(",") if x.strip()]
    items = items[:MAX_HOTWORDS]
    if not items:
        return False
    hit = sum(1 for it in items if it in text)
    need = max(3, int(np.ceil(0.6 * len(items))))
    return hit >= need


def expand_segments(segments, max_chars=16):
    """把长段按标点拆成多行字幕，时间按字数比例分摊。

    V2.2 起 VAD 段长上限降到 4.5s，这里只处理「一段里塞了不止一句」的情况，
    分摊误差被限制在单段内（通常 <0.4s），不会再出现整条时间轴越走越偏。
    """
    out = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        s0, s1 = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
        if s1 <= s0:
            s1 = s0 + max(0.8, len(text) * 0.18)
        parts = split_text(text, max_chars)
        if len(parts) <= 1:
            out.append({"start": s0, "end": s1, "text": text})
            continue
        weights = [max(1, len(p)) for p in parts]
        total_w = sum(weights)
        cursor = s0
        for p, w in zip(parts, weights):
            dur = (s1 - s0) * w / total_w
            out.append({"start": cursor, "end": cursor + dur, "text": p})
            cursor += dur
    return out


# ---------------------- 引擎实现 ----------------------
def vram_report(tag, log_func=print):
    """打印显存状态。活跃=张量真占用；缓存池=PyTorch 预留但未归还系统的部分"""
    if not torch.cuda.is_available():
        return
    a = torch.cuda.memory_allocated() / 2**30
    r = torch.cuda.memory_reserved() / 2**30
    log_func(f"[显存] {tag}：活跃 {a:.2f} GB / 缓存池 {r:.2f} GB")


class WhisperEngine:
    def __init__(self, name, folder="", log_func=print):
        kw = {"device": "cuda" if torch.cuda.is_available() else "cpu"}
        if folder:
            kw["download_root"] = folder
        self.model = whisper.load_model(name, **kw)
        p = next(self.model.parameters())
        n = sum(q.numel() for q in self.model.parameters())
        log_func(f"Whisper「{name}」已加载：device={p.device} dtype={p.dtype} "
                 f"参数 {n/1e6:.0f}M")
        vram_report("Whisper 加载后", log_func)

    def transcribe_file(self, path, lang=None, log_func=print, context=""):
        lang = None if (lang or "").lower() in ("", "auto") else lang
        return self.model.transcribe(path, language=lang,
                                     condition_on_previous_text=False,
                                     word_timestamps=False)


class QwenEngine:
    """
    Qwen3-ASR via transformers：bfloat16 权重常驻显存，矩阵运算全部走 CUDA。
    长音频先做能量切段再逐段送 GPU，段边界即字幕时间戳。
    """

    def __init__(self, name, log_func=print):
        from transformers import AutoProcessor, AutoModelForMultimodalLM
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA 不可用，无法把模型放进显存")
        repo = QWEN_REPOS.get(name, name)
        # 本地目录优先：~/models/<模型名>/ 有 safetensors 就直接用，不再联网
        local = os.path.join(os.path.expanduser("~"), "models", repo.split("/")[-1])
        if os.path.isdir(local) and any(
                f.endswith(".safetensors") for f in os.listdir(local)):
            repo = local
            log_func(f"使用本地权重目录：{local}")
        log_func(f"加载 {repo}（bfloat16 → cuda:0）…")
        self.processor = AutoProcessor.from_pretrained(repo)
        self.model = AutoModelForMultimodalLM.from_pretrained(
            repo, dtype=torch.bfloat16, device_map="cuda:0")
        self.model.eval()
        p = next(self.model.parameters())
        log_func(f"Qwen3-ASR「{name}」已驻留显存：device={p.device} dtype={p.dtype} "
                 f"@ {torch.cuda.get_device_name(0)}")
        vram_report("Qwen 加载后", log_func)

    def _request(self, chunk, lang_name, tmpdir, idx, context=""):
        """
        V2.2：带热词时改走 apply_chat_template，把「语言 + 本集生词」写进 system prompt。
        apply_transcription_request 只接受 language，塞不进上下文，所以这里分两条路。

        实测结论（RTX 4060 / 1.7B）：
        - 热词表 **超过 10 个词就必须砍**，否则模型会在音乐/唱段处把整张词表念出来；
        - 提示里务必加「只转写真正听到的语音」，否则标题段直接复读词表；
        - 5 个词左右最稳（「部首」「揮揮手」都能救回来）。
        """
        if context:
            items = [x.strip() for x in context.replace("，", ",").split(",") if x.strip()]
            if len(items) > MAX_HOTWORDS:
                log = getattr(self, "_log", print)
                log(f"  ⚠ 热词 {len(items)} 个，超过 {MAX_HOTWORDS} 个会干扰识别，只取前 {MAX_HOTWORDS} 个")
                items = items[:MAX_HOTWORDS]
            sys_text = lang_name or "Cantonese"
            sys_text += ("。只轉寫你真正聽到的語音，以下詞彙僅供參考，聽不到就不要輸出："
                         "可能出現的詞：" + ",".join(items) + "。")
            messages = [
                {"role": "system", "content": [{"type": "text", "text": sys_text}]},
                {"role": "user", "content": [{"type": "audio", "audio": chunk}]},
            ]
            try:
                return self.processor.apply_chat_template(
                    messages, tokenize=True, add_generation_prompt=True,
                    return_dict=True, sampling_rate=SAMPLE_RATE)
            except Exception as e:
                log = getattr(self, "_log", print)
                log(f"  ⚠ 热词请求失败（{e}），退回普通识别")
        try:
            return self.processor.apply_transcription_request(
                audio=chunk, language=lang_name)
        except Exception:
            tmp = os.path.join(tmpdir, f"seg_{idx:05d}.wav")
            _write_wav(tmp, chunk)
            return self.processor.apply_transcription_request(
                audio=tmp, language=lang_name)

    def transcribe_file(self, path, lang=None, log_func=print, context=""):
        self._log = log_func
        audio = decode_audio(path)
        duration = len(audio) / SAMPLE_RATE
        segs = split_by_silence(audio)
        if not segs:
            return {"text": "", "segments": []}
        speech_dur = sum(b - a for a, b in segs)
        log_func(f"切分为 {len(segs)} 段（音频 {duration:.1f}s，其中有声 {speech_dur:.1f}s），开始 GPU 转写…")
        if context:
            log_func(f"热词：{context}")

        lang_name = QWEN_LANG.get((lang or "").lower())
        results, t0, empties, dups = [], time.time(), [], []

        with tempfile.TemporaryDirectory() as tmpdir:
            def infer(chunk, idx, ctx=None):
                ctx = context if ctx is None else ctx
                inputs = self._request(chunk, lang_name, tmpdir, idx, ctx)
                inputs = inputs.to(self.model.device, self.model.dtype)
                with torch.inference_mode():
                    out = self.model.generate(**inputs, max_new_tokens=256)
                return self.processor.decode(
                    out[:, inputs["input_ids"].shape[1]:],
                    return_format="transcription_only")[0].strip()

            for idx, (s0, s1) in enumerate(segs, 1):
                chunk = audio[int(s0 * SAMPLE_RATE):int(s1 * SAMPLE_RATE)]
                if len(chunk) < SAMPLE_RATE * 0.2:
                    log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 过短（{len(chunk)/SAMPLE_RATE:.2f}s），跳过")
                    continue
                text = infer(chunk, idx)

                # 首轮为空：扩留白 + 峰值归一化重试一次（扩展范围不越过相邻段的中间点）
                if not text:
                    left = (segs[idx - 2][1] + s0) / 2 if idx >= 2 else 0.0
                    right = (s1 + segs[idx][0]) / 2 if idx < len(segs) else duration
                    a0, a1 = max(left, s0 - 0.6), min(right, s1 + 0.6)
                    retry = audio[int(a0 * SAMPLE_RATE):int(a1 * SAMPLE_RATE)]
                    peak = float(np.max(np.abs(retry))) if len(retry) else 0.0
                    if peak > 1e-6:
                        retry = np.clip(retry / peak * 0.95, -1.0, 1.0)
                    text = infer(retry, idx, ctx="")
                    if text:
                        log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 首轮为空，扩留白重试成功：{text}")
                    else:
                        empties.append((s0, s1))
                        log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 两次识别均为空（多为纯音乐/音效）")

                if text and _looks_like_junk(text):
                    log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 输出无中文（疑似幻觉），已丢弃：{text}")
                    text = ""

                # V2.2：热词被整段念出来 = 复读幻觉，退回无热词重识别一次
                if text and context and _looks_like_context_dump(text, context):
                    log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 输出疑似复读热词表，改用无热词重识别")
                    text = infer(chunk, idx, ctx="")

                # V2.2：连续重复判为复读幻觉
                if text and results and text == results[-1]["text"] and len(text) >= 4:
                    dups.append((s0, s1))
                    log_func(f"  ⚠ {s0:.2f}-{s1:.2f}s 与上一段完全重复，已丢弃：{text}")
                    text = ""

                if text:
                    results.append({"start": s0, "end": s1, "text": text})
                if idx % 10 == 0 or idx == len(segs):
                    log_func(f"  GPU 转写 {idx}/{len(segs)} 段")

        if empties:
            log_func("⚠ 空段清单（可对照画面硬字幕抽查）：" +
                     "，".join(f"{a:.1f}-{b:.1f}s" for a, b in empties))
        got = sum(r["end"] - r["start"] for r in results)
        cover = got / speech_dur * 100 if speech_dur > 0 else 0.0
        log_func(f"覆盖率：{cover:.0f}%（已出字幕 {got:.1f}s / 有声 {speech_dur:.1f}s）")
        if cover < 85.0:
            miss = speech_dur - got
            log_func(f"⚠ 覆盖率偏低（差 {miss:.1f}s，约 {len(empties) + len(dups)} 段没出字）。"
                     f"多为音乐/唱段或复读幻觉，建议对照画面硬字幕抽查空段清单。")
        elapsed = time.time() - t0
        log_func(f"转写完成：音频 {duration:.1f}s / 用时 {elapsed:.1f}s "
                 f"（RTF {elapsed/max(duration,1e-6):.2f}，越小越快）")
        if torch.cuda.is_available():
            log_func(f"显存峰值 {torch.cuda.max_memory_allocated()/2**30:.2f} GB")
        return {"text": "".join(r["text"] for r in results), "segments": results}

# ---------------------- Tkinter 初始化 ----------------------
root = tk.Tk()
root.title("WhisperGUI V2.2 OpenAI Whisper / Qwen3-ASR 视频语音识别并生成字幕")
root.geometry("900x600")

style = ttk.Style()
style.theme_use("vista")

# ---------------------- Tkinter 变量 ----------------------
lang_var = tk.StringVar(root, value="Auto")
engine_var = tk.StringVar(root, value=ENGINE_QWEN)
model_var = tk.StringVar(root)
suffix_var = tk.StringVar(root, value="")
export_format_var = tk.StringVar(root, value="SRT")
output_folder_var = tk.StringVar(root, value="")
model_folder_var = tk.StringVar(root, value="")
hotwords_var = tk.StringVar(root, value="")   # V2.2：本集热词/上下文
output_mode_var = tk.IntVar(root, value=1)

# ---------------------- 工具函数 ----------------------
def format_timestamp(seconds):
    """将秒数转换为 SRT 时间戳 HH:MM:SS,mmm"""
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02}:{mins:02}:{secs:02},{millis:03}"

def format_hms(seconds):
    """把秒格式化成人类可读格式（用于日志 ETA）"""
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}小时{m}分{s}秒"
    elif m > 0:
        return f"{m}分{s}秒"
    else:
        return f"{s}秒"

def log(msg):
    """在日志窗口中追加一行，带时间戳"""
    timestamp = datetime.now().strftime("[%H:%M:%S] ")
    logging_text.config(state=tk.NORMAL)
    logging_text.insert(tk.END, timestamp + msg + "\n")
    logging_text.see(tk.END)
    logging_text.update_idletasks()
    logging_text.config(state=tk.DISABLED)

# ---------------------- 文件操作 ----------------------
def update_files_text():
    files_text.config(state=tk.NORMAL)
    files_text.delete("1.0", tk.END)
    for f in selected_files:
        files_text.insert(tk.END, f + "\n")
    files_text.config(state=tk.DISABLED)

def select_files():
    filenames = filedialog.askopenfilenames(
        title="选择音视频文件",
        filetypes=[("Media Files", "*.m4a *.mp3 *.mp4 *.wav *.avi *.vob *.mov *.mkv *.aac *.flac *.ogg *.webm *.flv *.rmvb *.wmv"),
                   ("All Files", "*.*")]
    )
    if filenames:
        for f in filenames:
            if f not in selected_files:
                selected_files.append(f)
        update_files_text()
        log(f"已选择 {len(filenames)} 个文件，当前总计 {len(selected_files)} 个文件。")

def select_folder():
    folder = filedialog.askdirectory(title="选择音视频文件夹")
    if folder:
        for root_dir, dirs, files in os.walk(folder):
            for file in files:
                if file.lower().endswith(supported_extensions):
                    full_path = os.path.join(root_dir, file)
                    if full_path not in selected_files:
                        selected_files.append(full_path)
        update_files_text()
        log(f"从文件夹 {folder} 导入完成，共导入 {len(selected_files)} 个文件。")

def clear_files():
    selected_files.clear()
    update_files_text()
    log("已清空选择的文件。")

# ---------------------- 文件列表控件辅助 ----------------------
def get_selected_line_indices():
    try:
        sel_first = files_text.index("sel.first")
        sel_last = files_text.index("sel.last")
        start_line = int(sel_first.split('.')[0]) - 1
        end_line = int(sel_last.split('.')[0]) - 1
        return start_line, end_line
    except tk.TclError:
        return None, None

def move_up():
    start_line, end_line = get_selected_line_indices()
    if start_line is None:
        log("请先选择要上移的文件。")
        return
    if start_line <= 0:
        log("已到顶部，无法上移。")
        return
    block = selected_files[start_line:end_line+1]
    del selected_files[start_line:end_line+1]
    new_index = start_line - 1
    for i, item in enumerate(block):
        selected_files.insert(new_index + i, item)
    update_files_text()

def move_down():
    start_line, end_line = get_selected_line_indices()
    if start_line is None:
        log("请先选择要下移的文件。")
        return
    if end_line >= len(selected_files) - 1:
        log("已到底部，无法下移。")
        return
    block = selected_files[start_line:end_line+1]
    del selected_files[start_line:end_line+1]
    new_index = start_line + 1
    for i, item in enumerate(block):
        selected_files.insert(new_index + i, item)
    update_files_text()

def delete_selected():
    start_line, end_line = get_selected_line_indices()
    if start_line is None:
        log("请先选择要删除的文件。")
        return
    del selected_files[start_line:end_line+1]
    update_files_text()
    log("已删除选中的文件。")

# ---------------------- 输出/模型选择 ----------------------
def select_output_folder():
    folder = filedialog.askdirectory(title="选择输出文件夹")
    if folder:
        output_folder_var.set(folder)
        output_folder_entry.config(state=tk.NORMAL)
        output_folder_entry.delete(0, tk.END)
        output_folder_entry.insert(0, folder)
    log(f"已选择输出文件夹：{folder}")

def select_model_folder():
    """
    扫描指定文件夹下的 .pt 文件并把文件名（去掉 .pt）放到模型下拉框中。
    这样用户可以直接选择本地 .pt 模型（结合 whisper.load_model 的 download_root 使用）。
    """
    folder = filedialog.askdirectory(title="选择模型文件夹")
    if folder:
        if engine_var.get() != ENGINE_WHISPER:
            log("本地 .pt 模型文件夹只对 Whisper 引擎有效；Qwen3-ASR 的权重由 HuggingFace 缓存管理。")
            return
        model_folder_var.set(folder)
        model_folder_entry.config(state=tk.NORMAL)
        model_folder_entry.delete(0, tk.END)
        model_folder_entry.insert(0, folder)
        pt_files = []
        for f in os.listdir(folder):
            if f.lower().endswith(".pt"):
                try:
                    size = os.path.getsize(os.path.join(folder, f))
                    pt_files.append((f, size))
                except Exception:
                    pt_files.append((f, 0))
        if pt_files:
            pt_files.sort(key=lambda x: x[1], reverse=True)
            models = [os.path.splitext(f)[0] for f, _ in pt_files]
            model_menu['values'] = models
            model_menu.set(models[0])
            log(f"导入模型文件夹成功：{folder}，可用模型（按大小排序）：{', '.join(models)}")
        else:
            log("所选文件夹中没有找到任何 .pt 文件！")

def on_engine_change(*_):
    """切换引擎时刷新模型下拉框和模型文件夹控件状态"""
    if engine_var.get() == ENGINE_QWEN:
        model_menu['values'] = QWEN_MODELS
        if model_var.get() not in QWEN_MODELS:
            model_menu.set(QWEN_MODELS[0])
        model_folder_entry.config(state=tk.DISABLED)
        select_model_folder_button.config(state=tk.DISABLED)
        log("引擎：Qwen3-ASR（bfloat16 权重常驻显存，矩阵运算全 GPU）。语言建议选 yue 或 Auto。")
    else:
        model_menu['values'] = WHISPER_MODELS
        if model_var.get() not in WHISPER_MODELS:
            model_menu.set(WHISPER_MODELS[0])
        model_folder_entry.config(state=tk.NORMAL)
        select_model_folder_button.config(state=tk.NORMAL)
        log("引擎：Whisper。")


def update_output_folder_state():
    if output_mode_var.get() == 2:
        output_folder_entry.config(state=tk.NORMAL)
        select_output_folder_button.config(state=tk.NORMAL)
    else:
        output_folder_entry.config(state=tk.DISABLED)
        select_output_folder_button.config(state=tk.DISABLED)
    log("已更新输出文件夹控件状态。")

# ---------------------- 控件启用/禁用 ----------------------
def disable_all_controls():
    start_button.config(state=tk.DISABLED)
    select_files_button.config(state=tk.DISABLED)
    select_folder_button.config(state=tk.DISABLED)
    clear_files_button.config(state=tk.DISABLED)
    output_folder_entry.config(state=tk.DISABLED)
    select_output_folder_button.config(state=tk.DISABLED)
    select_model_folder_button.config(state=tk.DISABLED)
    engine_menu.config(state=tk.DISABLED)
    lang_menu.config(state=tk.DISABLED)
    hotwords_entry.config(state=tk.DISABLED)
    model_menu.config(state=tk.DISABLED)
    suffix_entry.config(state=tk.DISABLED)
    model_folder_entry.config(state=tk.DISABLED)
    files_text.config(state=tk.DISABLED)
    up_btn.config(state=tk.DISABLED)
    down_btn.config(state=tk.DISABLED)
    del_btn.config(state=tk.DISABLED)
    export_format_menu.config(state=tk.DISABLED)
    radio1.config(state=tk.DISABLED)
    radio2.config(state=tk.DISABLED)

def enable_all_controls():
    start_button.config(state=tk.NORMAL)
    select_files_button.config(state=tk.NORMAL)
    select_folder_button.config(state=tk.NORMAL)
    clear_files_button.config(state=tk.NORMAL)
    select_model_folder_button.config(state=tk.NORMAL)
    engine_menu.config(state="readonly")
    lang_menu.config(state="readonly")
    hotwords_entry.config(state=tk.NORMAL)
    model_menu.config(state="readonly")
    suffix_entry.config(state=tk.NORMAL)
    model_folder_entry.config(state=tk.NORMAL)
    files_text.config(state=tk.NORMAL)
    up_btn.config(state=tk.NORMAL)
    down_btn.config(state=tk.NORMAL)
    del_btn.config(state=tk.NORMAL)
    export_format_menu.config(state="readonly")
    radio1.config(state=tk.NORMAL)
    radio2.config(state=tk.NORMAL)
    # 本地 .pt 模型文件夹只对 Whisper 有效
    if engine_var.get() == ENGINE_WHISPER:
        model_folder_entry.config(state=tk.NORMAL)
        select_model_folder_button.config(state=tk.NORMAL)
    else:
        model_folder_entry.config(state=tk.DISABLED)
        select_model_folder_button.config(state=tk.DISABLED)
    if output_mode_var.get() == 1:
        output_folder_entry.config(state=tk.DISABLED)
        select_output_folder_button.config(state=tk.DISABLED)
    update_output_folder_state()

# ---------------------- 时长 / 大小 等辅助 ----------------------
def format_hms_short(seconds):
    """格式化成 HH:MM:SS（更适合显示耗时）"""
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}小时{m}分{s}秒"
    elif m > 0:
        return f"{m}分{s}秒"
    else:
        return f"{s}秒"

def get_audio_duration(file_path):
    """
    使用 ffprobe 获取文件时长（秒）。需要系统安装 ffmpeg/ffprobe。
    如果出错返回 0。
    """
    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json",
            file_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        data = json.loads(result.stdout)
        return float(data["format"]["duration"])
    except Exception:
        return 0

# ---------------------- 周期状态刷新线程 ----------------------
def update_status(stop_event, log_func, total_files, processed_files_func):
    """
    后台线程：每60秒刷新一次任务状态（写入日志）。
    stop_event 用于通知线程退出（当处理结束）。
    """
    while not stop_event.is_set():
        try:
            processed = processed_files_func()
            pending = total_files - processed
            log_func(f"状态：正在处理任务数量：1，已处理任务数量：{processed}，待处理任务数量：{pending}")
        except Exception as e:
            log_func(f"状态刷新出错：{e}")
        # 分段sleep以便快速响应 stop_event
        for _ in range(60):
            if stop_event.is_set():
                break
            time.sleep(1)

# ---------------------- 主处理逻辑（OpenAI whisper 版） ----------------------
def process_files_func():
    global current_file_index, total_files, processing, file_durations
    disable_all_controls()
    current_file_index = 0
    total_files = len(selected_files)
    processing = True
    engine = None          # 预置，保证 finally 里能安全判断

    stop_event = threading.Event()
    status_thread = threading.Thread(
        target=update_status,
        args=(stop_event, log, total_files, lambda: current_file_index),
        daemon=True
    )
    status_thread.start()

    try:
        # ========== 满足要求 2：开始任务后，只增量跑一次 ffprobe ==========
        log("正在预载本次任务的文件时长...")
        for idx, f in enumerate(selected_files):
            if f not in file_durations:  # 如果是新加入的就跑一遍，老文件直接复用
                try:
                    file_durations[f] = get_audio_duration(f)
                except Exception:
                    file_durations[f] = 0
            if (idx + 1) % 5 == 0 or (idx + 1) == total_files:
                log(f"时长度量进度：{idx + 1}/{total_files}")
        log("🎉 本次任务文件时长预载完成，开始识别。")
        # =============================================================

        processed_durations = []
        processing_times = []
        start_overall = time.time()

        lang_option = lang_var.get().strip()
        selected_model_name = model_var.get().strip()
        
        # 加载引擎与模型
        try:
            if engine_var.get() == ENGINE_QWEN:
                engine = QwenEngine(selected_model_name, log_func=log)
            else:
                engine = WhisperEngine(selected_model_name,
                                       model_folder_var.get().strip(), log_func=log)
            log("模型加载成功。")
        except Exception as e:
            log(f"加载模型失败：{e}")
            return

        # 遍历文件进行转写
        for i, file in enumerate(selected_files):
            current_file_index = i
            task_name = os.path.basename(file)
            log(f"开始处理任务 {i+1}/{total_files}：{task_name}")
            file_start = time.time()

            if output_mode_var.get() == 2:
                output_folder = output_folder_var.get().strip()
                if not output_folder:
                    log("请选择输出文件夹！")
                    continue
            else:
                output_folder = os.path.dirname(file)

            name, _ = os.path.splitext(os.path.basename(file))
            suffix = suffix_var.get().strip()
            ext = "txt" if export_format_var.get() == "TXT" else "srt"
            output_filename = f"{name}.{suffix}.{ext}" if suffix else f"{name}.{ext}"
            output_path = os.path.join(output_folder, output_filename)

            duration_sec = file_durations.get(file, 0)

            try:
                result = engine.transcribe_file(file, lang_option, log_func=log,
                                                 context=hotwords_var.get().strip())
            except Exception as e:
                log(f"处理文件 {file} 失败：{e}")
                continue

            try:
                if export_format_var.get() == "TXT":
                    with open(output_path, "w", encoding="utf-8") as f:
                        f.write(result.get("text", ""))
                else:
                    segments = expand_segments(result.get("segments", []))
                    with open(output_path, "w", encoding="utf-8") as f:
                        for j, seg in enumerate(segments, start=1):
                            start_sec = seg.get("start", 0.0)
                            end_sec = seg.get("end", 0.0)
                            text_seg = seg.get("text", "").strip()
                            f.write(f"{j}\n{format_timestamp(start_sec)} --> {format_timestamp(end_sec)}\n{text_seg}\n\n")
                log(f"✅ 完成处理文件：{task_name}")
            except Exception as e:
                log(f"写入字幕文件失败：{e}")
                continue

            file_elapsed = time.time() - file_start
            processing_times.append(file_elapsed)
            processed_durations.append(duration_sec)
            log(f"⏱ 当前文件用时：{format_hms(file_elapsed)}，音频时长：{format_hms(duration_sec)}")

            if len(processing_times) >= 2 and sum(processed_durations) > 0:
                avg_speed = sum(processing_times) / sum(processed_durations)  
                remaining_files = selected_files[i+1:]
                remaining_dur = sum(file_durations.get(f, 0) for f in remaining_files)
                
                if remaining_dur > 0:
                    eta = remaining_dur * avg_speed
                    log(f"⏳ 预计剩余时间：约 {format_hms(eta)}（基于历史平均速率）")

            log("-" * 50)
            time.sleep(0.2)

    finally:
        # 停止状态线程
        stop_event.set()
        status_thread.join()

        # ========== 卸载模型并真正归还显存 ==========
        try:
            if engine is not None:
                vram_report("卸载前", log)
                del engine
                engine = None
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()      # 把缓存池还给系统，nvidia-smi 才会掉
                    torch.cuda.reset_peak_memory_stats()
                vram_report("卸载后", log)
                log("模型已卸载，显存已归还。")
        except Exception as e:
            log(f"释放显存时出错：{e}")
        # ============================================

        # ========== 满足要求 1：所有任务处理完成后（无论成功或失败破产），立即释放所有内存 ==========
        file_durations.clear()
        log("🧹 任务善后：已成功释放时长缓存内存。")
        # ====================================================================================

        processing = False
        total_time = time.time() - start_overall
        log(f"🎉 所有文件处理完毕，总耗时：{format_hms(total_time)}。")
        enable_all_controls()


# ---------------------- 启动识别 ----------------------
def start_recognition():
    if not selected_files:
        log("请先选择音视频文件或文件夹！")
        return
    if output_mode_var.get() == 2 and not output_folder_var.get().strip():
        log("请选择输出文件夹！")
        return
    threading.Thread(target=process_files_func, daemon=True).start()

def check_cuda_pytorch():
    try:
        log(f"CUDA是否可用：{torch.cuda.is_available()}")
        log(f"PyTorch版本：{torch.__version__}")
        print("CUDA available:", torch.cuda.is_available())
        print("PyTorch version:", torch.__version__)
    except Exception as e:
        log(f"检查CUDA和PyTorch失败：{e}")

# ---------------------- GUI 布局 ----------------------
main_frame = ttk.Frame(root)
main_frame.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

# 行0：文件操作
ttk.Label(main_frame, text="选择音视频文件：").grid(row=0, column=0, sticky="w", padx=5, pady=5)
select_files_button = ttk.Button(main_frame, text="选择文件", command=select_files)
select_files_button.grid(row=0, column=1, sticky="w", padx=5, pady=5)
select_folder_button = ttk.Button(main_frame, text="选择文件夹", command=select_folder)
select_folder_button.grid(row=0, column=2, sticky="w", padx=5, pady=5)
clear_files_button = ttk.Button(main_frame, text="清空", command=clear_files)
clear_files_button.grid(row=0, column=3, sticky="w", padx=5, pady=5)

# 行1：文件列表显示
files_text = tk.Text(main_frame, width=80, height=10, wrap='word')
files_text.grid(row=1, column=0, columnspan=4, sticky="we", padx=5, pady=(0,5))
files_text.bind("<Key>", lambda e: "break")
update_files_text()

# 行2：上移/下移/删除
btn_frame = ttk.Frame(main_frame)
btn_frame.grid(row=2, column=0, columnspan=4, pady=(0,10))
up_btn = ttk.Button(btn_frame, text="上移", command=move_up)
up_btn.pack(side=tk.LEFT, padx=5)
down_btn = ttk.Button(btn_frame, text="下移", command=move_down)
down_btn.pack(side=tk.LEFT, padx=5)
del_btn = ttk.Button(btn_frame, text="删除", command=delete_selected)
del_btn.pack(side=tk.LEFT, padx=5)

# 行3：引擎与模型
ttk.Label(main_frame, text="推理引擎：").grid(row=3, column=0, sticky="w", padx=5, pady=5)
engine_menu = ttk.Combobox(main_frame, textvariable=engine_var,
                           values=ENGINES, state="readonly", width=22)
engine_menu.grid(row=3, column=1, sticky="w", padx=5, pady=5)
engine_menu.bind("<<ComboboxSelected>>", on_engine_change)
ttk.Label(main_frame, text="选择模型：").grid(row=3, column=2, sticky="w", padx=5, pady=5)
model_menu = ttk.Combobox(main_frame, textvariable=model_var,
                          values=QWEN_MODELS, state="readonly", width=38)
model_menu.grid(row=3, column=3, sticky="w", padx=5, pady=5)
model_menu.set(QWEN_MODELS[0])

# 行4：语言选项
ttk.Label(main_frame, text="语言选项：").grid(row=4, column=0, sticky="w", padx=5, pady=5)
lang_menu = ttk.Combobox(main_frame, textvariable=lang_var,
                         values=["Auto", "yue", "zh", "en", "ja", "ko", "fr", "de", "es", "it", "ru"],
                         state="readonly", width=10)
lang_menu.grid(row=4, column=1, sticky="w", padx=5, pady=5)
lang_menu.set("Auto")

# 行4 右侧：热词/上下文（V2.2），只对 Qwen3-ASR 生效
ttk.Label(main_frame, text="热词（逗号分隔）：").grid(row=4, column=2, sticky="w", padx=5, pady=5)
hotwords_entry = ttk.Entry(main_frame, textvariable=hotwords_var, width=38)
hotwords_entry.grid(row=4, column=3, sticky="w", padx=5, pady=5)

# 行5：本地模型文件夹
ttk.Label(main_frame, text="模型文件夹：").grid(row=5, column=0, sticky="w", padx=5, pady=5)
model_folder_entry = ttk.Entry(main_frame, textvariable=model_folder_var, width=60)
model_folder_entry.grid(row=5, column=1, columnspan=2, sticky="w", padx=5, pady=5)
select_model_folder_button = ttk.Button(main_frame, text="选择模型文件夹", command=select_model_folder)
select_model_folder_button.grid(row=5, column=3, sticky="w", padx=5, pady=5)

# 行6：导出格式
ttk.Label(main_frame, text="导出格式：").grid(row=6, column=0, sticky="w", padx=5, pady=5)
export_format_menu = ttk.Combobox(main_frame, textvariable=export_format_var,
                                  values=["SRT", "TXT"], state="readonly", width=10)
export_format_menu.grid(row=6, column=1, sticky="w", padx=5, pady=5)
export_format_menu.set("SRT")

# 行7：输出文件名后缀
ttk.Label(main_frame, text="输出文件名后缀：").grid(row=7, column=0, sticky="w", padx=5, pady=5)
suffix_entry = ttk.Entry(main_frame, textvariable=suffix_var, width=20)
suffix_entry.grid(row=7, column=1, sticky="w", padx=5, pady=5)

# 行8/9：保存方式 & 输出文件夹
ttk.Label(main_frame, text="保存位置：").grid(row=8, column=0, sticky="w", padx=5, pady=5)
radio1 = ttk.Radiobutton(main_frame, text="跟随源文件路径保存", variable=output_mode_var, value=1, command=update_output_folder_state)
radio1.grid(row=8, column=1, sticky="w", padx=(5,2), pady=5)
radio2 = ttk.Radiobutton(main_frame, text="统一存放到指定文件夹", variable=output_mode_var, value=2, command=update_output_folder_state)
radio2.grid(row=8, column=2, sticky="w", padx=(2,5), pady=5)
ttk.Label(main_frame, text="输出文件夹：").grid(row=9, column=0, sticky="w", padx=5, pady=5)
output_folder_entry = ttk.Entry(main_frame, textvariable=output_folder_var, width=60, state="disabled")
output_folder_entry.grid(row=9, column=1, columnspan=2, sticky="w", padx=5, pady=5)
select_output_folder_button = ttk.Button(main_frame, text="选择文件夹", command=select_output_folder, state="disabled")
select_output_folder_button.grid(row=9, column=3, sticky="w", padx=5, pady=5)

# 行10：开始识别
start_button = ttk.Button(main_frame, text="开始识别", command=start_recognition, width=15)
start_button.grid(row=10, column=0, columnspan=4, pady=10)

# 行11：日志区域
logging_text = scrolledtext.ScrolledText(main_frame, width=80, height=8, state=tk.DISABLED)
logging_text.grid(row=11, column=0, columnspan=4, sticky="nsew", padx=5, pady=5)
log_menu = tk.Menu(root, tearoff=0)
log_menu.add_command(label="全选", command=lambda: logging_text.tag_add("sel", "1.0", "end"))
logging_text.bind("<Button-3>", lambda e: (log_menu.tk_popup(e.x_root, e.y_root), log_menu.grab_release()))

main_frame.rowconfigure(11, weight=1)
main_frame.columnconfigure(3, weight=1)

# 按默认引擎刷新一次下拉框
on_engine_change()

# 启动时检查 CUDA / PyTorch 信息
check_cuda_pytorch()

# 启动 GUI 主循环
root.mainloop()
