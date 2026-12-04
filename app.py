"""Flask 演练页后端：提供页面、样例数据、/api/simulate 仿真与 /api/match
抓包时差/漏采配对核对接口。

启动（本地）：
    pip install -r requirements.txt
    python app.py            # http://127.0.0.1:5000

容器：
    docker compose up --build
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from flask import Flask, jsonify, render_template, request

import matchcore
import simcore

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_PATH = BASE_DIR / "sample_data.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = Flask(__name__)


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "engine": "simcore", "header_bytes": simcore.HEADER_BYTES})


@app.get("/api/sample")
def get_sample():
    try:
        data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - 部署自检
        app.logger.exception("读取样例数据失败")
        return jsonify({"error": f"样例数据文件损坏：{exc}"}), 500
    return jsonify(data)


@app.post("/api/simulate")
def simulate():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "请求体必须是 JSON 对象（Content-Type: application/json）"}), 400
    try:
        result = simcore.run_payload(payload)
    except simcore.SimError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 - 任何意外都以可读错误返回给页面
        app.logger.exception("仿真执行失败")
        return jsonify({"error": f"仿真引擎内部错误：{exc}"}), 500
    return jsonify(result)


@app.post("/api/match")
def match_offset():
    """抓包记录 × 所选模式送达好帧 的固定时差/漏采配对核对。

    请求体：
      mode            "cut" | "saf"（选本次演练的一种转发模式）
      tolerance_ms    时间容差（ms，≥0；可小数）
      records         按抓到顺序的记录，最多 80 条：[{t_ms, length}, ...]
      sim_payload     可选：与 /api/simulate 相同的演练输入，后端重跑该模式取
                      精确 Fraction 发完时刻（网页使用此方式）
      frames          可选：直接给候选出口帧 [{fid, length, tx_end_ms, status?}]
                      （脚本/测试使用；带 status 的非 delivered 行会被剔除）
      offset_ms       可选：指定要查看逐条配对的时差（点选某个区间代表值）
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "请求体必须是 JSON 对象（Content-Type: application/json）"}), 400

    mode = str(payload.get("mode", simcore.MODE_CUT)).strip()
    if mode not in (simcore.MODE_CUT, simcore.MODE_SAF):
        return jsonify({"error": f"mode 必须是 {simcore.MODE_CUT}（边收边发）或 {simcore.MODE_SAF}（收齐再发）"}), 400
    mode_label = simcore.MODE_LABELS[mode]

    try:
        eps = matchcore.parse_tolerance(payload.get("tolerance_ms", payload.get("tolerance")))
        records = matchcore.parse_records(payload.get("records"))

        sim_payload = payload.get("sim_payload")
        raw_frames = payload.get("frames")
        if isinstance(sim_payload, dict):
            cfg, specs = simcore.parse_payload(sim_payload)
            sim = simcore.simulate(specs, cfg, mode)
            candidates = matchcore.candidates_from_sim_frames(sim["frames"])
        elif isinstance(raw_frames, list):
            candidates = matchcore.candidates_from_frames(raw_frames)
        else:
            return jsonify({
                "error": "必须提供 sim_payload（本次演练输入）或 frames（候选出口帧数组）之一"
            }), 400

        chosen_delta = None
        if payload.get("offset_ms") is not None:
            chosen_delta = matchcore.parse_ms(payload.get("offset_ms"), "指定时差")

        component_index = payload.get("component_index")
        if component_index is not None:
            try:
                component_index = int(component_index)
            except (TypeError, ValueError):
                return jsonify({"error": "component_index 必须是整数序号"}), 400

        report = matchcore.analyze(
            records, candidates, eps,
            chosen_delta=chosen_delta,
            chosen_component_index=component_index,
        )
    except (matchcore.MatchError, simcore.SimError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("时差配对核对失败")
        return jsonify({"error": f"时差核对引擎内部错误：{exc}"}), 500

    result = matchcore.serialize_report(
        report, mode=mode, mode_label=mode_label,
        tolerance_raw=payload.get("tolerance_ms", payload.get("tolerance")),
    )
    return jsonify(result)


if __name__ == "__main__":
    # 容器内默认用 gunicorn（见 Dockerfile / compose）；直接 python app.py 便于本地调试
    app.run(host="0.0.0.0", port=5000, debug=False)
