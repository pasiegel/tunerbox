"""The paired-device list (settings.json "devices") is changed under one lock, and never edited in place."""
import threading
import time

from tunerbox import config, remote


class Req:
    def __init__(self, token):
        self.cookies = {remote.COOKIE: token}


def _pair(name):
    remote.start_pairing()
    return remote.complete_pairing(remote._pair["code"], name)


def test_a_removed_phone_is_not_brought_back_by_its_last_seen_stamp(monkeypatch):
    tok = _pair("Phone A")
    _pair("Phone B")
    a = next(d for d in config.get("devices") if d["name"] == "Phone A")
    config.update({"devices": [{**d, "last_seen": 0} if d["id"] == a["id"] else d for d in config.get("devices")]})
    # device() is stamping last_seen when remove_device() runs: before the fix its old copy was written back
    real_update, entered, go = config.update, threading.Event(), threading.Event()

    def slow_update(changes):
        if threading.current_thread().name == "stamp":
            entered.set()
            go.wait(2)
        return real_update(changes)
    monkeypatch.setattr(config, "update", slow_update)
    t = threading.Thread(target=remote.device, args=(Req(tok),), name="stamp")
    t.start()
    assert entered.wait(2)
    remover = threading.Thread(target=remote.remove_device, args=(a["id"],))
    remover.start()
    time.sleep(0.1)
    go.set()
    t.join(2)
    remover.join(2)
    assert [d["name"] for d in config.get("devices")] == ["Phone B"]
    assert remote.device(Req(tok)) is None


def test_device_and_rename_dont_change_the_cached_list_in_place():
    tok = _pair("Phone")
    cached = config.get("devices")
    snapshot = [dict(d) for d in cached]
    config.update({"devices": [{**d, "last_seen": 0} for d in cached]})
    cached = config.get("devices")
    snapshot = [dict(d) for d in cached]
    assert remote.device(Req(tok))["name"] == "Phone"
    remote.rename_device(cached[0]["id"], "Kitchen")
    assert [dict(d) for d in cached] == snapshot                 # the old list object is untouched
    assert config.get("devices")[0]["name"] == "Kitchen" and config.get("devices")[0]["last_seen"] > 0
