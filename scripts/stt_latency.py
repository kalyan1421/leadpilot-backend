"""
Where does speech-to-text time actually go?

The 2026-09-07 audit named chunked/parallel STT as the biggest remaining
latency lever, but nothing had ever measured whether that is true. It is only
true if Sarvam's batch latency SCALES WITH AUDIO LENGTH. If most of the wall
clock is fixed queue/scheduling overhead, splitting one file into four parallel
jobs pays that overhead four times and wins nothing — while adding real
diarization-stitching risk.

So: measure the fixed vs variable split before building anything. This times
each phase of a batch job (create / upload / process / download) against files
of different durations and fits a straight line through the total.

Usage:
  python scripts/stt_latency.py                    # every file in Audio/
  python scripts/stt_latency.py --files a.mp3,b.mp3
  python scripts/stt_latency.py --max 3            # cheapest useful sample

Costs real credits: Sarvam STT is billed per hour of audio (~Rs 45/hr), so a
3-minute file is well under a rupee.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import argparse
import glob
import subprocess
import tempfile
import time

from app.config import settings
from app.utils.sarvam import _parse_diarized, _run_with_rotation


def _duration(path):
    """Seconds of audio, via ffprobe. None if it can't be read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(out.stdout.strip())
    except Exception:
        return None


def _timed_transcribe(path):
    """One batch job, with a stopwatch on each phase.

    Mirrors utils.sarvam.transcribe_file exactly — same model, mode, diarization
    and poll interval — so the numbers describe the real pipeline, not a
    variant of it.
    """
    phases = {}

    def call(client):
        t0 = time.time()
        job = client.speech_to_text_job.create_job(
            model=settings.sarvam_stt_model,
            mode="transcribe",
            with_diarization=True,
            with_timestamps=True,
            language_code="unknown",
            num_speakers=2,
        )
        phases["create"] = time.time() - t0

        t = time.time()
        job.upload_files(file_paths=[path], timeout=600)
        phases["upload"] = time.time() - t

        t = time.time()
        job.start()
        job.wait_until_complete(poll_interval=2)
        phases["process"] = time.time() - t
        if job.is_failed():
            raise RuntimeError(f"Sarvam STT job {job.job_id} failed")

        t = time.time()
        out_dir = tempfile.mkdtemp(prefix="stt_latency_")
        job.download_outputs(output_dir=out_dir)
        phases["download"] = time.time() - t
        return _parse_diarized(out_dir)

    t_all = time.time()
    result = _run_with_rotation(call)
    phases["total"] = time.time() - t_all
    return phases, result


def _fit(points):
    """Least-squares fit of total = fixed + per_second * duration.

    The intercept is what chunking can never remove (it is paid once per job,
    so N chunks pay it N times); the slope is the only part parallelism can
    actually divide.
    """
    n = len(points)
    if n < 2:
        return None, None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return None, None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    return my - slope * mx, slope


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", help="comma-separated audio paths (default: Audio/*)")
    ap.add_argument("--max", type=int, default=3, help="how many files to measure")
    args = ap.parse_args()

    if args.files:
        paths = [p.strip() for p in args.files.split(",") if p.strip()]
    else:
        paths = sorted(glob.glob(os.path.join(settings.audio_source_path, "*")))
    paths = [p for p in paths if os.path.isfile(p)]
    if not paths:
        sys.exit("No audio files found.")

    # Spread the sample across the duration range — a fit needs a lever arm,
    # so measuring three similar-length files tells you almost nothing.
    with_dur = [(p, _duration(p)) for p in paths]
    with_dur = [(p, d) for p, d in with_dur if d]
    with_dur.sort(key=lambda x: x[1])
    if len(with_dur) > args.max:
        idx = [round(i * (len(with_dur) - 1) / (args.max - 1)) for i in range(args.max)] \
            if args.max > 1 else [0]
        with_dur = [with_dur[i] for i in sorted(set(idx))]

    print("=" * 78)
    print(f"STT LATENCY  model={settings.sarvam_stt_model}  diarization=on  2 speakers")
    print("=" * 78)
    print(f"{'file':<30}{'audio':>8}{'create':>8}{'upload':>8}{'process':>9}{'dl':>7}{'TOTAL':>8}{'x-RT':>7}")
    print("-" * 78)

    points = []
    for path, dur in with_dur:
        try:
            phases, result = _timed_transcribe(path)
        except Exception as e:
            print(f"{os.path.basename(path)[:29]:<30}  FAILED: {str(e)[:40]}")
            continue
        points.append((dur, phases["total"]))
        print(f"{os.path.basename(path)[:29]:<30}{dur:7.0f}s{phases['create']:7.1f}s"
              f"{phases['upload']:7.1f}s{phases['process']:8.1f}s{phases['download']:6.1f}s"
              f"{phases['total']:7.1f}s{dur / phases['total']:6.1f}x")

    print("-" * 78)
    if len(points) >= 2:
        fixed, per_sec = _fit(points)
        if fixed is not None:
            print(f"total ≈ {fixed:.0f}s fixed  +  {per_sec:.2f}s per second of audio")
            print()
            print("What this means for chunking:")
            print(f"  - The {fixed:.0f}s intercept is per-JOB overhead. Splitting a file into N")
            print(f"    parallel jobs pays it N times, it does not divide.")
            # Judge on ABSOLUTE seconds saved, never on the ratio. A ratio test
            # cheerfully reports "33% faster!" for a 5-second saving that costs
            # weeks of diarization-stitching work and permanent accuracy risk.
            MIN_WORTHWHILE_SAVING = 30.0  # seconds off a single call
            for mins in (5, 10, 30):
                secs = mins * 60
                whole = fixed + per_sec * secs
                # 4 parallel chunks: each is 1/4 the audio, all pay the fixed cost,
                # and the slowest one gates the result.
                chunked = fixed + per_sec * (secs / 4)
                saved = whole - chunked
                verdict = ("WORTH IT" if saved >= MIN_WORTHWHILE_SAVING
                           else f"no — saves only {saved:.0f}s")
                print(f"  - {mins:>2}-min call: {whole:5.0f}s whole  vs  ~{chunked:5.0f}s in 4 chunks"
                      f"   -> {verdict}")
            print()
            print("  Chunking is only worth building if it saves tens of seconds per call.")
            print("  Against that, each chunk needs its OWN agent/lead role classification")
            print("  (~6s each via Gemini, and diarization speaker ids are not comparable")
            print("  across jobs) — so a 4-way split can easily ADD more latency than it")
            print("  removes, on top of the accuracy risk of stitching speakers together.")
            print()
            print("  (Chunking also has to re-establish which speaker is the agent in each")
            print("   chunk, since diarization ids are not comparable across jobs.)")
    else:
        print("Need at least 2 successful measurements to separate fixed from variable cost.")
    print("=" * 78)


if __name__ == "__main__":
    main()
