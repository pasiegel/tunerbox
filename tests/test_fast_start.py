"""Setup's fast_start (streaming.fast_probe): live channels' ffmpeg looks at less of the stream before starting.
Off by default, so a server starts channels as it always has."""
from tunerbox import config, hls, streaming, tuner


def _on(monkeypatch, on):
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: on if k == "fast_start" else real(k, d))


def _arg(cmd, name, before="-i"):
    """The value of `name` given before the first `before`, or None."""
    head = cmd[:cmd.index(before)]
    return head[head.index(name) + 1] if name in head else None


def test_off_by_default():
    assert config.DEFAULTS["fast_start"] is False


def test_off_leaves_ffmpeg_as_it_was(monkeypatch):
    _on(monkeypatch, False)
    for cmd in (streaming.live_cmd("http://host/live/1.ts"), tuner.derive_cmd("h264", "aac"), hls._cmd(None)):
        assert "-probesize" not in cmd and "-analyzeduration" not in cmd


def test_on_shortens_the_wait_for_a_missing_track(monkeypatch):
    _on(monkeypatch, True)
    for cmd in (streaming.live_cmd("http://host/live/1.ts"), tuner.derive_cmd("h264", "aac"), hls._cmd(None)):
        assert _arg(cmd, "-analyzeduration") == "2000000"


def test_on_never_limits_by_bytes(monkeypatch):
    """A byte limit ends the look before a busy HD channel's first keyframe or audio: black screen, no sound."""
    _on(monkeypatch, True)
    for cmd in (streaming.live_cmd("http://host/live/1.ts"), tuner.derive_cmd("h264", "aac"), hls._cmd(None)):
        assert "-probesize" not in cmd


def test_on_leaves_on_demand_and_one_off_reads_alone(monkeypatch):
    _on(monkeypatch, True)
    assert "-analyzeduration" not in streaming.input_args("http://host/movie/1.mkv", reconnect=False)
    assert "-analyzeduration" not in hls._cmd("http://host/movie/1.mkv", pre=["-ss", "60"])


def test_setting_can_be_saved():
    assert config.clean_changes({"fast_start": True}, from_pc=True) == {"fast_start": True}
