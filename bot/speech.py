import io
import subprocess
import wave
from pathlib import Path

from group_files import AUDIO, FileIssue, suffix
from visuals import download


def voice_attachments(message):
    return [a for a in message.get("attachments") or [] if isinstance(a, dict) and (
        a.get("voice_wav_url") or a.get("asr_refer_text") or
        str(a.get("content_type", "")).lower().split(";")[0] == "voice" or
        suffix(a.get("filename") or a.get("file_name") or "") not in AUDIO and (
            str(a.get("content_type", "")).lower().startswith("audio") or
            str(a.get("filename", "")).lower().endswith((".silk", ".slk", ".slac", ".amr")))
    )]


def qq_transcript(att):
    value = att.get("asr_refer_text")
    return value.strip()[:4000] if isinstance(value, str) else ""


def recognize(data):
    import pysilk

    # Both the decoder and recognizer run locally. Only the transcript is kept.
    data = bytes(data)
    silk = data.removeprefix(b"#!AMR\n")
    if silk.lstrip(b"\x02").startswith(b"#!SILK_V3"):
        if len(silk) > 1024 * 1024:
            raise ValueError("语音过长")
        pcm = io.BytesIO()
        pysilk.decode(io.BytesIO(silk), pcm, 16000)
        samples = pcm.getvalue()
    else:
        samples = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
            "-i", "pipe:0", "-t", "121", "-vn", "-ac", "1", "-ar", "16000",
            "-f", "s16le", "pipe:1",
        ], input=data, capture_output=True, check=True, timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW).stdout
    if not 0 < len(samples) <= 120 * 32000:
        raise ValueError("语音为空或超过两分钟")
    return recognize_pcm(samples)


def recognize_pcm(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(samples)
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-File",
        str(Path(__file__).with_name("recognize.ps1")),
    ], input=buf.getvalue(), capture_output=True, timeout=40, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW)
    return result.stdout.decode("utf-8-sig").strip()[:4000]


def recognize_recording(data):
    samples = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
        "-i", "pipe:0", "-t", "301", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
    ], input=data, capture_output=True, check=True, timeout=25, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    if not 0 < len(samples) <= 300 * 32000:
        raise FileIssue("单段音频最多支持 5 分钟，可以分段发送。")
    parts = []
    for offset in range(0, len(samples), 60 * 32000):
        part = recognize_pcm(samples[offset:offset + 60 * 32000])
        parts.append(f"{offset // 32000} 秒起：{part or '[未辨认出人声]'}")
    return "中文语音自动转写（可能有听错的字）\n" + "\n".join(parts)


def narrate(text):
    # Read plain text from standard input. The message never becomes PowerShell source or SSML.
    if not 0 < len(text) <= 2500:
        raise FileIssue("一次朗读支持 1 到 2500 字。")
    script = """$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Speech
$reader=[IO.StreamReader]::new([Console]::OpenStandardInput(),[Text.Encoding]::UTF8)
$voice=[System.Speech.Synthesis.SpeechSynthesizer]::new()
$buffer=[IO.MemoryStream]::new()
try {
    $voice.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::NotSet,[System.Speech.Synthesis.VoiceAge]::NotSet,0,[cultureinfo]'zh-CN')
    $voice.SetOutputToWaveStream($buffer)
    $voice.Speak($reader.ReadToEnd())
    $voice.SetOutputToNull()
    $buffer.WriteTo([Console]::OpenStandardOutput())
} finally { $voice.Dispose(); $buffer.Dispose() }"""
    wav = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                         input=text.encode(), capture_output=True, check=True, timeout=60,
                         creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
                           "-i", "pipe:0", "-vn", "-b:a", "96k", "-f", "mp3", "pipe:1"],
                          input=wav, capture_output=True, check=True, timeout=30,
                          creationflags=subprocess.CREATE_NO_WINDOW).stdout


def transcript(att):
    text = qq_transcript(att)
    if text:
        return text, "QQ 转写"
    urls = dict.fromkeys(u for u in (att.get("voice_wav_url"), att.get("url")) if isinstance(u, str) and u)
    for url in urls:
        try:
            text = recognize(download(url))
            if text:
                return text, "本机转写"
        except Exception:
            continue
    return "", "未取得可辨认的语音"
