#!/usr/bin/env python3
"""
360° 角色互動檢視器 — 多影片自動轉換與 AI 去背腳本
用法：
  ./.venv/bin/python build_turntable.py              # 掃描資料夾內所有新影片並自動去背（已轉換的會自動跳過）
  ./.venv/bin/python build_turntable.py --force      # 強制重新轉換所有影片
  ./.venv/bin/python build_turntable.py --no-rembg   # 跳過 AI 去背（極速模式）
  ./.venv/bin/python build_turntable.py --frames 72  # 自訂抽幀數（預設 80）
"""

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from PIL import Image

VIDEO_EXTS = (".mp4", ".mov", ".webm", ".m4v")
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"


def slugify(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_").lower()
    short_hash = hashlib.md5(filename.encode("utf-8")).hexdigest()[:6]
    if len(safe) > 36:
        safe = safe[:36].rstrip("_")
    return f"{safe}_{short_hash}" if safe else f"video_{short_hash}"


def friendly_name(filename: str, index: int) -> str:
    stem = os.path.splitext(filename)[0]
    # Try to extract a short meaningful tag if filename is long
    m = re.search(r"([0-9a-f]{6,8})(?:_1080p)?$", stem, re.IGNORECASE)
    if m and len(stem) > 24:
        return f"角色 {index + 1} ({m.group(1)})"
    return stem[:20] + ("…" if len(stem) > 20 else "")


def probe_video(path: str):
    out = subprocess.check_output([
        FFPROBE, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,nb_frames,duration",
        "-of", "json",
        path
    ]).decode("utf-8")
    stream = json.loads(out)["streams"][0]
    w = int(stream.get("width", 720))
    h = int(stream.get("height", 1280))
    nb = stream.get("nb_frames")
    nb_frames = int(nb) if nb and str(nb).isdigit() else None
    dur = float(stream.get("duration", 10.0))
    return w, h, nb_frames, dur


def make_thumb_data_url(color_jpeg_bytes: bytes, alpha_jpeg_bytes: bytes | None) -> str:
    img = Image.open(io.BytesIO(color_jpeg_bytes)).convert("RGB")
    w, h = img.size
    crop = min(w, h)
    left = (w - crop) // 2
    img_crop = img.crop((left, 0, left + crop, crop)).resize((160, 160), Image.Resampling.LANCZOS)

    if alpha_jpeg_bytes:
        mask = Image.open(io.BytesIO(alpha_jpeg_bytes)).convert("L")
        mask_crop = mask.crop((left, 0, left + crop, crop)).resize((160, 160), Image.Resampling.LANCZOS)
        bg = Image.new("RGB", (160, 160), (22, 26, 32))
        img_crop = Image.composite(img_crop, bg, mask_crop)

    buf = io.BytesIO()
    img_crop.save(buf, format="JPEG", quality=86, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def extract_frames(video_path: str, target_frames: int, max_edge: int, tmp_dir: str):
    w, h, nb_frames, dur = probe_video(video_path)
    if w >= h:
        scale_filter = f"scale='min({max_edge},iw)':-2"
    else:
        scale_filter = f"scale=-2:'min({max_edge},ih)'"

    if nb_frames and nb_frames >= target_frames and nb_frames % target_frames == 0:
        step = nb_frames // target_frames
        vf = f"select='not(mod(n\\,{step}))',{scale_filter}"
        cmd = [FFMPEG, "-y", "-v", "error", "-i", video_path, "-vf", vf, "-fps_mode", "vfr", "-q:v", "4",
               os.path.join(tmp_dir, "frame_%03d.jpg")]
    else:
        fps = target_frames / max(dur, 0.1)
        vf = f"fps={fps:.4f},{scale_filter}"
        cmd = [FFMPEG, "-y", "-v", "error", "-i", video_path, "-vf", vf, "-q:v", "4",
               os.path.join(tmp_dir, "frame_%03d.jpg")]

    subprocess.run(cmd, check=True)
    paths = sorted(glob.glob(os.path.join(tmp_dir, "frame_*.jpg")))
    if len(paths) > target_frames:
        paths = paths[:target_frames]
    return paths


def write_asset_js(asset_path: str, item_id: str, meta: dict, color_b64: list, alpha_b64: list | None):
    with open(asset_path, "w", encoding="utf-8") as out:
        out.write("// Auto-generated turntable asset bundle\n")
        out.write("window.TURNTABLE_CACHE = window.TURNTABLE_CACHE || {};\n")
        out.write(f"window.TURNTABLE_CACHE[{json.dumps(item_id)}] = {{\n")
        out.write(f"  meta: {json.dumps(meta, ensure_ascii=False)},\n")
        out.write("  frames: [\n")
        for i, uri in enumerate(color_b64):
            comma = "," if i < len(color_b64) - 1 else ""
            out.write(f'    "{uri}"{comma}\n')
        out.write("  ],\n")
        if alpha_b64:
            out.write("  alphaFrames: [\n")
            for i, uri in enumerate(alpha_b64):
                comma = "," if i < len(alpha_b64) - 1 else ""
                out.write(f'    "{uri}"{comma}\n')
            out.write("  ],\n")
        else:
            out.write("  alphaFrames: null,\n")
        out.write("  depthFrames: null,\n")
        out.write("  normalFrames: null\n")
        out.write("};\n")


def read_existing_meta(asset_path: str):
    if not os.path.exists(asset_path):
        return None
    with open(asset_path, "r", encoding="utf-8") as f:
        head = f.read(65536)
    m = re.search(r"meta:\s*(\{[^\n]+\}),", head)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser(description="批次轉換專案資料夾內的環繞影片為 360° 檢視器素材")
    parser.add_argument("--frames", type=int, default=80, help="每支影片抽取幀數（預設 80）")
    parser.add_argument("--max-edge", type=int, default=1080, help="長邊最大解析度（預設 1080）")
    parser.add_argument("--model", type=str, default="birefnet-general-lite", help="rembg 去背模型名稱")
    parser.add_argument("--no-rembg", action="store_true", help="跳過 AI 去背")
    parser.add_argument("--force", action="store_true", help="強制重新處理已存在的素材")
    args = parser.parse_args()

    root = os.path.dirname(os.path.abspath(__file__))
    videos_dir = os.path.join(root, "videos")
    scan_dir = videos_dir if os.path.isdir(videos_dir) else root
    assets_dir = os.path.join(root, "assets")
    os.makedirs(assets_dir, exist_ok=True)

    videos = sorted([
        f for f in os.listdir(scan_dir)
        if f.lower().endswith(VIDEO_EXTS)
        and not f.startswith(".")
        and "_depth." not in f.lower()
        and "_normal." not in f.lower()
    ])

    if not videos:
        print(f"資料夾內找不到影片檔（.mp4 / .mov / .webm）：{scan_dir}")
        sys.exit(1)

    print(f"找到 {len(videos)} 支影片：{', '.join(videos)}", flush=True)

    rembg_session = None
    rembg_remove = None

    library = []

    for idx, vname in enumerate(videos):
        vpath = os.path.join(scan_dir, vname)
        item_id = slugify(vname)
        asset_rel = f"./assets/{item_id}.js"
        asset_abs = os.path.join(assets_dir, f"{item_id}.js")
        v_mtime = int(os.path.getmtime(vpath))
        v_size = os.path.getsize(vpath)

        existing = None if args.force else read_existing_meta(asset_abs)
        if (
            existing
            and existing.get("source") == vname
            and existing.get("sourceSize") == v_size
            and existing.get("hasAlpha") == (not args.no_rembg)
            and existing.get("thumb")
        ):
            print(f"[{idx + 1}/{len(videos)}] 已快取，略過：{vname}", flush=True)
            library.append({
                "id": item_id,
                "name": friendly_name(vname, idx),
                "source": vname,
                "file": asset_rel,
                "width": existing["width"],
                "height": existing["height"],
                "frameCount": existing["frameCount"],
                "hasAlpha": existing["hasAlpha"],
                "thumb": existing["thumb"]
            })
            continue

        print(f"[{idx + 1}/{len(videos)}] 開始處理：{vname}", flush=True)
        t0 = time.time()
        tmp_dir = tempfile.mkdtemp(prefix="orbit_build_")
        try:
            frame_paths = extract_frames(vpath, args.frames, args.max_edge, tmp_dir)
            if not frame_paths:
                raise RuntimeError(f"無法從 {vname} 抽取影格")

            if not args.no_rembg and rembg_session is None:
                from rembg import remove, new_session
                print(f"  載入去背模型：{args.model} ...", flush=True)
                rembg_session = new_session(args.model)
                rembg_remove = remove

            color_b64 = []
            alpha_b64 = [] if not args.no_rembg else None
            first_color_bytes = None
            first_alpha_bytes = None
            width, height = 0, 0

            for f_idx, fp in enumerate(frame_paths):
                with open(fp, "rb") as f:
                    raw = f.read()
                if f_idx == 0:
                    first_color_bytes = raw
                color_b64.append("data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"))

                img = Image.open(io.BytesIO(raw)).convert("RGB")
                if f_idx == 0:
                    width, height = img.size

                if not args.no_rembg:
                    mask = rembg_remove(img, session=rembg_session, only_mask=True).convert("L")
                    buf = io.BytesIO()
                    mask.save(buf, format="JPEG", quality=90, optimize=True)
                    mask_bytes = buf.getvalue()
                    if f_idx == 0:
                        first_alpha_bytes = mask_bytes
                    alpha_b64.append("data:image/jpeg;base64," + base64.b64encode(mask_bytes).decode("ascii"))

                if (f_idx + 1) % 10 == 0 or (f_idx + 1) == len(frame_paths):
                    print(f"  進度：{f_idx + 1}/{len(frame_paths)} ({time.time() - t0:.1f}s)", flush=True)

            thumb_uri = make_thumb_data_url(first_color_bytes, first_alpha_bytes)
            meta = {
                "id": item_id,
                "source": vname,
                "sourceSize": v_size,
                "sourceMtime": v_mtime,
                "width": width,
                "height": height,
                "frameCount": len(color_b64),
                "hasAlpha": not args.no_rembg,
                "hasDepth": False,
                "hasNormal": False,
                "thumb": thumb_uri
            }
            write_asset_js(asset_abs, item_id, meta, color_b64, alpha_b64)
            size_mb = os.path.getsize(asset_abs) / (1024 * 1024)
            print(f"  完成！輸出 {asset_rel}（{len(color_b64)} 幀 {width}×{height}，{size_mb:.2f} MB，耗時 {time.time() - t0:.1f}s）", flush=True)

            library.append({
                "id": item_id,
                "name": friendly_name(vname, idx),
                "source": vname,
                "file": asset_rel,
                "width": width,
                "height": height,
                "frameCount": len(color_b64),
                "hasAlpha": not args.no_rembg,
                "thumb": thumb_uri
            })
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # Write lightweight manifest assets-data.js
    manifest_path = os.path.join(root, "assets-data.js")
    with open(manifest_path, "w", encoding="utf-8") as out:
        out.write("// Auto-generated multi-video turntable manifest for file:// playback\n")
        out.write("window.TURNTABLE_CACHE = window.TURNTABLE_CACHE || {};\n")
        out.write(f"window.TURNTABLE_LIBRARY = {json.dumps(library, ensure_ascii=False, indent=2)};\n")

    print(f"\n全部完成！已更新 assets-data.js（共 {len(library)} 支角色影片）。", flush=True)


if __name__ == "__main__":
    main()
