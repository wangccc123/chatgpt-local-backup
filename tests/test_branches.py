import base64
import hashlib
import json
import re
import unittest

from backup_branches import render_branches


def node(parent, text, role="assistant", **kwargs):
    message = {"author": {"role": role}, "content": {"content_type": "text", "parts": [text]}}
    message.update(kwargs)
    return {"parent": parent, "message": message}


def data_from(page):
    match = re.search(r'<script id="data" type="application/json">(.*?)</script>', page, re.S)
    return json.loads(match.group(1))


class BranchTests(unittest.TestCase):
    def test_forks_through_hidden_nodes(self):
        mapping = {
            "root": {"message": None},
            "q": node("root", "怎么走？", "user"),
            "a": node("q", "乘地铁"),
            "tool": node("q", "PRIVATE tool payload", "tool"),
            "b": node("tool", "坐公交"),
            "new": node("root", "步行怎么走？", "user"),
            "c": node("new", "沿河走"),
            "system": node("b", "PRIVATE trailing system", "system"),
        }
        page = render_branches({"mapping": mapping, "current_node": "system"}, "问路")
        self.assertNotIn("PRIVATE", page)
        data = data_from(page)
        nodes = data["nodes"]
        self.assertEqual([nodes[i]["text"] for i in data["ends"]], ["乘地铁", "坐公交", "沿河走"])
        reply = nodes[data["current"]]
        self.assertEqual(reply["text"], "坐公交")
        self.assertEqual(reply["variant"], "重新生成 2/2")
        self.assertEqual(nodes[reply["parent"]]["variant"], "编辑提问 1/2")
        self.assertEqual(nodes[3]["variant"], "编辑提问 2/2")
        self.assertIn('href="../index.html"', page)

    def test_omit_internal_content(self):
        mapping = {
            "m": node(None, "问", "user", metadata={"attachments": [{"name": "表格.xlsx"}]}),
            "reply": node("m", "PRIVATE widget", metadata={
                "model_dil_v2": {"fallbackMarkdown": "可见回答"},
                "private": "PRIVATE metadata",
            }),
            "image": node("reply", "", "user", content={"content_type": "multimodal_text", "parts": [
                {"content_type": "image_asset_pointer", "asset_pointer": "PRIVATE pointer"},
                {"content_type": "audio_transcription", "text": "图片里有什么？"},
                {"content_type": "thoughts", "text": "PRIVATE"},
            ]}),
        }
        for i, fields in enumerate([
            {"channel": "analysis"}, {"recipient": "python"},
            {"metadata": {"is_visually_hidden_from_conversation": True}},
            {"metadata": {"is_thinking_preamble_message": True}},
            {"metadata": {"channel": "analysis"}}, {"metadata": {"is_reasoning": True}},
            {"content": {"content_type": "thoughts", "parts": ["PRIVATE"]}},
            {"content": {"content_type": "reasoning_recap", "text": "PRIVATE"}},
        ]):
            mapping[str(i)] = node("m", "PRIVATE", **fields)
        page = render_branches({"mapping": mapping}, "")
        self.assertNotIn("PRIVATE", page)
        self.assertEqual([item["text"] for item in data_from(page)["nodes"]], [
            "问\n〔附件 · 表格.xlsx〕", "可见回答", "〔图片〕\n图片里有什么？",
        ])

    def test_page_never_interprets_message_html(self):
        payload = '</script><script>alert("x")</script><img src="//evil.test/"> & 🐳'
        page = render_branches({"mapping": {"m": node(None, payload)}}, payload)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;/script&gt;", page)
        self.assertNotIn("innerHTML", page)
        self.assertEqual(data_from(page)["nodes"][0]["text"], payload)
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        self.assertEqual(len(scripts), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}'", page)
        self.assertIn("default-src 'none'", page)

    def test_no_quadratic_path_expansion_or_recursion(self):
        mapping = {str(i): node(str(i - 1), "共享消息") for i in reversed(range(3000))}
        for i in range(1000):
            mapping[f"leaf-{i}"] = node("2999", "结尾")
        page = render_branches({"mapping": mapping, "current_node": "2900"}, "长对话")
        data = data_from(page)
        self.assertEqual(page.count("共享消息"), 3000)
        self.assertEqual(len(data["ends"]), 1001)
        self.assertIn(data["current"], data["ends"])
        self.assertTrue(all(n["parent"] < i for i, n in enumerate(data["nodes"])))

    def test_partial_and_corrupt_graphs(self):
        for raw in ({}, {"mapping": []}, {"mapping": {"x": None}, "current_node": []}):
            self.assertEqual(data_from(render_branches(raw, ""))["ends"], [])
        mapping = {
            "a": node("b", "A"), "b": node("a", "B"), "c": node("c", "C"),
            "d": node("unknown", "D"), "e": node([], "E"), "f": {"message": []},
        }
        data = data_from(render_branches({"mapping": mapping}, "异常"))
        self.assertEqual(len(data["nodes"]), 5)
        self.assertTrue(all(n["parent"] < i for i, n in enumerate(data["nodes"])))

    def test_tool_generated_images_and_resolved_media(self):
        from backup_branches import _pointer_key
        key_id = _pointer_key("file-service://file-gen-999")
        mapping = {
            "u": node(None, "画一只猫", "user"),
            "t": {
                "parent": "u",
                "message": {
                    "author": {"role": "tool", "name": "image_gen.text2im"},
                    "content": {
                        "content_type": "multimodal_text",
                        "parts": [
                            {"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-gen-999", "width": 1024},
                            "PRIVATE tool text must not leak",
                        ],
                    },
                    "metadata": {},
                },
            },
        }
        # Without amap -> shows placeholder, never leaks tool text
        page_no_map = render_branches({"mapping": mapping, "current_node": "t"}, "画猫")
        self.assertNotIn("PRIVATE", page_no_map)
        nodes_no_map = data_from(page_no_map)["nodes"]
        self.assertEqual(len(nodes_no_map), 2)
        self.assertEqual(nodes_no_map[1]["role"], "assistant")
        self.assertIn("生成图片", nodes_no_map[1]["text"])

        # With amap -> resolves actual image filename + strict CSP with img-src 'self'
        page_with_map = render_branches(
            {"mapping": mapping, "current_node": "t"}, "画猫",
            amap={key_id: f"cat_{key_id}.png"}, assets_prefix="../../../assets/",
        )
        self.assertNotIn("PRIVATE", page_with_map)
        self.assertNotIn("<img", page_with_map)
        self.assertIn("img-src 'self' data:", page_with_map)
        parsed = data_from(page_with_map)
        self.assertEqual(parsed["assetsPrefix"], "../../../assets/")
        self.assertEqual(parsed["nodes"][1]["media"][0]["file"], f"cat_{key_id}.png")
        self.assertTrue(parsed["nodes"][1]["media"][0]["image"])


if __name__ == "__main__":
    unittest.main()
