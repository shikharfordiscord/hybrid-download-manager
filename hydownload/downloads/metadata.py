"""Bound torrent parsing before submitting a checked in-memory copy to aria2."""
from __future__ import annotations

import base64
import hashlib
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from hydownload.guard import MAX_BYTES, MAX_META, allowed_ip, filename, web_url


def decode(data):
    index = nodes = 0

    def parse(level):
        nonlocal index, nodes
        nodes += 1
        if level > 32 or nodes > 100000 or index >= len(data):
            raise ValueError("Invalid or oversized torrent")
        tag = data[index:index+1]
        index += 1
        if tag in (b"d", b"l"):
            obj: dict | list = {} if tag == b"d" else []
            while data[index:index+1] != b"e":
                value = parse(level + 1)
                if isinstance(obj, list):
                    obj.append(value)
                else:
                    if not isinstance(value, bytes) or value in obj:
                        raise ValueError("Invalid dictionary key")
                    obj[value] = parse(level + 1)
            index += 1
            return obj
        if tag == b"i":
            end = data.index(b"e", index, index + 22)
            digits = data[index:end]
            index = end + 1
            if not re.fullmatch(rb"0|-?[1-9][0-9]*", digits):
                raise ValueError("Invalid integer")
            return int(digits)
        end = data.index(b":", index-1, index+9)
        size = data[index-1:end]
        if not size.isdigit() or end + 1 + int(size) > len(data):
            raise ValueError("Invalid string length")
        index = end + 1 + int(size)
        return data[end+1:index]

    decoded = parse(0)
    if index != len(data) or not isinstance(decoded, dict):
        raise ValueError("Invalid torrent")
    return decoded


def encode(item):
    if isinstance(item, int):
        return b"i%d" % item + b"e"
    if isinstance(item, bytes):
        return b"%d:" % len(item) + item
    if isinstance(item, list):
        return b"l" + b"".join(map(encode, item)) + b"e"
    return b"d" + b"".join(encode(k)+encode(v) for k, v in item.items()) + b"e"


def component(raw):
    if not isinstance(raw, bytes):
        raise ValueError("Invalid path")
    name = raw.decode("utf8")
    if filename(name) != name or not name or name.startswith("."):
        raise ValueError("Unsafe torrent path")
    return name


def check_tree(info, root, resume=False):
    if not isinstance(info, dict) or b"file tree" in info or b"symlink path" in info:
        raise ValueError("Unsupported torrent format")
    name = component(info.get(b"name"))
    if info.get(b"name.utf-8", info[b"name"]) != info[b"name"]:
        raise ValueError("Ambiguous torrent name")
    multi = b"files" in info
    entries = info.get(b"files", [info])
    if (not isinstance(entries, list) or not 1 <= len(entries) <= 10000
            or multi and b"length" in info):
        raise ValueError("Invalid file list")
    seen = set()
    parents = set()
    total = 0
    control = root / (name + ".aria2")
    if control.is_symlink() or (control.exists() and not (resume and control.is_file() and control.stat().st_nlink == 1)):
        raise ValueError("Conflicting torrent control file")
    resume = resume and control.is_file()
    for entry in entries:
        if not isinstance(entry, dict) or b"symlink path" in entry or entry.get(b"attr", b"") not in (b"", b"p"):
            raise ValueError("Unsupported torrent attributes")
        size = entry.get(b"length")
        if not isinstance(size, int) or size < 0 or size > MAX_BYTES - total:
            raise ValueError("Invalid torrent size")
        total += size
        parts = entry.get(b"path") if multi else []
        if (not isinstance(parts, list) or len(parts) > 32 or (multi and not parts)
                or entry.get(b"path.utf-8", parts) != parts):
            raise ValueError("Invalid torrent path")
        path = root / name
        for raw in parts:
            parent = str(path).casefold()
            parents.add(parent)
            if parent in seen or path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError("Unsafe parent")
            path /= component(raw)
        key = str(path).casefold()
        if key in seen or key in parents or path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("Conflicting torrent path")
        seen.add(key)
        if path.exists() and not (resume and path.is_file() and path.stat().st_nlink == 1):
            raise ValueError("Torrent target exists. Choose another folder.")
    size, pieces = info.get(b"piece length"), info.get(b"pieces")
    if (not isinstance(size, int) or not 0 < size <= 128 * 1024**2 or not isinstance(pieces, bytes)
            or len(pieces) != 20 * ((total + size - 1) // size)):
        raise ValueError("Invalid piece table")


def tracker_urls(urls, relay):
    result = []
    for url in urls[:24]:
        try:
            if isinstance(url, bytes):
                url = url.decode()
            if not isinstance(url, str) or len(url) > 2048:
                continue
            p = urlsplit(url)
            if p.scheme == "udp" and p.port:
                web_url("http" + url[3:], relay.server.local)
                addresses = socket.getaddrinfo(p.hostname, p.port, socket.AF_INET, socket.SOCK_DGRAM)
                ip = next(a[4][0] for a in addresses if allowed_ip(str(a[4][0]), relay.server.local))
                result.append(f"udp://{ip}:{p.port}/announce")
            elif p.scheme in ("http", "https"):
                result.append(relay.tracker(url))
        except (ValueError, OSError, StopIteration):
            continue
    return result


def magnet(source, relay):
    if len(source) > 32768:
        raise ValueError("Magnet too large")
    params = parse_qs(urlsplit(source).query, max_num_fields=128)
    xt = params.get("xt", [""])[0]
    if not re.fullmatch(r"urn:btih:([0-9a-f]{40}|[a-z2-7]{32})", xt, re.I):
        raise ValueError("Invalid info hash")
    digest = xt[9:].upper()
    if len(digest) == 32:
        digest = base64.b32decode(digest).hex().upper()
    trackers = tracker_urls(params.get("tr", []), relay)
    return "magnet:?" + urlencode({"xt": "urn:btih:" + digest, "tr": trackers}, doseq=True, safe=":"), digest, trackers


def checked_bytes(path: Path, root, relay, expected="", trackers=None, resume=False):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_META:
        raise ValueError("Invalid or oversized metadata file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_META + 1)
    if len(raw) > MAX_META:
        raise ValueError("Oversized torrent")
    doc = decode(raw)
    info = doc.get(b"info")
    check_tree(info, root, resume)
    if expected and hashlib.sha1(encode(info)).hexdigest().upper() != expected:
        raise ValueError("Unexpected torrent identity")
    if trackers is None:
        urls = [doc[b"announce"]] if b"announce" in doc else []
        tiers = doc.get(b"announce-list", [])
        if isinstance(tiers, list):
            for tier in tiers[:24]:
                if isinstance(tier, list):
                    urls.extend(tier[:24])
        trackers = tracker_urls(list(dict.fromkeys(x for x in urls if isinstance(x, bytes))), relay)
    # Drop web seeds, DHT bootstrap nodes and other external references.
    clean = {}
    if trackers:
        clean[b"announce"] = trackers[0].encode()
        clean[b"announce-list"] = [[u.encode()] for u in trackers]
    clean[b"info"] = info
    return base64.b64encode(encode(clean)).decode("ascii")
