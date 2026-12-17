#!/usr/bin/env python3
"""
Downly: paste a video link from (almost) any social network and it is saved
into the "Downly" folder that sits next to this file.

Setup:   pip install flask yt-dlp        (and install ffmpeg for HD merge / MP3)
Run:     python downly.py                then open http://127.0.0.1:8080
Phone on the same Wi-Fi:  HOST=0.0.0.0 python downly.py
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

if not os.environ.get("NO_UPDATE"):  # sites change often; keep yt-dlp fresh (set NO_UPDATE=1 to skip)
    print("Checking for yt-dlp updates...")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "-q", "--retries", "0",
                        "--timeout", "10", "yt-dlp[default]"], timeout=90,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass

import yt_dlp  # noqa: E402
from flask import Flask, Response, abort, jsonify, request, send_from_directory

FOLDER = Path(__file__).resolve().parent / "Downly"
FOLDER.mkdir(exist_ok=True)
MEDIA = {".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3"}
HAS_FFMPEG = shutil.which("ffmpeg") is not None
THUMBS = FOLDER / ".thumbs"
THUMBS.mkdir(exist_ok=True)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PLATFORMS = {
    "youtube.com": "YouTube", "youtu.be": "YouTube",
    "tiktok.com": "TikTok", "instagram.com": "Instagram",
    "facebook.com": "Facebook", "fb.watch": "Facebook",
    "twitter.com": "X (Twitter)", "x.com": "X (Twitter)",
    "snapchat.com": "Snapchat", "reddit.com": "Reddit",
    "pinterest.com": "Pinterest", "vimeo.com": "Vimeo",
    "twitch.tv": "Twitch", "dailymotion.com": "Dailymotion",
    "linkedin.com": "LinkedIn", "threads.net": "Threads",
    "t.me": "Telegram", "likee.video": "Likee",
}


def platform_of(url):
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    for key, name in PLATFORMS.items():
        if host == key or host.endswith("." + key):
            return name
    return None


def format_options(kind):
    if kind == "audio":
        return {"format": "ba/b", "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}]}
    cap = "[height<=720]" if kind == "720" else ""
    if not HAS_FFMPEG:  # no ffmpeg: take a single ready-made mp4 stream
        return {"format": f"b{cap}[ext=mp4]/b{cap}/b"}
    return {"format": f"bv*{cap}+ba/b{cap}/b", "merge_output_format": "mp4"}


SNAP_USER_LINK = re.compile(r"snapchat\.com/(?:t/|(?:@[^/]+/)?spotlight/)", re.I)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def snapchat_spotlight(url, ydl):
    """yt-dlp does not understand snapchat.com/t/... or /@user/spotlight/... links, so read the
    page ourselves (following redirects), find the video file, and hand it to yt-dlp as mp4."""
    resp = ydl.urlopen(url)  # yt-dlp's own browser-like request (plain urllib got refused with 404)
    page = resp.read().decode("utf-8", "replace")
    url = resp.url  # final address after redirects
    m = (re.search(r'"contentUrl"\s*:\s*"(https?:[^"]+)"', page)
         or re.search(r'<meta[^>]+property="og:video(?::url)?"[^>]+content="([^"]+)"', page))
    if not m:
        raise ValueError("No public video found at this Snapchat link. Open it in your browser "
                         "and copy the full link from the address bar instead.")
    media = m.group(1)
    if "\\" in media:  # JSON escapes such as \u002F
        media = json.loads(f'"{media}"')
    t = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', page)
    vid = re.sub(r"\W+", "", url.split("?")[0].rstrip("/").rsplit("/", 1)[-1])[-16:] or "snap"
    return {"id": vid, "title": html.unescape(t.group(1)) if t else "Snapchat Spotlight",
            "url": html.unescape(media), "ext": "mp4", "extractor": "Snapchat",
            "extractor_key": "Snapchat"}


IG_LINK = re.compile(r"instagram\.com/(?:[^/?#]+/)?(?:reels?|p|tv)/([\w-]+)", re.I)


def instagram_embed(url, ydl):
    """Fallback for PUBLIC Instagram posts when yt-dlp is blocked: read the public embed page."""
    code = IG_LINK.search(url).group(1)
    page = ydl.urlopen(f"https://www.instagram.com/p/{code}/embed/captioned/").read().decode("utf-8", "replace")
    m = re.search(r'video_url\\*"\s*:\s*\\*"(https?:.+?)\\*"', page)
    if not m:
        raise ValueError("No public video found in this Instagram post")
    media = re.sub(r"\\+/", "/", re.sub(r"\\+u0026", "&", m.group(1)))
    return {"id": code, "title": f"Instagram {code}", "url": html.unescape(media), "ext": "mp4",
            "extractor": "Instagram", "extractor_key": "Instagram"}


jobs = {}


def run(job, url, kind):
    def hook(d):
        info = d.get("info_dict") or {}
        if info.get("title"):
            job["title"] = info["title"]
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                job["progress"] = round(d["downloaded_bytes"] * 100 / total)
            job["speed"] = d.get("speed") or 0

    opts = {
        "outtmpl": str(FOLDER / "%(title).80s [%(id)s].%(ext)s"),
        "progress_hooks": [hook],
        "noplaylist": True,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 20,
        "retries": 5,
        "quiet": True,
        "no_warnings": True,
        "windowsfilenames": True,
        **format_options(kind),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            if SNAP_USER_LINK.search(url):
                info = ydl.process_ie_result(snapchat_spotlight(url, ydl), download=True)
            else:
                try:
                    info = ydl.extract_info(url, download=True)
                except Exception as first:
                    if not IG_LINK.search(url):
                        raise
                    try:  # Instagram blocked yt-dlp: try the public embed page instead
                        info = ydl.process_ie_result(instagram_embed(url, ydl), download=True)
                    except Exception:
                        raise first
        job["platform"] = job["platform"] or info.get("extractor_key")
        job["status"] = "done"
    except Exception as e:  # show a readable reason instead of crashing
        job["status"] = "error"
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")
        if "HTTP Error 404" in msg:
            msg = "The site says this page was not found (404). The link may be deleted, expired or incomplete."
        elif re.search(r"empty media|log ?in|logged|sign in|private|rate.?limit|restricted|cookies", msg, re.I):
            msg = ("This post needs a login (private, restricted or temporarily blocked). "
                   "Public posts work with just a link. Try again in a few minutes.")
        job["error"] = msg[:200]


app = Flask(__name__)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.get("/api/detect")
def detect():
    return jsonify(platform=platform_of(request.args.get("url", "")))


@app.post("/api/download")
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not re.match(r"^https?://\S+$", url, re.I):
        return jsonify(error="Paste a full link that starts with http:// or https://"), 400
    kind = data.get("format") if data.get("format") in ("best", "720", "audio") else "best"
    if kind == "audio" and not HAS_FFMPEG:
        return jsonify(error="MP3 needs ffmpeg. Install it, or pick a video quality."), 400
    job = dict(id=uuid.uuid4().hex[:8], title=url, platform=platform_of(url),
               status="downloading", progress=0, speed=0, error=None)
    jobs[job["id"]] = job
    threading.Thread(target=run, args=(job, url, kind), daemon=True).start()
    return jsonify(job)


@app.get("/api/state")
def state():
    files = sorted((p for p in FOLDER.iterdir() if p.suffix.lower() in MEDIA),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return jsonify(
        jobs=[j for j in jobs.values() if j["status"] != "done"],
        files=[{"name": p.name, "size": p.stat().st_size,
                "audio": p.suffix.lower() in (".mp3", ".m4a")} for p in files])


@app.post("/api/dismiss/<jid>")
def dismiss(jid):
    jobs.pop(jid, None)
    return jsonify(ok=True)


@app.get("/files/<path:name>")
def files(name):
    return send_from_directory(FOLDER, name, as_attachment=bool(request.args.get("dl")))


@app.get("/thumb/<path:name>")
def thumb(name):
    p = (FOLDER / name).resolve()
    t = THUMBS / (p.name + ".jpg")
    if p.parent != FOLDER or not p.is_file():
        abort(404)
    if not t.exists() and HAS_FFMPEG:
        for ss in ("1", "0"):  # second try for clips shorter than 1 second
            subprocess.run(["ffmpeg", "-y", "-ss", ss, "-i", str(p), "-frames:v", "1",
                            "-vf", "scale=240:-2", str(t)],
                           capture_output=True, timeout=40, creationflags=NO_WINDOW)
            if t.exists():
                break
    if not t.exists():
        abort(404)
    r = send_from_directory(THUMBS, t.name)
    r.headers["Cache-Control"] = "max-age=86400"
    return r


@app.delete("/files/<path:name>")
def delete(name):
    p = (FOLDER / name).resolve()
    if p.parent != FOLDER or not p.is_file():
        abort(404)
    p.unlink()
    (THUMBS / (p.name + ".jpg")).unlink(missing_ok=True)
    return jsonify(ok=True)


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Downly</title>
<style>
:root{--bg:#050a1a;--panel:#0e1530;--line:#1d2a55;--text:#f2f5ff;--mute:#8d9bc4;--blue:#2f7bff;--cyan:#4cc3ff;--err:#ff7b8a}
*{box-sizing:border-box;margin:0}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--text);min-height:100vh;
 background:radial-gradient(120% 40% at 0% 0%,#0b3bd6 0%,transparent 60%),var(--bg)}
main{max-width:480px;margin:0 auto;padding:20px 18px 40px}
header{display:flex;align-items:center;gap:12px;margin-bottom:20px}
header h1{font-size:30px;font-weight:700;letter-spacing:-.5px}
.field{display:flex;align-items:center;gap:10px;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:0 6px 0 14px;height:56px}
.field input{flex:1;min-width:0;background:none;border:0;outline:0;color:var(--text);font-size:16px}
.field input::placeholder{color:var(--mute)}
.field:focus-within{border-color:var(--blue)}
.ghost{background:none;border:0;color:var(--cyan);font-weight:600;font-size:14px;padding:10px;cursor:pointer;border-radius:10px}
.seg{display:flex;gap:8px;margin:12px 0}
.seg button{flex:1;height:38px;border-radius:12px;border:1px solid var(--line);background:var(--panel);color:var(--mute);font-size:14px;cursor:pointer}
.seg button.on{color:#fff;border-color:var(--blue);background:#10265e}
#go{width:100%;height:56px;border:0;border-radius:16px;color:#fff;font-size:18px;font-weight:600;cursor:pointer;
 background:linear-gradient(180deg,#3d8bff,#1566f5);box-shadow:0 8px 24px #1566f555;display:flex;align-items:center;justify-content:center;gap:10px}
#go:active{transform:translateY(1px)}
#hint{min-height:22px;margin:8px 4px 0;font-size:14px;color:var(--mute)}
#hint.err{color:var(--err)}
h2{font-size:20px;margin:26px 0 12px}
.quick{display:grid;grid-template-columns:repeat(5,1fr);gap:8px}
.quick a{background:var(--panel);border-radius:16px;padding:12px 2px 10px;text-align:center;color:var(--text);text-decoration:none;font-size:12px}
.quick i{display:grid;place-items:center;width:42px;height:42px;border-radius:12px;margin:0 auto 8px;font-style:normal;font-weight:800;font-size:20px;color:#fff}
.card{display:flex;align-items:center;gap:12px;background:var(--panel);border-radius:16px;padding:8px;margin-bottom:10px;position:relative}
.thumb{width:84px;height:64px;border-radius:12px;object-fit:cover;background:#16204a;display:grid;place-items:center;font-size:26px;flex:none}
.info{flex:1;min-width:0}
.t{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.s{font-size:13px;color:var(--mute);margin-top:4px}
.s.err{color:var(--err);white-space:normal}
.bar{height:6px;background:#16204a;border-radius:3px;margin-top:8px;overflow:hidden}
.bar b{display:block;height:100%;background:linear-gradient(90deg,var(--cyan),var(--blue));transition:width .4s}
.act{display:flex;gap:2px}
.act button,.act a{width:38px;height:38px;border-radius:50%;border:0;background:none;color:var(--text);font-size:17px;cursor:pointer;display:grid;place-items:center;text-decoration:none}
.act .play{border:2px solid #6b7aa8}
.empty{color:var(--mute);font-size:14px;padding:6px 2px}
dialog{border:0;border-radius:18px;padding:10px;background:var(--panel);width:min(92vw,720px);color:var(--text)}
dialog::backdrop{background:#000b}
dialog video{width:100%;border-radius:12px;max-height:70vh;background:#000}
dialog button{margin-top:10px;width:100%;height:44px;border-radius:12px;border:0;background:#16204a;color:#fff;font-size:15px;cursor:pointer}
button:focus-visible,a:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
</style></head>
<body><main>
<header>
 <svg viewBox="0 0 64 64" width="46" height="46" aria-hidden="true"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4cc3ff"/><stop offset="1" stop-color="#1769ff"/></linearGradient></defs><rect x="2" y="2" width="60" height="60" rx="16" fill="#070d1f" stroke="url(#g)" stroke-width="2.5"/><path d="M26 13h12v16h9L32 46 17 29h9z" fill="#fff"/><path d="M11 38c6 13 27 15 39 2" fill="none" stroke="url(#g)" stroke-width="4" stroke-linecap="round"/></svg>
 <h1>Downly</h1>
</header>

<div class="field">
 <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#8d9bc4" stroke-width="2" stroke-linecap="round"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>
 <input id="url" type="url" inputmode="url" placeholder="Paste video link here..." autocomplete="off">
 <button class="ghost" id="paste" type="button">Paste</button>
</div>
<div class="seg" role="group" aria-label="Format">
 <button data-f="best" class="on" type="button">Best quality</button>
 <button data-f="720" type="button">720p</button>
 <button data-f="audio" type="button">MP3</button>
</div>
<button id="go" type="button">
 <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0-5-5m5 5 5-5M5 20h14"/></svg>Download
</button>
<p id="hint"></p>

<h2>Quick Access</h2>
<nav class="quick">
 <a href="https://www.youtube.com" target="_blank" rel="noopener"><i style="background:#ee1d1d">&#9654;</i>YouTube</a>
 <a href="https://www.tiktok.com" target="_blank" rel="noopener"><i style="background:#000;box-shadow:inset 2px 0 #25f4ee,inset -2px 0 #fe2c55">&#9835;</i>TikTok</a>
 <a href="https://www.instagram.com" target="_blank" rel="noopener"><i style="background:linear-gradient(45deg,#fdb43d,#e1306c,#6a3df0)">&#9711;</i>Instagram</a>
 <a href="https://www.facebook.com" target="_blank" rel="noopener"><i style="background:#1877f2">f</i>Facebook</a>
 <a href="https://www.snapchat.com" target="_blank" rel="noopener"><i style="background:#fffc00">&#128123;</i>Snapchat</a>
</nav>

<div id="jobs" style="margin-top:22px"></div>
<h2 style="margin-top:14px">Downloads</h2>
<div id="files"></div>
</main>

<dialog id="dlg"><video id="vid" controls playsinline></video><button id="close" type="button">Close</button></dialog>

<script>
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const size = n => n > 1e9 ? (n/1e9).toFixed(1)+" GB" : (n/1e6).toFixed(n < 1e7 ? 1 : 0)+" MB";
const hint = (t, bad) => { $("#hint").textContent = t; $("#hint").className = bad ? "err" : ""; };
let fmt = "best", last = "", timer;

document.querySelectorAll(".seg button").forEach(b => b.onclick = () => {
  fmt = b.dataset.f;
  document.querySelectorAll(".seg button").forEach(x => x.classList.toggle("on", x === b));
});

$("#paste").onclick = async () => {
  try { $("#url").value = await navigator.clipboard.readText(); $("#url").dispatchEvent(new Event("input")); }
  catch { $("#url").focus(); hint("Long-press the field and choose Paste.", false); }
};

$("#url").oninput = async () => {
  const u = $("#url").value.trim();
  if (!u) return hint("");
  const r = await (await fetch("/api/detect?url=" + encodeURIComponent(u))).json();
  hint(r.platform ? "Detected: " + r.platform : "");
};

$("#go").onclick = async () => {
  const url = $("#url").value.trim();
  if (!url) return $("#url").focus();
  const r = await fetch("/api/download", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({url, format: fmt})});
  const j = await r.json();
  if (!r.ok) return hint(j.error, true);
  $("#url").value = ""; hint("Download started"); poll();
};

async function poll() {
  const s = await (await fetch("/api/state")).json();
  $("#jobs").innerHTML = s.jobs.map(j => `<div class="card"><div class="info">
    <div class="t">${esc(j.title)}</div>
    ${j.status === "error"
      ? `<div class="s err">${esc(j.error)}</div>`
      : `<div class="s">${esc(j.platform || "Link")} &bull; ${j.progress || j.speed ? j.progress + "%" + (j.speed ? " &bull; " + (j.speed / 1e6).toFixed(1) + " MB/s" : "") : "Getting video info..."}</div><div class="bar"><b style="width:${j.progress}%"></b></div>`}
    </div>${j.status === "error" ? `<div class="act"><button data-dismiss="${j.id}" aria-label="Dismiss">&#10005;</button></div>` : ""}</div>`).join("");

  const sig = JSON.stringify(s.files);
  if (sig !== last) {
    last = sig;
    $("#files").innerHTML = s.files.length ? s.files.map(f => {
      const u = "/files/" + encodeURIComponent(f.name);
      const title = f.name.replace(/ \[[^\]]+\](\.\w+)$/, "$1");
      return `<div class="card">
        ${f.audio ? `<div class="thumb">&#9835;</div>` : `<img class="thumb" src="/thumb/${encodeURIComponent(f.name)}" loading="lazy" alt="" onerror="this.style.visibility='hidden'">`}
        <div class="info"><div class="t">${esc(title)}</div><div class="s">${size(f.size)} &bull; Completed</div></div>
        <div class="act">
          <button class="play" data-play="${esc(f.name)}" data-audio="${f.audio}" aria-label="Play">&#9654;</button>
          <a href="${u}?dl=1" download aria-label="Save">&#11015;</a>
          <button data-del="${esc(f.name)}" aria-label="Delete">&#128465;</button>
        </div></div>`;
    }).join("") : `<p class="empty">Nothing here yet. Paste a link above to save your first video.</p>`;
  }
  clearTimeout(timer);
  if (s.jobs.some(j => j.status === "downloading")) timer = setTimeout(poll, 1000);
}

document.addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.play) { $("#vid").src = "/files/" + encodeURIComponent(b.dataset.play); $("#dlg").showModal(); $("#vid").play(); }
  if (b.dataset.del && confirm("Delete this file?")) { await fetch("/files/" + encodeURIComponent(b.dataset.del), {method: "DELETE"}); last = ""; poll(); }
  if (b.dataset.dismiss) { await fetch("/api/dismiss/" + b.dataset.dismiss, {method: "POST"}); poll(); }
});
$("#close").onclick = () => { $("#vid").pause(); $("#dlg").close(); };
$("#dlg").onclose = () => { const v = $("#vid"); v.pause(); v.removeAttribute("src"); v.load(); };
poll();
</script></body></html>
"""

if __name__ == "__main__":
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8080"))
    print(f"Downly running at http://{host}:{port}\nSaving to: {FOLDER}")
    if not HAS_FFMPEG:
        print("Note: ffmpeg not found. HD merging and MP3 are unavailable until it is installed.")
    app.run(host=host, port=port, threaded=True)
