"""Private subscriber feeds: one podcast RSS feed per series, holding only episodes you approve.

Layout under the plugin data dir::

    feeds/feeds.json                      series -> {title, token, keep, items[]}  (private)
    feeds/public/index.html               empty page, so a host that lists folders shows nothing
    feeds/public/<token>/feed.xml         the RSS feed a podcast player subscribes to
    feeds/public/<token>/<episode>.mp3    copies of the published episodes only

``feeds/public`` is the one folder you host (any static file host). Each series lives under a
random, unguessable token; nothing else from the episode library is copied there. Revoking a
series deletes its token folder and moves the feed to a new token, so the old URL stops working.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from email.utils import formatdate
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from .episodes import list_episodes

DEFAULT_KEEP = 30
_SERIES = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


class FeedError(Exception):
    """A feed request that cannot be carried out; the message says what to do."""


def _folder(root: Path) -> Path:
    return root / "feeds"


def _load(root: Path) -> dict[str, Any]:
    path = _folder(root) / "feeds.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise FeedError(f"{path} is not valid JSON: {exc}") from exc


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _save(root: Path, feeds: dict[str, Any]) -> None:
    _write_atomic(_folder(root) / "feeds.json", json.dumps(feeds, indent=2, ensure_ascii=False))


def _public(root: Path) -> Path:
    public = _folder(root) / "public"
    if not (public / "index.html").is_file():
        _write_atomic(public / "index.html", "")
    return public


def feed_url(base_url: str, token: str) -> str:
    return f"{base_url.rstrip('/')}/{token}/feed.xml"


def _require_base(base_url: str) -> str:
    base = (base_url or "").strip()
    if not base.startswith(("https://", "http://")):
        raise FeedError(
            "Set feed_base_url first: the public URL where you host the folder "
            "<plugin data>/feeds/public, e.g. "
            "`hermes config set plugins.entries.podcast.settings.feed_base_url https://example.com/podcast`.")
    return base


def _series(feeds: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in feeds:
        raise FeedError(f"No feed series {name!r}. Create it with `hermes podcast feed create {name}`.")
    return feeds[name]


def create(root: Path, base_url: str, name: str, title: str = "", keep: int = DEFAULT_KEEP) -> dict[str, Any]:
    base = _require_base(base_url)
    if not _SERIES.match(name):
        raise FeedError("Series names use lowercase letters, digits and dashes (e.g. daily-briefing).")
    feeds = _load(root)
    if name not in feeds:
        feeds[name] = {"title": title or name, "token": secrets.token_urlsafe(24),
                       "keep": max(1, min(500, int(keep))), "items": []}
        _save(root, feeds)
    series = feeds[name]
    _render(root, base, name, series)
    return {"series": name, "title": series["title"], "url": feed_url(base, series["token"]),
            "items": len(series["items"]), "keep": series["keep"]}


def _episode(root: Path, episode_id: str) -> dict[str, Any]:
    match = next((r for r in list_episodes(root, limit=10_000) if r["id"] == episode_id), None)
    if not match:
        raise FeedError(f"No episode with id {episode_id!r}. Run `hermes podcast list`.")
    return match


def preview(root: Path, base_url: str, name: str, episode_id: str) -> dict[str, Any]:
    """What `publish` would do, without changing anything."""
    base = _require_base(base_url)
    series = _series(_load(root), name)
    episode = _episode(root, episode_id)
    ids = [i["id"] for i in series["items"]]
    after = ids if episode_id in ids else [episode_id, *ids]
    return {"series": name, "url": feed_url(base, series["token"]), "episode": episode,
            "already_published": episode_id in ids,
            "bytes": Path(episode["audio"]).stat().st_size,
            "would_drop": after[series["keep"]:]}


def publish(root: Path, base_url: str, name: str, episode_id: str) -> dict[str, Any]:
    """Copy one approved episode into the series feed. Publishing it again changes nothing."""
    base = _require_base(base_url)
    feeds = _load(root)
    series = _series(feeds, name)
    episode = _episode(root, episode_id)
    if any(i["id"] == episode_id for i in series["items"]):
        return {"series": name, "url": feed_url(base, series["token"]), "published": False,
                "note": "Already in the feed; nothing changed."}
    folder = _public(root) / series["token"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{episode_id}.mp3"
    tmp = target.with_name(f".{target.name}.tmp")
    shutil.copyfile(episode["audio"], tmp)
    os.replace(tmp, target)
    series["items"].insert(0, {
        "id": episode_id, "title": episode.get("title") or episode_id,
        "description": _description(Path(episode["audio"]).parent),
        "duration": episode.get("duration_text") or "", "bytes": target.stat().st_size,
        "published": formatdate(time.time(), usegmt=True)})
    dropped = series["items"][series["keep"]:]
    del series["items"][series["keep"]:]
    for item in dropped:
        (folder / f"{item['id']}.mp3").unlink(missing_ok=True)
    _save(root, feeds)
    _render(root, base, name, series)
    return {"series": name, "url": feed_url(base, series["token"]), "published": True,
            "dropped": [i["id"] for i in dropped]}


def revoke(root: Path, base_url: str, name: str) -> dict[str, Any]:
    """Delete the series' public folder and move the feed to a new token: the old URL stops working."""
    base = _require_base(base_url)
    feeds = _load(root)
    series = _series(feeds, name)
    shutil.rmtree(_public(root) / series["token"], ignore_errors=True)
    series["token"] = secrets.token_urlsafe(24)
    folder = _public(root) / series["token"]
    folder.mkdir(parents=True, exist_ok=True)
    library = {r["id"]: r for r in list_episodes(root, limit=10_000)}
    series["items"] = [i for i in series["items"] if i["id"] in library]
    for item in series["items"]:
        shutil.copyfile(library[item["id"]]["audio"], folder / f"{item['id']}.mp3")
    _save(root, feeds)
    _render(root, base, name, series)
    return {"series": name, "url": feed_url(base, series["token"]), "items": len(series["items"])}


def delete(root: Path, name: str) -> dict[str, Any]:
    feeds = _load(root)
    series = _series(feeds, name)
    shutil.rmtree(_public(root) / series["token"], ignore_errors=True)
    del feeds[name]
    _save(root, feeds)
    return {"series": name, "deleted": True}


def list_series(root: Path, base_url: str) -> list[dict[str, Any]]:
    base = (base_url or "").strip()
    return [{"series": name, "title": s["title"], "items": len(s["items"]), "keep": s["keep"],
             "url": feed_url(base, s["token"]) if base else ""} for name, s in _load(root).items()]


def _description(folder: Path) -> str:
    try:
        return str(json.loads((folder / "episode.json").read_text(encoding="utf-8")).get("description") or "")
    except (OSError, ValueError):
        return ""


def _render(root: Path, base: str, name: str, series: dict[str, Any]) -> None:
    url = feed_url(base, series["token"])
    prefix = url.rsplit("/", 1)[0]
    items = "".join(
        "    <item>\n"
        f"      <title>{escape(i['title'])}</title>\n"
        f"      <description>{escape(i['description'])}</description>\n"
        f"      <guid isPermaLink=\"false\">{escape(i['id'])}</guid>\n"
        f"      <pubDate>{i['published']}</pubDate>\n"
        f"      <enclosure url={quoteattr(prefix + '/' + i['id'] + '.mp3')} length=\"{i['bytes']}\" type=\"audio/mpeg\"/>\n"
        + (f"      <itunes:duration>{escape(i['duration'])}</itunes:duration>\n" if i["duration"] else "")
        + "    </item>\n" for i in series["items"])
    title = escape(series["title"])
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{title}</title>\n"
        f"    <link>{escape(url)}</link>\n"
        f"    <description>{title}: episodes produced with Hermes Podcast Studio.</description>\n"
        f"    <atom:link href={quoteattr(url)} rel=\"self\" type=\"application/rss+xml\"/>\n"
        "    <itunes:block>Yes</itunes:block>\n"
        "    <itunes:explicit>false</itunes:explicit>\n"
        f"{items}"
        "  </channel>\n"
        "</rss>\n")
    _write_atomic(_public(root) / series["token"] / "feed.xml", xml)
