"""报告 Markdown 导出（/api/report/{token}/{task_id}?format=md）离线测试。

风格沿用 test_keystore.py / test_scheduler.py：TestClient + 直接往内存
_SESSIONS/_TASKS 塞数据（形状对齐 _run_analysis 的真实写点：reports 7 个固定
key、debate 为 _parse_debate 产出的 [{side,text,round}]）。全程无网络、无 LLM。

覆盖：
- md 导出：200 + text/markdown; charset=utf-8 + ASCII 附件文件名 + 正文各节
- JSON 契约不变：无 format / format=json 时返回体与旧实现逐字段一致
- 409（任务未完成）/ 404（token 不符）语义与 format 无关
- 缺键容错：task 无 reports/debate/decision 时 md 仍能生成
- 文件名消毒：ticker 含非 ASCII/注入字符时 header 仍安全
"""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from webapp import server as server_mod

TOKEN = "tok-report-export-001"
TASK_ID = "abc123def456"


def _mk_task(**over):
    """按 _run_analysis 完成态写点构造任务 dict（reports/debate 形状与真实一致）。"""
    task = {
        "token": TOKEN, "status": "done", "ticker": "600519",
        "created_at": "2026-09-26T10:00:00",
        "decision": {
            "ticker": "600519", "action": "买入", "target_price": 1680.5,
            "confidence": 0.78, "risk_score": 0.32,
            "reasoning": "趋势与基本面共振，量价配合良好。",
            "agreement": 1.0, "suggested_position": "标准仓位（10%-20%）",
        },
        "reports": {
            "market_report": "## 技术面\nMA 呈多头排列，MACD 金叉。",
            "news_report": "近期无重大公告。",
            "fundamentals_report": "",   # 未选中的分析师：真实写点为空串
            "sentiment_report": "情绪得分 0.20，偏中性。",
            "investment_plan": "最终裁决: 买入\n目标价格区间: 1600-1750 元。",
            "trader_investment_plan": "投资建议：分批建仓。",
            "final_trade_decision": "最终交易决策: 买入\n风险提示：注意系统性风险。",
        },
        "debate": {
            "invest": [
                {"side": "Bull", "text": "多头论证：品牌壁垒深厚。", "round": 1},
                {"side": "Bear", "text": "空头论证：批价持续走弱。", "round": 1},
            ],
            "risk": [
                {"side": "Risky", "text": "激进派：机会大于风险。", "round": 1},
                {"side": "Safe", "text": "保守派：建议轻仓止损。", "round": 1},
                {"side": "Neutral", "text": "中立派：均衡仓位。", "round": 1},
            ],
        },
    }
    task.update(over)
    return task


@pytest.fixture()
def client():
    server_mod._SESSIONS.clear()
    server_mod._TASKS.clear()
    server_mod._SESSIONS[TOKEN] = {
        "llm": None, "history": [],
        "created_at": datetime.now(), "last_active": datetime.now(),
    }
    with TestClient(server_mod.app) as c:
        yield c
    server_mod._SESSIONS.clear()
    server_mod._TASKS.clear()


def _seed(client, task):
    server_mod._TASKS[TASK_ID] = task
    return client


# ---------- 1. md 导出：header 契约 ----------

def test_md_export_headers_and_filename(client):
    _seed(client, _mk_task())
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/markdown; charset=utf-8"
    assert r.headers["content-disposition"] == \
        f'attachment; filename="600519-{TASK_ID}.md"'
    assert r.content.decode("utf-8").startswith("# 600519 分析报告")


def test_md_body_renders_all_sections(client):
    _seed(client, _mk_task())
    md = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"}).text
    # 决策（含 0.78 等数值与仓位建议；agreement 1.0 显示为 1）
    assert "## 最终决策" in md
    assert "- 操作建议: 买入" in md
    assert "- 置信度: 0.78" in md
    assert "**决策理由**：趋势与基本面共振" in md
    # 报告：空串 key 显示"未生成"，其余原样嵌入
    assert "### 市场技术面分析" in md
    assert "MA 呈多头排列" in md
    assert "### 基本面分析\n\n（未生成）" in md
    # 辩论：轮次分组 + 中英侧名映射
    assert "## 多空辩论" in md
    assert "### 第 1 轮" in md
    assert "**看涨**：多头论证：品牌壁垒深厚。" in md
    assert "## 风险辩论" in md
    assert "**保守**：保守派：建议轻仓止损。" in md


def test_md_low_confidence_flag(client):
    t = _mk_task()
    t["decision"]["confidence"] = 0.55
    t["decision"]["low_confidence_flag"] = True
    _seed(client, t)
    md = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"}).text
    assert "低置信度提示" in md


# ---------- 2. JSON 契约不变 ----------

def test_json_contract_unchanged_without_format(client):
    _seed(client, _mk_task())
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}")
    assert r.status_code == 200
    assert r.json() == {
        "ticker": "600519",
        "decision": _mk_task()["decision"],
        "reports": _mk_task()["reports"],
        "debate": _mk_task()["debate"],
    }


def test_json_for_other_format_values(client):
    """format 非 md（如 json/缺省值）→ 仍走旧 JSON，不误触文件流。"""
    _seed(client, _mk_task())
    for fmt in ("json", "pdf", ""):
        r = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": fmt})
        assert r.status_code == 200
        assert "ticker" in r.json()
        assert "content-disposition" not in r.headers


# ---------- 3. 鉴权 / 409 语义与 format 无关 ----------

def test_running_task_409_both_formats(client):
    _seed(client, _mk_task(status="running"))
    for params in ({}, {"format": "md"}):
        r = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params=params)
        assert r.status_code == 409
        assert r.json()["detail"] == "任务未完成: running"


def test_wrong_token_404(client):
    _seed(client, _mk_task())
    r = client.get(f"/api/report/ghost-token/{TASK_ID}", params={"format": "md"})
    assert r.status_code == 404


# ---------- 4. 缺键容错（scheduler/旧任务字段不全） ----------

def test_md_tolerates_missing_keys(client):
    _seed(client, {"token": TOKEN, "status": "done", "ticker": "600519"})
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"})
    assert r.status_code == 200
    md = r.text
    assert "（无结构化决策数据）" in md
    assert "（未生成）" in md
    assert "（无辩论记录）" in md


# ---------- 5. 文件名消毒（header 注入防护） ----------

def test_md_filename_sanitized(client):
    _seed(client, _mk_task(ticker="600519\r\nX-Evil: 1中文名"))
    r = client.get(f"/api/report/{TOKEN}/{TASK_ID}", params={"format": "md"})
    assert r.status_code == 200
    cd = r.headers["content-disposition"]
    fname = cd.split('filename="')[1].rstrip('"')
    assert all(ord(c) < 128 and c not in '\r\n"\\' for c in fname)
    assert fname.endswith(".md")
    assert "600519" in fname and TASK_ID in fname
