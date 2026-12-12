"""Verified audio replacement using synthetic media and an in-memory object store."""
import array
import asyncio
import errno
import shutil
import subprocess

import pytest

from light import motion_soundtrack, motion_workshop_media
from light.mode import LightError

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)], check=True, capture_output=True).stdout


def clip(path, *, color, seconds, audio=None, audio_seconds=None, audio_start=0):
    sound = ("-itsoffset", str(audio_start), "-f", "lavfi", "-i",
             f"aevalsrc={audio}:s=48000:d={audio_seconds or seconds}") if audio else ()
    ffmpeg("-f", "lavfi", "-i", f"color={color}:s=64x48:r=10:d={seconds}", *sound, "-c:v", "libx264",
           "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", path)


class Objects:
    def __init__(self, files):
        self.files = files
        self.read = []
        self.put = []

    async def get_object_chunks(self, key, *, internal):
        assert internal
        self.read.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        yield self.files[key].read_bytes()

    async def put_object_file(self, key, path, *, content_type):
        assert content_type == "video/mp4"
        self.put.append(key)
        shutil.copyfile(path, self.files["picture"].parent / "output.mp4")
        self.files[key] = self.files["picture"].parent / "output.mp4"


def tone_at(pcm, second):
    # Count positive zero crossings in a 0.1 s window to estimate frequency.
    start = int(second * 48000)
    window = pcm[start:start + 4800]
    return 10 * sum(before < 0 <= after for before, after in zip(window, window[1:]))


@pytest.mark.parametrize("length,start,original,io", [(30, 2.5, 35, "assembly"), (5, 1, 6, "stream")])
async def test_whole_video_soundtrack_is_private_continuous_and_keeps_every_frame(tmp_path, length, start, original, io):
    source, video = tmp_path / "source.mp4", tmp_path / "picture.mp4"
    clip(source, color="blue", seconds=original, audio="sin(2*PI*(220*t+5*t*t))")
    clip(video, color="red", seconds=length, audio="sin(2*PI*1000*t)")
    objects = Objects({"picture": video, "sealed-original": source})
    options = {"original_key": "sealed-original", "start_sec": start, "output_key": "final", "max_bytes": 4 * 1024 ** 2}
    if io == "assembly":
        output = tmp_path / "output.mp4"
        await motion_soundtrack.apply_file(objects, video, motion_soundtrack.Soundtrack("sealed-original", start), output)
        assert not objects.put
        assert objects.read == ["sealed-original"]
        assert output.stat().st_size > 0
    else:
        chunks = objects.get_object_chunks("picture", internal=True)
        size = await motion_soundtrack.apply_stream(objects, chunks, window_seconds=4.9, **options)
        assert objects.put == ["final"]
        output = objects.files["final"]
        assert 0 < output.stat().st_size == size
    picture_hash = ("-map", "0:v:0", "-c", "copy", "-f", "hash", "-")
    assert ffmpeg("-i", video, *picture_hash) == ffmpeg("-i", output, *picture_hash)

    pcm = array.array("h", ffmpeg("-i", output, "-map", "0:a:0", "-f", "s16le", "-ar", "48000", "-ac", "1", "-"))
    assert len(pcm) / 48000 == pytest.approx(length, abs=0.03)
    assert tone_at(pcm, 0.9) == pytest.approx(220 + 10 * (start + 0.9), abs=12)
    if io == "assembly":
        assert tone_at(pcm, 14.8) == pytest.approx(220 + 10 * (start + 14.8), abs=12)
        assert tone_at(pcm, 15.1) == pytest.approx(220 + 10 * (start + 15.1), abs=12)
    else:
        assert max(abs(sample) for sample in pcm[int(4.95 * 48000):]) < 10


@pytest.mark.parametrize("kind", ["silent", "audio_ended", "partial_audio", "late_audio", "impulse", "no_audio", "outside_picture"])
async def test_source_window_must_have_audible_samples_and_fit_the_picture(tmp_path, kind):
    source = tmp_path / "source.mp4"
    tone = "sin(2*PI*440*t)"
    clip(source, color="blue", seconds=8,
         audio={"silent": "0", "impulse": r"if(between(t\,3.4\,3.401)\,0.9\,0)", "no_audio": None}.get(kind, tone),
         audio_seconds={"audio_ended": 1.5, "partial_audio": 4.5, "late_audio": 4.5}.get(kind),
         audio_start=4 if kind == "late_audio" else 0)
    track = motion_soundtrack.Soundtrack("source", 3)
    expected = {
        "outside_picture": motion_soundtrack.WINDOW_ERROR,
        **dict.fromkeys(["audio_ended", "partial_audio", "late_audio"], motion_soundtrack.AUDIO_WINDOW_ERROR),
    }.get(kind, motion_soundtrack.SOURCE_ERROR)
    seconds = 6 if kind == "outside_picture" else 3
    objects = Objects({"source": source})
    with pytest.raises(motion_soundtrack.UnavailableSoundtrack, match=expected):
        await motion_soundtrack.validate_source(objects, track, seconds)
    with pytest.raises(motion_soundtrack.UnavailableSoundtrack, match=expected):
        motion_soundtrack.validate_local_source(source, track.start_sec, seconds)


@pytest.mark.parametrize("kind", ["missing_object", "audio_ended"])
async def test_unavailable_soundtrack_publishes_generated_picture_with_native_audio(tmp_path, kind):
    picture, source = tmp_path / "picture.mp4", tmp_path / "source.mp4"
    clip(picture, color="red", seconds=3, audio="sin(2*PI*1000*t)")
    files = {"picture": picture}
    if kind == "audio_ended":
        clip(source, color="blue", seconds=8, audio="sin(2*PI*440*t)", audio_seconds=1.5)
        files["source"] = source
    objects = Objects(files)
    callback = []

    async def record_fallback(error):
        assert not objects.put
        assert isinstance(error, motion_soundtrack.UnavailableSoundtrack)
        callback.append(True)
        return True

    size = await motion_soundtrack.apply_stream(
        objects, objects.get_object_chunks("picture", internal=True), original_key="source",
        start_sec=3, output_key="final", max_bytes=4 * 1024 ** 2, on_failure=record_fallback,
    )
    assert callback == [True] and objects.put == ["final"]
    assert objects.files["final"].read_bytes() == picture.read_bytes()
    assert size == picture.stat().st_size


async def test_output_without_audio_is_rejected_after_successful_mux(tmp_path, monkeypatch):
    picture, source, output = (tmp_path / name for name in ("picture.mp4", "source.mp4", "mixed.mp4"))
    clip(picture, color="red", seconds=3, audio="sin(2*PI*1000*t)")
    clip(source, color="blue", seconds=3, audio="sin(2*PI*440*t)")
    real_run = motion_soundtrack._run

    async def lose_muxed_audio(*argv, timeout):
        if argv[0] == "ffprobe" and argv[-1] == str(output):
            return b'{"streams":[{"codec_type":"video","duration":"3"}]}'
        return await real_run(*argv, timeout=timeout)

    monkeypatch.setattr(motion_soundtrack, "_run", lose_muxed_audio)
    store = Objects({"source": source})
    with pytest.raises(motion_soundtrack.SoundtrackError) as caught:
        await motion_soundtrack.apply_file(store, picture, motion_soundtrack.Soundtrack("source", 0), output)
    assert not isinstance(caught.value, motion_soundtrack.UnavailableSoundtrack)
    assert output.is_file() and not store.put


@pytest.mark.parametrize("failure", [
    LightError("MOTION_WORKSHOP_UNREADABLE_MEDIA", "FFmpeg exited nonzero", 422),
    OSError(errno.ENOSPC, "disk full"),
    TimeoutError(),
])
async def test_transient_soundtrack_faults_do_not_use_native_audio_on_first_failure(tmp_path, monkeypatch, failure):
    picture = tmp_path / "picture.mp4"
    picture.write_bytes(b"generated picture")
    objects = Objects({"picture": picture, "source": picture})
    errors = []

    async def fail(*_args, **_kwargs):
        raise failure

    async def check(error):
        errors.append(error)
        return False

    monkeypatch.setattr(motion_workshop_media, "_run", fail)
    with pytest.raises(motion_soundtrack.SoundtrackError):
        await motion_soundtrack.apply_stream(
            objects, objects.get_object_chunks("picture", internal=True), original_key="source", start_sec=0,
            output_key="final", max_bytes=1024, on_failure=check,
        )
    assert len(errors) == 1 and not isinstance(errors[0], motion_soundtrack.UnavailableSoundtrack)
    assert not objects.put


async def test_truncated_source_that_ffprobe_cannot_read_remains_retryable(tmp_path):
    source = tmp_path / "source.mp4"
    clip(source, color="blue", seconds=3, audio="sin(2*PI*440*t)")
    source.write_bytes(source.read_bytes()[:512])
    with pytest.raises(motion_soundtrack.SoundtrackError) as local:
        motion_soundtrack.validate_local_source(source, 0, 3)
    with pytest.raises(motion_soundtrack.SoundtrackError) as remote:
        await motion_soundtrack.validate_source(Objects({"source": source}), motion_soundtrack.Soundtrack("source", 0), 3)
    assert not isinstance(local.value, motion_soundtrack.UnavailableSoundtrack)
    assert not isinstance(remote.value, motion_soundtrack.UnavailableSoundtrack)


async def test_soundtrack_total_timeout_can_deliver_native_audio_without_fetching_generated_picture_again(tmp_path, monkeypatch):
    picture = tmp_path / "picture.mp4"
    picture.write_bytes(b"generated picture")
    objects = Objects({"picture": picture})

    async def stalled(*_args):
        await asyncio.Event().wait()

    async def check(error):
        assert not isinstance(error, motion_soundtrack.UnavailableSoundtrack)
        return motion_soundtrack.record_mix_failure(state, error)

    monkeypatch.setattr(motion_soundtrack, "_read_source", stalled)
    monkeypatch.setattr(motion_soundtrack, "PROCESSING_SECONDS", 0.01)
    state = {}
    for _ in range(motion_soundtrack.MAX_MIX_FAILURES - 1):
        with pytest.raises(motion_soundtrack.SoundtrackError):
            await motion_soundtrack.apply_stream(
                objects, objects.get_object_chunks("picture", internal=True), original_key="source", start_sec=0,
                output_key="final", max_bytes=1024, on_failure=check,
            )
    assert not objects.put
    size = await motion_soundtrack.apply_stream(
        objects, objects.get_object_chunks("picture", internal=True), original_key="source", start_sec=0,
        output_key="final", max_bytes=1024, on_failure=check,
    )
    assert objects.read == ["picture"] * motion_soundtrack.MAX_MIX_FAILURES
    assert size == picture.stat().st_size and objects.files["final"].read_bytes() == picture.read_bytes()


async def test_picture_clock_falls_back_to_packet_timing_instead_of_audio_duration(monkeypatch):
    async def packets(*argv, timeout):
        assert "v:0" in argv
        return b'{"packets":[{"pts_time":"0.00","duration_time":"0.25"},{"pts_time":"2.75","duration_time":"0.25"}]}'

    from pathlib import Path

    monkeypatch.setattr(motion_soundtrack, "_run", packets)
    length = await motion_soundtrack._picture_duration(
        Path("fragmented.mp4"), [{"codec_type": "video"}, {"codec_type": "audio", "duration": "5"}],
    )
    assert length == 3
