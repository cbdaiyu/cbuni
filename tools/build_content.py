#!/usr/bin/env python3
"""YouTube動画・note記事の一覧を content.json にまとめる。

使い方:
  python3 tools/build_content.py                 # YouTubeのRSS（最新15本）とnoteのRSSを取り込む
  python3 tools/build_content.py --videos x.json # まとめて取った動画一覧（JSON配列）も取り込む

既存の content.json の項目は残したまま、新しいものを足して上書きする。
機体名は data.json の機体名と、概要欄のチャプター（「2:22 金枠 フラウ・アドネSQ」の形）から拾う。
"""
import argparse, html, json, re, sys, time, unicodedata, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANNEL_ID = "UCiu6Dkgan4xfgyYXxcBzn1g"
NOTE_USER = "daiyu_cb"  # noteのユーザーID（note.com/daiyu_cb）
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "m": "http://search.yahoo.com/mrss/"}
IGNORE_TAGS = {"コズミックブレイク", "コズミックブレイクユニバーサル", "CBUNI", "CBUni", "CosmicBreakUniversal", "CosmicBreak"}
FRAME = re.compile(r"^(金枠|銀枠|銅枠|青枠|ゴールド|シルバー|ブロンズ|ブルー)\s*")
TITLE = re.compile(r"挙動参考：([^【]+?)\s*【")
CHAP = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})\s+(.+?)\s*$")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "cbuni-portal-builder", "Accept-Language": "ja"})
    return urllib.request.urlopen(req, timeout=30).read()


def norm(t):
    """表記ゆれ（全角半角・空白・ひらがなの「ぺ」・半角中黒）を吸収して比べるための形"""
    t = unicodedata.normalize("NFKC", t).replace("ぺ", "ペ").replace("べ", "ベ").replace("･", "・")
    return re.sub(r"\s+", "", t)


def machine_names():
    """{正規化した名前: data.json での表記}。「A/B」のようにまとめて書かれた行は分ける"""
    d = json.loads((ROOT / "data.json").read_text())
    rows = d["rows"] if isinstance(d, dict) else d
    out = {}
    for r in rows:
        for n in re.split(r"[/／]", r[1]):
            n = n.strip()
            if len(n) >= 3:
                out.setdefault(norm(n), n)
    return dict(sorted(out.items(), key=lambda kv: len(kv[0]), reverse=True))


def find_names(text, names):
    t = norm(text)
    hit = [k for k in names if k in t]
    return [names[k] for k in hit if not any(k != m and k in m for m in hit)]


def tag(title, desc, names):
    """[{"n": 機体名, "t": 秒 or None}] を返す。チャプターにあるものは秒つき。"""
    out, seen = [], set()
    for line in (desc or "").splitlines():
        m = CHAP.match(line)
        if not m:
            continue
        sec = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        label = m.group(4)
        hits = find_names(label, names)
        if not hits and FRAME.match(label):
            hits = [FRAME.sub("", label)]  # data.jsonにまだ無い機体も、枠つきの章なら機体名として扱う
        for n in hits:
            if n not in seen:
                seen.add(n); out.append({"n": n, "t": sec})
    m = TITLE.search(title)
    if m and "ガラポン" not in m.group(1):
        for n in find_names(m.group(1), names) or [m.group(1).strip()]:
            if n not in seen:
                seen.add(n); out.append({"n": n, "t": None})
    for n in find_names(title + "\n" + (desc or ""), names):
        if n not in seen:
            seen.add(n); out.append({"n": n, "t": None})
    return out


def kind_of(title, desc, link, given=None):
    if given in ("short", "live", "long"):
        return {"long": "video"}.get(given, given)
    if "/shorts/" in (link or ""):
        return "short"
    if "今夜はコズミック" in title or "年越し" in title or "配信" in (desc or "")[:40]:
        return "live"
    return "video"


def youtube_rss(names):
    root = ET.fromstring(fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"))
    for e in root.findall("a:entry", NS):
        title = e.find("a:title", NS).text or ""
        desc = e.find("m:group/m:description", NS).text or ""
        link = e.find("a:link", NS).get("href")
        yield {"id": e.find("yt:videoId", NS).text, "title": title,
               "date": e.find("a:published", NS).text[:10], "kind": kind_of(title, desc, link),
               "m": tag(title, desc, names)}


def videos_file(path, names):
    for v in json.loads(Path(path).read_text()):
        title, desc = v.get("title", ""), v.get("description", "")
        yield {"id": v["id"], "title": title, "date": (v.get("date") or v.get("publishedAt", ""))[:10],
               "kind": kind_of(title, desc, v.get("url", ""), v.get("kind") or v.get("videoType")),
               "m": tag(title, desc, names)}


def note_tags(url):
    """記事ページからハッシュタグを取り出す（#は付けない）"""
    s = fetch(url).decode("utf-8", "replace")
    return list(dict.fromkeys(html.unescape(t) for t in re.findall(r'data-testid="hashtag-tag-([^"]+)"', s)))


def note_rss(names):
    """noteのRSSから記事を取り、各記事のハッシュタグのうち機体名と一致するものを機体として扱う。
    本文からは拾わない。タグは後から付け直せるので毎回読み直す。"""
    if not NOTE_USER:
        return
    root = ET.fromstring(fetch(f"https://note.com/{NOTE_USER}/rss"))
    for it in root.iter("item"):
        url = it.findtext("link")
        title = it.findtext("title") or ""
        d = datetime.strptime(it.findtext("pubDate"), "%a, %d %b %Y %H:%M:%S %z")
        time.sleep(2)  # 連続で取りに行かない
        tags = note_tags(url)
        ms = [{"n": names[norm(t)], "t": None} for t in tags if norm(t) in names]
        miss = [t for t in tags if norm(t) not in names and norm(t).lower() not in {norm(x).lower() for x in IGNORE_TAGS}]
        if miss:
            print(f"  機体名と一致しないタグ: {title[:30]} → {', '.join(miss)}", file=sys.stderr)
        yield {"url": url, "title": title, "date": d.strftime("%Y-%m-%d"), "m": ms}


def merge(old, new):
    """新しい情報で上書きしつつ、機体の一覧は足し合わせる（概要欄から取れた再生位置を消さない）"""
    if not old:
        return new
    ms = {m["n"]: m for m in old.get("m", [])}
    for m in new.get("m", []):
        if m["n"] not in ms or ms[m["n"]]["t"] is None:
            ms[m["n"]] = m
    return {**old, **new, "m": list(ms.values())}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--videos", help="追加で取り込む動画一覧JSON")
    ap.add_argument("--offline", action="store_true", help="RSSを取りに行かない")
    a = ap.parse_args()
    names = machine_names()
    path = ROOT / "content.json"
    cur = json.loads(path.read_text()) if path.exists() else {"videos": [], "notes": []}
    vids = {v["id"]: v for v in cur["videos"]}
    notes = {n["url"]: n for n in cur["notes"]}
    src = []
    if a.videos:
        src.append(videos_file(a.videos, names))
    if not a.offline:
        src.append(youtube_rss(names))
    for s in src:
        for v in s:
            vids[v["id"]] = merge(vids.get(v["id"]), v)
    if not a.offline:
        for n in note_rss(names):
            notes[n["url"]] = n  # タグを外したら機体も外れるよう、足し合わせずに置き換える
    out = {"built": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
           "videos": sorted(vids.values(), key=lambda v: v["date"], reverse=True),
           "notes": sorted(notes.values(), key=lambda n: n["date"], reverse=True)}
    path.write_text(json.dumps(out, ensure_ascii=False, indent=0) + "\n")
    print(f"videos {len(out['videos'])}, notes {len(out['notes'])}", file=sys.stderr)


if __name__ == "__main__":
    main()
