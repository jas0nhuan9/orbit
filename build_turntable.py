#!/usr/bin/env python3
"""
360° 角色互動檢視器 — 多影片自動轉換、AI 去背與 DA3 多視角深度／法線生成腳本
用法：
  ./.venv/bin/python build_turntable.py                         # 掃描資料夾內所有新影片並自動去背（預設不跑深度，維持極速）
  ./.venv/bin/python build_turntable.py --force                 # 強制重新轉換所有影片
  ./.venv/bin/python build_turntable.py --no-rembg              # 跳過 AI 去背（極速模式）
  ./.venv/bin/python build_turntable.py --frames 72             # 自訂抽幀數（預設 80）
  ./.venv/bin/python build_turntable.py --with-depth            # 啟用 Depth Anything 3 輸出真實 depthFrames 與 normalFrames
  ./.venv/bin/python build_turntable.py --with-depth --only ae8d9b10  # 單支影片深度／法線測試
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

# Depth Anything 3 (DA3) 主系列模型（支援 Multi-View Cross-View Attention；排除 Mono / Metric 變體）
DA3_MAIN_MODELS = {
    "da3-small": "depth-anything/DA3-SMALL",
    "da3-base": "depth-anything/DA3-BASE",
    "da3-large": "depth-anything/DA3-LARGE-1.1",
    "da3-giant": "depth-anything/DA3-GIANT-1.1",
}


def reverse_turntable_frames(arr: list | None) -> list | None:
    """保留第 0 幀為正面起點，將第 1..N-1 幀反序以正規化環繞方向。"""
    if not arr or len(arr) <= 1:
        return arr
    return [arr[0]] + arr[1:][::-1]


def detect_torch_device() -> str:
    """自動偵測推論裝置（優先順序：CUDA → Apple Silicon MPS → CPU）。"""
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def resolve_da3_model_id(model_name: str) -> str:
    """驗證並解析 DA3 主系列模型 ID，明確拒絕 Mono / Metric 變體。"""
    raw = (model_name or "").strip()
    key = raw.lower()
    if "mono" in key or "metric" in key:
        raise ValueError(
            f"不支援 DA3 Mono/Metric 變體（{raw}）；請使用支援 Multi-View Cross-View Attention 的主系列模型："
            f"{', '.join(DA3_MAIN_MODELS.keys())}"
        )
    if key in DA3_MAIN_MODELS:
        return DA3_MAIN_MODELS[key]
    if "/" in raw and "da3" in key:
        return raw
    raise ValueError(
        f"未知的 DA3 模型名稱：{raw}。支援的主系列模型：{', '.join(DA3_MAIN_MODELS.keys())}"
    )


def load_da3_model(model_name: str):
    """延遲載入 Depth Anything 3 主系列模型與自動偵測的運算裝置。"""
    import types
    model_id = resolve_da3_model_id(model_name)
    device = detect_torch_device()
    import torch

    # 相容新版 PyTorch（移除 torch.jit.script 時仍可載入 DA3 utils.geometry）
    if not hasattr(torch.jit, "script"):
        torch.jit.script = lambda fn=None, *a, **kw: fn if fn is not None else (lambda f: f)

    # 略過僅供 3D 匯出／軌跡對齊使用、推論不會呼叫的可選相依（moviepy / evo / open3d / pycolmap）
    if "depth_anything_3.utils.export" not in sys.modules:
        export_stub = types.ModuleType("depth_anything_3.utils.export")
        export_stub.export = lambda *a, **kw: None
        sys.modules["depth_anything_3.utils.export"] = export_stub
    if "depth_anything_3.utils.pose_align" not in sys.modules:
        pose_stub = types.ModuleType("depth_anything_3.utils.pose_align")
        pose_stub.align_poses_umeyama = lambda *a, **kw: None
        sys.modules["depth_anything_3.utils.pose_align"] = pose_stub

    try:
        from depth_anything_3.api import DepthAnything3
    except ImportError as exc:
        raise RuntimeError(
            f"無法載入 depth_anything_3（{exc}），請確認 .venv 已安裝 PyTorch 與 Depth Anything 3 相依套件。"
        ) from exc

    print(f"  載入深度模型：{model_id}（裝置：{device}）...", flush=True)
    model = DepthAnything3.from_pretrained(model_id).to(device=device)
    if hasattr(model, "eval"):
        model.eval()
    return model, device, model_id


def _resize_float_map(arr_2d, target_w: int, target_h: int):
    import numpy as np
    if arr_2d.shape[1] == target_w and arr_2d.shape[0] == target_h:
        return arr_2d.astype(np.float32, copy=False)
    pil_f = Image.fromarray(arr_2d.astype(np.float32), mode="F")
    resized = pil_f.resize((target_w, target_h), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.float32)


def _align_window_inv_depth(win_inv, ref_inv, ref_weight, fg_masks=None):
    """利用重疊影格的前景中位數與四分位距（IQR）將新視窗逆深度對齊既有視窗尺度。"""
    import numpy as np
    overlap_mask = ref_weight > 1e-4
    if fg_masks is not None:
        valid = overlap_mask & (fg_masks > 0.5)
        if int(valid.sum()) < 64:
            valid = overlap_mask
    else:
        valid = overlap_mask

    if int(valid.sum()) < 32:
        return win_inv

    src = win_inv[valid]
    dst = ref_inv[valid]
    src_med = float(np.median(src))
    dst_med = float(np.median(dst))
    src_iqr = float(np.percentile(src, 75) - np.percentile(src, 25))
    dst_iqr = float(np.percentile(dst, 75) - np.percentile(dst, 25))
    if src_iqr > 1e-6 and dst_iqr > 1e-6:
        scale = float(np.clip(dst_iqr / src_iqr, 0.25, 4.0))
    else:
        scale = 1.0
    return (win_inv - src_med) * scale + dst_med


def infer_multiview_depth_da3(
    model,
    frame_paths: list[str],
    alpha_masks_scaled,
    target_w: int,
    target_h: int,
    window_size: int = 12,
    overlap: int = 4,
):
    """以環形滑動視窗呼叫 DA3 Multi-View 推論，並跨視窗對齊融合以降低閃爍。"""
    import numpy as np
    import torch

    n_frames = len(frame_paths)
    if n_frames == 0:
        raise ValueError("frame_paths 不可為空")

    if n_frames <= window_size:
        with torch.inference_mode():
            pred = model.inference(frame_paths)
        raw = np.asarray(pred.depth, dtype=np.float32)
        inv_depths = np.empty((n_frames, target_h, target_w), dtype=np.float32)
        for i in range(n_frames):
            d = np.maximum(raw[i], 1e-4)
            inv_depths[i] = _resize_float_map(1.0 / d, target_w, target_h)
        return inv_depths

    step = max(1, window_size - overlap)
    starts = list(range(0, n_frames, step))
    accum = np.zeros((n_frames, target_h, target_w), dtype=np.float32)
    wsum = np.zeros((n_frames, 1, 1), dtype=np.float32)

    # Raised-cosine 權重讓重疊區平滑過渡
    win_weights = 0.5 - 0.5 * np.cos(2.0 * np.pi * (np.arange(window_size, dtype=np.float32) + 0.5) / window_size)
    win_weights = np.maximum(win_weights, 0.05)

    for w_idx, start in enumerate(starts):
        indices = [(start + k) % n_frames for k in range(window_size)]
        batch_paths = [frame_paths[i] for i in indices]
        with torch.inference_mode():
            pred = model.inference(batch_paths)
        raw = np.asarray(pred.depth, dtype=np.float32)

        win_inv = np.empty((window_size, target_h, target_w), dtype=np.float32)
        for k in range(window_size):
            d = np.maximum(raw[k], 1e-4)
            win_inv[k] = _resize_float_map(1.0 / d, target_w, target_h)

        if w_idx > 0:
            ref_w = np.broadcast_to(wsum[indices], win_inv.shape)
            ref_inv = np.divide(
                accum[indices],
                np.maximum(ref_w, 1e-6),
                out=np.zeros_like(win_inv),
                where=ref_w > 1e-6,
            )
            fg_sub = alpha_masks_scaled[indices] if alpha_masks_scaled is not None else None
            win_inv = _align_window_inv_depth(win_inv, ref_inv, ref_w, fg_masks=fg_sub)

        for k, frame_i in enumerate(indices):
            wt = float(win_weights[k])
            accum[frame_i] += win_inv[k] * wt
            wsum[frame_i, 0, 0] += wt

        print(f"  DA3 多視角深度視窗：{w_idx + 1}/{len(starts)}", flush=True)

    return accum / np.maximum(wsum, 1e-6)


def _pad_foreground_depth(depth_2d, fg_mask_2d):
    """以最近前景像素外擴填補背景（nearest-pixel padding），避免濾波與 Sobel 吃到背景 0 斷崖。"""
    from scipy.ndimage import distance_transform_edt
    if not fg_mask_2d.any() or fg_mask_2d.all():
        return depth_2d
    _, nearest_idx = distance_transform_edt(~fg_mask_2d, return_indices=True)
    return depth_2d[nearest_idx[0], nearest_idx[1]]


def postprocess_depth_and_normals(
    inv_depths,
    alpha_masks_scaled,
    depth_quality: int = 75,
    normal_strength: float = 3.2,
    fg_floor: float = 0.22,
) -> tuple[list[str], list[str]]:
    """
    將 DA3 多視角逆深度後處理為：
      1. 全域前景（alpha > 0.5）p2–p98 正規化至 [fg_floor, 1.0]，確保前景暗部與背景 0 有明確區隔
      2. 先做最近前景像素外擴（nearest-pixel padding），再做輕量 360° 環形時間平滑 [0.1, 0.8, 0.1]
      3. 於外擴後的平滑深度上執行保邊雙邊濾波（bilateralFilter）與 Sobel 切線空間法線計算，消除輪廓青／粉紅粗邊
      4. 最後才依 alphaFrames 將背景強制歸零（深度 0、法線 (128,128,255)）並編碼 JPEG Data URL
    """
    import numpy as np
    from scipy.ndimage import convolve1d, gaussian_filter, sobel
    try:
        import cv2
    except ImportError:
        cv2 = None

    inv_depths = np.asarray(inv_depths, dtype=np.float32)
    n_frames = inv_depths.shape[0]

    if alpha_masks_scaled is not None:
        alpha = np.clip(np.asarray(alpha_masks_scaled, dtype=np.float32), 0.0, 1.0)
        fg_vals = inv_depths[alpha > 0.5]
    else:
        alpha = None
        fg_vals = inv_depths.reshape(-1)

    if fg_vals.size < 16:
        fg_vals = inv_depths.reshape(-1)

    p_lo = float(np.percentile(fg_vals, 2.0))
    p_hi = float(np.percentile(fg_vals, 98.0))
    span = max(p_hi - p_lo, 1e-6)

    # 1. 前景映射到 [fg_floor, 1.0]（預設 0.22–1.0），避免下半身與前景邊緣貼黑
    depth_norm = np.clip((inv_depths - p_lo) / span, 0.0, 1.0) * (1.0 - fg_floor) + fg_floor

    # 2. 在任何時間／空間濾波與 Sobel 之前，先對每幀前景做最近像素外擴（避免吃到背景 0）
    if alpha is not None:
        depth_padded = np.empty_like(depth_norm)
        for i in range(n_frames):
            depth_padded[i] = _pad_foreground_depth(depth_norm[i], alpha[i] >= 0.35)
    else:
        depth_padded = depth_norm

    # 3. 調弱 360° 環形接縫時間平滑權重 [0.1, 0.8, 0.1]，保留旋轉中的五官與衣褶清晰度
    if n_frames >= 3:
        kernel = np.array([0.1, 0.8, 0.1], dtype=np.float32)
        depth_temporal = convolve1d(depth_padded, weights=kernel, axis=0, mode="wrap")
    else:
        depth_temporal = depth_padded
    depth_temporal = np.clip(depth_temporal, 0.0, 1.0)

    depth_b64: list[str] = []
    normal_b64: list[str] = []
    neutral_rgb = np.array([128.0, 128.0, 255.0], dtype=np.float32)

    for i in range(n_frames):
        d_padded_i = depth_temporal[i].astype(np.float32, copy=False)

        # 4. 在外擴深度上執行保邊雙邊濾波（保留鼻樑、下巴、衣領與袖褶中頻細節，壓低細碎雜訊）
        if cv2 is not None:
            d_filtered = cv2.bilateralFilter(d_padded_i, d=5, sigmaColor=0.045, sigmaSpace=1.5)
        else:
            d_filtered = gaussian_filter(d_padded_i, sigma=0.45, mode="nearest")
        d_filtered = np.clip(d_filtered, 0.0, 1.0)

        # 5. Sobel 梯度計算法線（於外擴平滑深度上計算，輪廓外側無斷崖 → 消除青／粉紅粗邊）
        gx = sobel(d_filtered, axis=1, mode="nearest")
        gy = sobel(d_filtered, axis=0, mode="nearest")
        nx = -gx * normal_strength
        ny = gy * normal_strength
        nz = np.ones_like(d_filtered, dtype=np.float32)
        inv_len = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz + 1e-8)
        nx *= inv_len
        ny *= inv_len
        nz *= inv_len

        norm_rgb = np.empty((d_filtered.shape[0], d_filtered.shape[1], 3), dtype=np.float32)
        norm_rgb[..., 0] = (nx * 0.5 + 0.5) * 255.0
        norm_rgb[..., 1] = (ny * 0.5 + 0.5) * 255.0
        norm_rgb[..., 2] = (nz * 0.5 + 0.5) * 255.0

        # 6. 最後才依 alphaFrames 遮罩將背景歸零（深度 0、法線中性 (128,128,255)）
        if alpha is not None:
            a_i = alpha[i]
            d_masked = d_filtered * a_i
            d_masked[a_i < 0.05] = 0.0
            a_3 = a_i[..., None]
            norm_rgb = norm_rgb * a_3 + neutral_rgb * (1.0 - a_3)
            norm_rgb[a_i < 0.05] = neutral_rgb
        else:
            d_masked = d_filtered

        d_u8 = np.clip(np.rint(d_masked * 255.0), 0, 255).astype(np.uint8)
        if alpha is not None:
            d_u8[alpha[i] < 0.05] = 0
        buf_d = io.BytesIO()
        Image.fromarray(d_u8, mode="L").save(buf_d, format="JPEG", quality=depth_quality, optimize=True)
        depth_b64.append("data:image/jpeg;base64," + base64.b64encode(buf_d.getvalue()).decode("ascii"))

        n_u8 = np.clip(np.rint(norm_rgb), 0, 255).astype(np.uint8)
        buf_n = io.BytesIO()
        Image.fromarray(n_u8, mode="RGB").save(
            buf_n, format="JPEG", quality=depth_quality, subsampling=0, optimize=True
        )
        normal_b64.append("data:image/jpeg;base64," + base64.b64encode(buf_n.getvalue()).decode("ascii"))

    return depth_b64, normal_b64


def slugify(filename: str) -> str:
    stem = os.path.splitext(filename)[0]
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_").lower()
    short_hash = hashlib.md5(filename.encode("utf-8")).hexdigest()[:6]
    if len(safe) > 36:
        safe = safe[:36].rstrip("_")
    return f"{safe}_{short_hash}" if safe else f"video_{short_hash}"


def friendly_name(filename: str, index: int) -> str:
    stem = os.path.splitext(filename)[0]
    # 優先擷取 UUID 前 8 碼（如 grok-video-<uuid>）或檔名尾端 6–8 碼短雜湊
    m_uuid = re.search(r"([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", stem, re.IGNORECASE)
    if m_uuid:
        return f"角色 {index + 1} ({m_uuid.group(1)})"
    m_tail = re.search(r"([0-9a-f]{6,8})(?:_1080p)?$", stem, re.IGNORECASE)
    if m_tail and len(stem) > 24:
        return f"角色 {index + 1} ({m_tail.group(1)})"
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


def _write_js_array_field(out, field_name: str, items: list | None, trailing_comma: bool):
    comma_end = "," if trailing_comma else ""
    if items:
        out.write(f"  {field_name}: [\n")
        last_idx = len(items) - 1
        for i, uri in enumerate(items):
            comma = "," if i < last_idx else ""
            out.write(f'    "{uri}"{comma}\n')
        out.write(f"  ]{comma_end}\n")
    else:
        out.write(f"  {field_name}: null{comma_end}\n")


def write_asset_js(
    asset_path: str,
    item_id: str,
    meta: dict,
    color_b64: list,
    alpha_b64: list | None,
    depth_b64: list | None = None,
    normal_b64: list | None = None,
):
    with open(asset_path, "w", encoding="utf-8") as out:
        out.write("// Auto-generated turntable asset bundle\n")
        out.write("window.TURNTABLE_CACHE = window.TURNTABLE_CACHE || {};\n")
        out.write(f"window.TURNTABLE_CACHE[{json.dumps(item_id)}] = {{\n")
        out.write(f"  meta: {json.dumps(meta, ensure_ascii=False)},\n")
        _write_js_array_field(out, "frames", color_b64, trailing_comma=True)
        _write_js_array_field(out, "alphaFrames", alpha_b64, trailing_comma=True)
        _write_js_array_field(out, "depthFrames", depth_b64, trailing_comma=True)
        _write_js_array_field(out, "normalFrames", normal_b64, trailing_comma=False)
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


def read_existing_frames_and_alpha(asset_path: str) -> tuple[list[str] | None, list[str] | None]:
    """從既有 assets/<id>.js 讀取已去背的 frames 與 alphaFrames，供 --with-depth 重用、免重跑去背。"""
    if not os.path.exists(asset_path):
        return None, None
    with open(asset_path, "r", encoding="utf-8") as f:
        text = f.read()

    m_frames = re.search(r"frames:\s*(\[[\s\S]*?\]),\s*\n\s*alphaFrames:", text)
    if not m_frames:
        return None, None
    try:
        frames = json.loads(m_frames.group(1))
    except Exception:
        return None, None

    m_alpha = re.search(r"alphaFrames:\s*(null|\[[\s\S]*?\]),\s*\n\s*depthFrames:", text)
    alpha_frames = None
    if m_alpha and m_alpha.group(1) != "null":
        try:
            alpha_frames = json.loads(m_alpha.group(1))
        except Exception:
            return None, None
    return frames, alpha_frames


def _is_cache_valid(existing: dict | None, vname: str, v_size: int, args, depth_model_id: str | None) -> bool:
    if not existing:
        return False
    if (
        existing.get("source") != vname
        or existing.get("sourceSize") != v_size
        or existing.get("frameCount") != args.frames
        or existing.get("hasAlpha") != (not args.no_rembg)
        or not existing.get("thumb")
    ):
        return False
    if args.with_depth:
        if not existing.get("hasDepth") or not existing.get("hasNormal"):
            return False
        if existing.get("depthModel") != depth_model_id:
            return False
        if abs(float(existing.get("depthScale", -1.0)) - args.depth_scale) > 1e-4:
            return False
        if int(existing.get("depthQuality", -1)) != args.depth_quality:
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description="批次轉換專案資料夾內的環繞影片為 360° 檢視器素材")
    parser.add_argument("--frames", type=int, default=80, help="每支影片抽取幀數（預設 80）")
    parser.add_argument("--max-edge", type=int, default=1080, help="長邊最大解析度（預設 1080）")
    parser.add_argument("--model", type=str, default="birefnet-general-lite", help="rembg 去背模型名稱")
    parser.add_argument("--no-rembg", action="store_true", help="跳過 AI 去背")
    parser.add_argument("--force", action="store_true", help="強制重新處理已存在的素材")
    parser.add_argument("--with-depth", action="store_true", help="啟用 DA3 多視角深度與切線空間法線輸出（預設 False）")
    parser.add_argument(
        "--depth-model",
        type=str,
        default="da3-small",
        help="Depth Anything 3 主系列模型（預設 da3-small；支援 da3-small / da3-base / da3-large / da3-giant）",
    )
    parser.add_argument("--depth-scale", type=float, default=0.75, help="深度與法線輸出縮放比例（預設 0.75）")
    parser.add_argument("--depth-quality", type=int, default=75, help="深度與法線 JPEG 品質（預設 75）")
    parser.add_argument("--only", type=str, default=None, help="僅處理檔名或 ID 包含指定關鍵字的影片（方便單支測試）")
    args = parser.parse_args()

    if not (0.0 < args.depth_scale <= 1.0):
        parser.error("--depth-scale 必須介於 (0.0, 1.0] 之間")
    if not (1 <= args.depth_quality <= 100):
        parser.error("--depth-quality 必須介於 1 到 100 之間")

    depth_model_id = resolve_da3_model_id(args.depth_model) if args.with_depth else None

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

    only_kw = args.only.strip().lower() if args.only else None
    if only_kw:
        matched = [v for v in videos if only_kw in v.lower() or only_kw in slugify(v).lower()]
        if not matched:
            print(f"找不到符合 --only '{args.only}' 的影片。可用影片：{', '.join(videos)}")
            sys.exit(1)
        print(f"--only '{args.only}' 命中 {len(matched)}/{len(videos)} 支影片：{', '.join(matched)}", flush=True)
    else:
        print(f"找到 {len(videos)} 支影片：{', '.join(videos)}", flush=True)

    rembg_session = None
    rembg_remove = None
    da3_model = None

    library = []

    for idx, vname in enumerate(videos):
        vpath = os.path.join(scan_dir, vname)
        item_id = slugify(vname)
        asset_rel = f"./assets/{item_id}.js"
        asset_abs = os.path.join(assets_dir, f"{item_id}.js")
        v_mtime = int(os.path.getmtime(vpath))
        v_size = os.path.getsize(vpath)

        prev_meta = read_existing_meta(asset_abs)
        is_target = (not only_kw) or (only_kw in vname.lower()) or (only_kw in item_id.lower())

        if not is_target:
            if prev_meta and prev_meta.get("thumb"):
                library.append({
                    "id": item_id,
                    "name": friendly_name(vname, idx),
                    "source": vname,
                    "file": asset_rel,
                    "width": prev_meta["width"],
                    "height": prev_meta["height"],
                    "frameCount": prev_meta["frameCount"],
                    "hasAlpha": prev_meta["hasAlpha"],
                    "hasDepth": bool(prev_meta.get("hasDepth", False)),
                    "hasNormal": bool(prev_meta.get("hasNormal", False)),
                    "thumb": prev_meta["thumb"]
                })
            continue

        existing = None if args.force else prev_meta
        if _is_cache_valid(existing, vname, v_size, args, depth_model_id):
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
                "hasDepth": bool(existing.get("hasDepth", False)),
                "hasNormal": bool(existing.get("hasNormal", False)),
                "thumb": existing["thumb"]
            })
            continue

        should_reverse = bool(prev_meta and prev_meta.get("reversed"))
        can_reuse_color_alpha = (
            not args.force
            and args.with_depth
            and prev_meta is not None
            and prev_meta.get("source") == vname
            and prev_meta.get("sourceSize") == v_size
            and prev_meta.get("frameCount") == args.frames
            and prev_meta.get("hasAlpha") == (not args.no_rembg)
            and bool(prev_meta.get("thumb"))
        )

        # 若啟用深度推論，先載入 DA3 模型（fail-fast，避免耗時去背後才報錯）
        if args.with_depth and da3_model is None:
            da3_model, _, depth_model_id = load_da3_model(args.depth_model)

        print(
            f"[{idx + 1}/{len(videos)}] 開始處理：{vname}"
            + ("（重用既有去背，僅補算深度／法線）" if can_reuse_color_alpha else ("（保留反序正規化）" if should_reverse else "")),
            flush=True,
        )
        t0 = time.time()
        tmp_dir = tempfile.mkdtemp(prefix="orbit_build_")
        try:
            color_b64 = None
            alpha_b64 = None
            alpha_pil_list = None
            frame_paths = []
            first_color_bytes = None
            first_alpha_bytes = None
            width, height = 0, 0
            already_normalized = False
            thumb_uri = None

            if can_reuse_color_alpha:
                cached_frames, cached_alpha = read_existing_frames_and_alpha(asset_abs)
                if (
                    cached_frames
                    and len(cached_frames) == args.frames
                    and (args.no_rembg or (cached_alpha and len(cached_alpha) == args.frames))
                ):
                    color_b64 = cached_frames
                    alpha_b64 = cached_alpha if not args.no_rembg else None
                    alpha_pil_list = [] if not args.no_rembg else None
                    for f_idx, uri in enumerate(color_b64):
                        raw = base64.b64decode(uri.split(",", 1)[1])
                        fp = os.path.join(tmp_dir, f"cached_{f_idx:03d}.jpg")
                        with open(fp, "wb") as f_out:
                            f_out.write(raw)
                        frame_paths.append(fp)
                        if f_idx == 0:
                            width, height = Image.open(io.BytesIO(raw)).size
                    if alpha_pil_list is not None:
                        for uri in alpha_b64:
                            m_raw = base64.b64decode(uri.split(",", 1)[1])
                            alpha_pil_list.append(Image.open(io.BytesIO(m_raw)).convert("L"))
                    thumb_uri = prev_meta["thumb"]
                    already_normalized = True
                    print(f"  已重用既有 {len(color_b64)} 幀彩色與去背遮罩（略過 rembg，耗時 {time.time() - t0:.1f}s）", flush=True)

            if not already_normalized:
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
                alpha_pil_list = [] if (args.with_depth and not args.no_rembg) else None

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
                        if alpha_pil_list is not None:
                            alpha_pil_list.append(mask)
                        buf = io.BytesIO()
                        mask.save(buf, format="JPEG", quality=90, optimize=True)
                        mask_bytes = buf.getvalue()
                        if f_idx == 0:
                            first_alpha_bytes = mask_bytes
                        alpha_b64.append("data:image/jpeg;base64," + base64.b64encode(mask_bytes).decode("ascii"))

                    if (f_idx + 1) % 10 == 0 or (f_idx + 1) == len(frame_paths):
                        print(f"  進度：{f_idx + 1}/{len(frame_paths)} ({time.time() - t0:.1f}s)", flush=True)

                thumb_uri = make_thumb_data_url(first_color_bytes, first_alpha_bytes)

            depth_b64 = None
            normal_b64 = None
            depth_w = None
            depth_h = None
            if args.with_depth:
                import numpy as np
                depth_w = max(16, (int(round(width * args.depth_scale)) // 2) * 2)
                depth_h = max(16, (int(round(height * args.depth_scale)) // 2) * 2)
                alpha_masks_scaled = None
                if alpha_pil_list is not None:
                    alpha_masks_scaled = np.stack([
                        np.asarray(m.resize((depth_w, depth_h), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
                        for m in alpha_pil_list
                    ], axis=0)

                print(f"  開始 DA3 多視角深度推論（輸出 {depth_w}×{depth_h}，JPEG Q={args.depth_quality}）...", flush=True)
                inv_depths = infer_multiview_depth_da3(
                    da3_model,
                    frame_paths,
                    alpha_masks_scaled,
                    target_w=depth_w,
                    target_h=depth_h,
                )
                depth_b64, normal_b64 = postprocess_depth_and_normals(
                    inv_depths,
                    alpha_masks_scaled,
                    depth_quality=args.depth_quality,
                )

            # 同步套用環繞方向反序正規化（若重用已正規化快取則維持原序不重複反轉）
            if should_reverse and not already_normalized:
                color_b64 = reverse_turntable_frames(color_b64)
                alpha_b64 = reverse_turntable_frames(alpha_b64)
                depth_b64 = reverse_turntable_frames(depth_b64)
                normal_b64 = reverse_turntable_frames(normal_b64)
            meta = {
                "id": item_id,
                "source": vname,
                "sourceSize": v_size,
                "sourceMtime": v_mtime,
                "width": width,
                "height": height,
                "frameCount": len(color_b64),
                "hasAlpha": not args.no_rembg,
                "hasDepth": bool(depth_b64),
                "hasNormal": bool(normal_b64),
                "thumb": thumb_uri,
            }
            if should_reverse:
                meta["reversed"] = True
            if depth_b64:
                meta["depthModel"] = depth_model_id
                meta["depthScale"] = args.depth_scale
                meta["depthQuality"] = args.depth_quality
                meta["depthWidth"] = depth_w
                meta["depthHeight"] = depth_h

            write_asset_js(asset_abs, item_id, meta, color_b64, alpha_b64, depth_b64, normal_b64)
            size_mb = os.path.getsize(asset_abs) / (1024 * 1024)
            depth_note = f"，含深度／法線 {depth_w}×{depth_h}" if depth_b64 else ""
            print(f"  完成！輸出 {asset_rel}（{len(color_b64)} 幀 {width}×{height}{depth_note}，{size_mb:.2f} MB，耗時 {time.time() - t0:.1f}s）", flush=True)

            library.append({
                "id": item_id,
                "name": friendly_name(vname, idx),
                "source": vname,
                "file": asset_rel,
                "width": width,
                "height": height,
                "frameCount": len(color_b64),
                "hasAlpha": not args.no_rembg,
                "hasDepth": bool(depth_b64),
                "hasNormal": bool(normal_b64),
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
