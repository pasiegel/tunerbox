"""Setup's fast_start (streaming.fast_probe): live channels' ffmpeg looks at less of the stream before starting.
Off by default, so a server starts channels as it always has."""
from tunerbox import config, hls, streaming, tuner


def _on(monkeypatch, on):
    real = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: on if k == "fast_start" else real(k, d))


def _probe(cmd, before="-i"):
    """The -probesize given before the first `before`, or None."""
    head = cmd[:cmd.index(before)]
    return head[head.index("-probesize") + 1] if "-probesize" in head else None


def test_off_by_default():
    assert config.DEFAULTS["fast_start"] is False


def test_off_leaves_ffmpeg_as_it_was(monkeypatch):
    _on(monkeypatch, False)
    assert "-probesize" not in streaming.live_cmd("http://host/live/1.ts")
    assert "-probesize" not in tuner.derive_cmd("h264", "aac")
    assert "-probesize" not in hls._cmd(None)


def test_on_shortens_the_look_at_live_channels(monkeypatch):
    _on(monkeypatch, True)
    cmd = streaming.live_cmd("http://host/live/1.ts")
    assert _probe(cmd) == "1000000"
    assert cmd[cmd.index("-analyzeduration") + 1] == "1000000"
    assert _probe(tuner.derive_cmd("h264", "aac")) == "500000"       # the tuner's own stream on a pipe
    assert _probe(hls._cmd(None)) == "500000"


def test_on_leaves_on_demand_and_one_off_reads_alone(monkeypatch):
    _on(monkeypatch, True)
    assert "-probesize" not in streaming.input_args("http://host/movie/1.mkv", reconnect=False)
    assert "-probesize" not in hls._cmd("http://host/movie/1.mkv", pre=["-ss", "60"])


def test_setting_can_be_saved():
    assert config.clean_changes({"fast_start": True}, from_pc=True) == {"fast_start": True}
