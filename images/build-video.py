#!/usr/bin/env python3
"""Assemble the LinkedIn walkthrough video: slow-zoom screenshot
segments timed to the narration, burned-in captions, end card.

Inputs (all under images/):
  video-narration.wav        voice-clone narration
  video-shots/01-opening.png sales chat opening (live capture)
  video-shots/02-pricing.png sales pricing exchange
  video-shots/03-demo.png    sales demo exchange
  video-shots/04-identity.png sales identity exchange
  03-chat-refund-flow.png    Parcelco refund flow
  14-scoopy-live.png         Scoopy login page (live)
  10-evals.png               eval gate screen
Output: images/linkedin-walkthrough.mp4 (1920x1080, h264 + aac)
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
AUDIO = HERE / "video-narration.wav"
OUT = HERE / "linkedin-walkthrough.mp4"

# (image, narration text for this segment) — segment durations are
# proportional to word counts, scaled to the real audio length.
SEGMENTS = [
    ("video-shots/01-opening.png",
     "I built one AI engine that runs three different agents."),
    ("video-shots/07-approvals.png",
     "Parcelco is a support agent for a parcel company. It checks "
     "orders, issues refunds inside strict rules, and opens tickets."),
    ("video-shots/06-scoopy-login.png",
     "Scoopy Doog is a real dog waste removal business here in "
     "Orange County. Its agent answers pricing questions and files "
     "callback requests for the office."),
    ("video-shots/02-pricing.png",
     "And the third one is a sales agent for my studio. It talks to "
     "business owners, shows them demo websites,"),
    ("video-shots/03-demo.png",
     "captures their details, and sends them to the intro call."),
    ("video-shots/08-evals.png",
     "All three run on the same engine, with the same guardrails. "
     "Every answer is grounded in documents, risky actions need "
     "approval, and nothing ships unless the evals pass."),
    ("video-shots/04-identity.png",
     "Three agents, one engine, all live."),
]


def audio_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def srt_time(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main():
    # Watchdog guard (2026-12-04): concurrent workers kept launching
    # duplicate builds that rewrote the same segments/output over each
    # other. Serialize with flock, and skip when the output is already
    # newer than every input so repeat launches are harmless no-ops.
    import fcntl

    lock_fh = open(HERE / ".build-video.lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("SKIP build-video already running")
        return 0
    missing = [img for img, _ in SEGMENTS if not (HERE / img).exists()]
    if missing or not AUDIO.exists():
        print("MISSING:", missing or "", "" if AUDIO.exists() else AUDIO)
        return 1
    if OUT.exists():
        newest_input = max(
            [AUDIO.stat().st_mtime]
            + [(HERE / img).stat().st_mtime for img, _ in SEGMENTS]
        )
        if OUT.stat().st_mtime >= newest_input:
            print(f"OK {OUT} up to date")
            return 0
    total = audio_duration(AUDIO)
    words = [len(text.split()) for _, text in SEGMENTS]
    scale = total / sum(words)
    durations = [w * scale for w in words]
    durations[-1] += 1.5  # hold the end card briefly past the voice

    # Captions: one cue per segment, split long ones in two.
    cues = []
    t = 0.0
    for (_, text), dur in zip(SEGMENTS, durations):
        parts = [text]
        if len(text) > 90:
            mid = len(text) // 2
            cut = text.rfind(". ", 0, mid + 20)
            if cut > 0:
                parts = [text[:cut + 1], text[cut + 2:]]
        share = dur / len(parts)
        for part in parts:
            cues.append((t, t + share, part))
            t += share
    srt = HERE / "video-captions.srt"
    with open(srt, "w") as f:
        for i, (a, b, text) in enumerate(cues, 1):
            f.write(f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{text}\n\n")

    # One slow-zoom clip per segment, then concat + captions + audio.
    clips = []
    for i, ((img, _), dur) in enumerate(zip(SEGMENTS, durations)):
        clip = HERE / f".seg{i}.mp4"
        frames = int(dur * 30)
        vf = (
            "scale=1920:1080:force_original_aspect_ratio=decrease,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=0x0d1526,"
            f"zoompan=z='min(zoom+0.0003,1.03)':d={frames}:s=1920x1080:fps=30"
        )
        subprocess.run(
            ["ffmpeg", "-y", "-loop", "1", "-i", str(HERE / img),
             "-vf", vf, "-t", f"{dur:.2f}", "-r", "30",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)],
            check=True, capture_output=True,
        )
        clips.append(clip)
    concat_list = HERE / ".concat.txt"
    concat_list.write_text("".join(f"file '{c}'\n" for c in clips))
    style = ("FontSize=18,PrimaryColour=&HFFFFFF,BackColour=&H99000000,"
             "BorderStyle=3,Outline=1,MarginV=30")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
         "-i", str(AUDIO),
         "-vf", f"subtitles={srt}:force_style='{style}'",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", str(OUT)],
        check=True, capture_output=True,
    )
    for c in clips:
        c.unlink()
    concat_list.unlink()
    print(f"OK {OUT} ({OUT.stat().st_size} bytes, audio {total:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
