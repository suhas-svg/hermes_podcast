"""Subscriber feeds: one private, revocable podcast feed per series, holding only approved episodes."""

from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET

from test_podcast_plugin import SCRIPT, _produce, _tools, tools_mod

BASE = "https://feeds.example.test/podcast"
NO_FFMPEG = {"ffmpeg_path": "no-such-ffmpeg-binary"}  # fake synth bytes are not real MP3 frames


def _feed(tools, *argv):
    """Run `hermes podcast feed ...` through the plugin's real argparse setup; return (rc, stdout)."""
    parser = argparse.ArgumentParser()
    tools_mod._setup_cli(parser)
    return tools.cli(parser.parse_args(["feed", *argv]))


def _public(tmp_path):
    return tmp_path / "feeds" / "public"


def _items(xml_path):
    root = ET.parse(xml_path).getroot()
    return [(i.findtext("guid"), i.find("enclosure").attrib["url"]) for i in root.iter("item")]


def test_feed_publishes_only_approved_episodes_once_and_revoke_stops_retrieval(tmp_path, capsys):
    tools = _tools(tmp_path, feed_base_url=BASE, **NO_FFMPEG)
    first, second = _produce(tools), _produce(tools, {**SCRIPT, "title": "Second"})
    private = _produce(tools, {**SCRIPT, "title": "Private notes"})
    assert _feed(tools, "create", "daily", "--title", "Morning briefing") == 0
    url = capsys.readouterr().out.split("Subscribe URL: ")[1].split()[0]
    token = url.split("/")[-2]
    assert url == f"{BASE}/{token}/feed.xml" and len(token) >= 32

    # Publishing without --yes is a preview: nothing leaves the private library.
    assert _feed(tools, "publish", "daily", first["episode_id"]) == 0
    assert "Preview" in capsys.readouterr().out
    assert _items(_public(tmp_path) / token / "feed.xml") == []

    for episode in (first, second, second):  # the retry of the second must not duplicate it
        assert _feed(tools, "publish", "daily", episode["episode_id"], "--yes") == 0
    feed_xml = _public(tmp_path) / token / "feed.xml"
    items = _items(feed_xml)
    assert [g for g, _ in items] == [second["episode_id"], first["episode_id"]]
    assert all(u.startswith(f"{BASE}/{token}/") for _, u in items)
    published = sorted(p.name for p in (_public(tmp_path) / token).iterdir())
    assert published == sorted(["feed.xml", f"{first['episode_id']}.mp3", f"{second['episode_id']}.mp3"])
    assert private["episode_id"] not in feed_xml.read_text(encoding="utf-8")

    assert _feed(tools, "revoke", "daily") == 0
    new_url = capsys.readouterr().out.split("Subscribe URL: ")[1].split()[0]
    assert not (_public(tmp_path) / token).exists() and token not in new_url
    assert [g for g, _ in _items(_public(tmp_path) / new_url.split("/")[-2] / "feed.xml")] == \
        [second["episode_id"], first["episode_id"]]


def test_feed_retention_drops_oldest_items_and_their_audio(tmp_path):
    tools = _tools(tmp_path, feed_base_url=BASE, **NO_FFMPEG)
    _feed(tools, "create", "daily", "--keep", "2")
    ids = [_produce(tools, {**SCRIPT, "title": f"Ep {n}"})["episode_id"] for n in range(3)]
    for episode_id in ids:
        _feed(tools, "publish", "daily", episode_id, "--yes")
    token = json.loads((tmp_path / "feeds" / "feeds.json").read_text())["daily"]["token"]
    folder = _public(tmp_path) / token
    assert [g for g, _ in _items(folder / "feed.xml")] == [ids[2], ids[1]]
    assert not (folder / f"{ids[0]}.mp3").exists()
    assert (tmp_path / "episodes" / ids[0] / "episode.mp3").is_file()  # the library copy stays


def test_feed_publish_without_base_url_is_refused(tmp_path, capsys):
    tools = _tools(tmp_path, **NO_FFMPEG)
    episode = _produce(tools)
    assert _feed(tools, "create", "daily") == 1
    assert "feed_base_url" in capsys.readouterr().out
    assert _feed(tools, "publish", "daily", episode["episode_id"], "--yes") == 1
    assert not _public(tmp_path).exists() or not any(_public(tmp_path).glob("*/feed.xml"))


def test_slash_feed_lists_series(tmp_path):
    tools = _tools(tmp_path, feed_base_url=BASE, **NO_FFMPEG)
    _feed(tools, "create", "daily")
    assert "daily" in tools.slash("feed list")
