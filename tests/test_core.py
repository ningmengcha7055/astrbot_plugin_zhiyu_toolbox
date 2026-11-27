# -*- coding: utf-8 -*-
"""知喻工具箱自测：只测纯函数，不联网、不连真实 QQ、不改线上数据。

运行方式（在开发板上）：
docker exec astrbot python -m unittest discover \
  -s /AstrBot/data/plugins/astrbot_plugin_zhiyu_toolbox/tests -p "test_*.py"
"""

import os
import re
import sys
import time
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import main as zt  # noqa: E402


class TestToolboxCore(unittest.TestCase):
    def test_judge_verdict(self):
        """判定输出只认明确的 true/false，模糊内容交给备用裁判（返回 None）。"""
        cases = [
            ('{"reply": true}', True),
            ('{"reply": false}', False),
            ('{"reply": "不接"}', False),
            ('{"reply": "接"}', True),
            ('{"reply": "yes"}', True),
            ('{"reply": 0}', False),
            ("reply: false", False),
            ("reply：true", True),
            ("```json\n{\"reply\": false}\n```", False),
            ('{"foo": 1}', None),
            ("false", None),
            ("", None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(zt.ZhiyuToolbox._parse_judge_verdict(text), expected)

    def test_find_db_file(self):
        """自动挑最新、非空的 data*.db，跳过空文件和 .bak。"""
        with tempfile.TemporaryDirectory() as td:
            old = os.path.join(td, "data_v4.db")
            new = os.path.join(td, "data_v5.db")
            empty = os.path.join(td, "data_v6.db")
            bak = os.path.join(td, "data_v5.db.bak_20260101")
            for path, content in ((old, "old"), (new, "new"), (empty, ""), (bak, "bak")):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(content)
            now = time.time()
            os.utime(old, (now - 100, now - 100))
            os.utime(new, (now, now))
            os.utime(empty, (now + 100, now + 100))
            with patch.object(zt, "DATA", td):
                self.assertEqual(zt._find_db_file(), new)

    def test_recent_errors_only_today(self):
        """只数当天日志的 [ERRO]，昨天的不算；文件超过 64KB 也不漏。"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "astrbot.log")
            today = datetime.now(zt.CST).strftime("%Y-%m-%d")
            yesterday = (datetime.now(zt.CST) - timedelta(days=1)).strftime("%Y-%m-%d")
            lines = []
            for i in range(2000):
                lines.append(f"[{yesterday} 10:00:{i % 60:02d}.000] [Core] [INFO] old {i}")
            lines.append(f"[{yesterday} 23:59:59.999] [Core] [ERRO] old error")
            for i in range(3):
                lines.append(f"[{today} 09:00:{i:02d}.000] [Core] [ERRO] today error {i}")
            lines.append(f"[{today} 15:00:00.000] [Core] [INFO] tail")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            with patch.object(zt, "LOG_FILE", path):
                self.assertEqual(zt._recent_errors(), 3)

    def test_gap_sampling(self):
        """单群间隔：首次抽定后保持不变，重抽也落在设定区间内。"""
        plugin = zt.ZhiyuToolbox.__new__(zt.ZhiyuToolbox)
        plugin.config = {
            "group_gap_min_seconds": 10,
            "group_gap_max_seconds": 20,
        }
        for _ in range(100):
            value = plugin._gap_seconds_for("g1", {})
            self.assertGreaterEqual(value, 10)
            self.assertLessEqual(value, 20)
        wait = {}
        first = plugin._gap_seconds_for("g1", wait)
        second = plugin._gap_seconds_for("g1", wait)
        self.assertEqual(first, second)
        plugin._pick_next_gap("g1", wait)
        self.assertGreaterEqual(wait["g1"], 10)
        self.assertLessEqual(wait["g1"], 20)

    def test_text_card_has_single_total(self):
        """文字卡“总用量”只能出现一次。"""
        stats = {
            "now": datetime.now(zt.CST),
            "calls": 3,
            "total": 12345,
            "hit_rate": 50.0,
            "rpm": 1.2,
            "kinds": {"群聊": 1000, "私聊": 2000},
            "avg_kinds": {"群聊": 500, "私聊": 700},
            "kind_calls": {"群聊": 2, "私聊": 5},
        }
        data = {
            "has_sl": False,
            "system_uptime": "1天",
            "container_uptime": "1天",
            "astrbot_uptime": "1天",
            "stats": stats,
        }
        text = zt.format_card(data)
        self.assertEqual(text.count("总用量"), 1)

    def test_version_matches_metadata(self):
        """代码常量、metadata.yaml 两处版本号必须一致。"""
        meta_path = os.path.join(ROOT, "metadata.yaml")
        with open(meta_path, encoding="utf-8") as fh:
            content = fh.read()
        match = re.search(r"^version:\s*([^\s]+)", content, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1).strip("'\""), zt.PLUGIN_VERSION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
