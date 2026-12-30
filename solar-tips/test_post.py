import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import post


class WorkflowSafety(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.nxt = {"id": "E01", "audience": "everyday", "round": 1, "number": 1,
                    "file": "cards/test.jpg", "caption": "Tip #001\n\nTitle\n\nBody"}
        (self.root / "cards").mkdir()
        (self.root / self.nxt["file"]).write_bytes(b"test")
        self.state = str(self.root / "posted.json")
        self.pending = str(self.root / "next.json")
        post.save(self.pending, self.nxt)
        ctx = patch.multiple(post, HERE=str(self.root), STATE=self.state, NEXT=self.pending)
        ctx.start()
        self.addCleanup(ctx.stop)
        env = patch.dict(os.environ, {"IMAGE_BASE": "https://example.com/", "IG_USER_ID": post.EXPECTED_IG_ID, "DRY_RUN": "0"})
        env.start()
        self.addCleanup(env.stop)

    def test_render_reuses_pending(self):
        with patch.object(post, "load", wraps=post.load), patch.object(post.make_card, "render") as render:
            # data must be present for the current implementation
            post.save(str(self.root / "tips.json"), {"tips":[]})
            post.render()
            render.assert_not_called()

    def test_dry_run_never_calls_api(self):
        with patch.dict(os.environ, {"DRY_RUN":"1"}), patch.object(post, "call") as call:
            post.publish()
            call.assert_not_called()

    def test_existing_post_reconciled(self):
        with patch.object(post, "call", side_effect=[
            {"id":post.EXPECTED_IG_ID,"username":"circa.100"},
            {"data":[{"id":"1","caption":self.nxt["caption"],"permalink":"https://example.com/post","timestamp":"2026-11-25T12:00:00+0000"}]}
        ]) as call:
            post.publish()
            self.assertEqual(call.call_count,2)
            self.assertTrue(all(c.args[0]=="GET" for c in call.call_args_list))
        self.assertEqual(post.load(self.state,{})["posts"][0]["id"],"E01")
        self.assertEqual(post.load(self.state,{})["posts"][0]["date"],"2026-11-25")
        self.assertFalse(Path(self.pending).exists())

    def test_reconcile_only_never_creates_media(self):
        with patch.dict(os.environ, {"RECONCILE_ONLY":"1"}), patch.object(post,"call",side_effect=[
            {"id":post.EXPECTED_IG_ID,"username":"circa.100"},{"data":[]}
        ]) as call:
            with self.assertRaisesRegex(SystemExit,"nothing published"):
                post.publish()
            self.assertEqual(call.call_count,2)
            self.assertTrue(Path(self.pending).exists())

    def test_reconciliation_requires_timestamp(self):
        with patch.object(post,"call",side_effect=[
            {"id":post.EXPECTED_IG_ID,"username":"circa.100"},
            {"data":[{"id":"1","caption":self.nxt["caption"],"permalink":"https://example.com/post"}]}
        ]) as call:
            with self.assertRaisesRegex(SystemExit,"publication date unavailable"):
                post.publish()
            self.assertEqual(call.call_count,2)
            self.assertTrue(Path(self.pending).exists())

    def test_wrong_account_halts(self):
        with patch.object(post,"call", return_value={"id":post.EXPECTED_IG_ID,"username":"wrong"}):
            with self.assertRaises(SystemExit):
                post.publish()

    def test_container_timeout_never_publishes(self):
        def mock(method, path, params):
            if path == post.EXPECTED_IG_ID: return {"id":post.EXPECTED_IG_ID,"username":"circa.100"}
            if path == f"{post.EXPECTED_IG_ID}/media" and method == "GET": return {"data":[]}
            if path == f"{post.EXPECTED_IG_ID}/media" and method == "POST": return {"id":"container"}
            if path == "container": return {"status_code":"IN_PROGRESS"}
            self.fail("Unexpected publishing request: "+path)
        with patch.object(post,"call",side_effect=mock), patch.object(post.time,"sleep"), patch.object(post.urllib.request,"urlopen"):
            with self.assertRaisesRegex(SystemExit,"did not reach FINISHED"):
                post.publish()

    def test_missing_image_halts_before_creating_container(self):
        with patch.object(post,"call",side_effect=[{"id":post.EXPECTED_IG_ID,"username":"circa.100"},{"data":[]}]) as call, patch.object(post.time,"sleep"), patch.object(post.urllib.request,"urlopen",side_effect=OSError):
            with self.assertRaisesRegex(SystemExit,"publicly reachable"):
                post.publish()
            self.assertEqual(call.call_count,2)

    def test_unified_login_graph_endpoint_and_bearer_header(self):
        with patch.dict(os.environ, {"IG_TOKEN":"mock-token"}), patch.object(post.urllib.request, "urlopen") as u:
            u.return_value.__enter__.return_value.read.return_value=b'{"id":"17841462817581915","username":"circa.100"}'
            self.assertEqual(post.verify_account(), post.EXPECTED_IG_ID)
            req=u.call_args.args[0]
            self.assertTrue(req.full_url.startswith("https://graph.facebook.com/v24.0/17841462817581915?"))
            self.assertNotIn("mock-token",req.full_url)
            self.assertEqual(req.get_header("Authorization"),"Bearer mock-token")

    def test_wrong_configured_asset_halts_before_api(self):
        with patch.dict(os.environ, {"IG_USER_ID":"123"}), patch.object(post,"call") as call:
            with self.assertRaisesRegex(SystemExit,"authorized Circa100 Instagram asset"):
                post.verify_account()
            call.assert_not_called()

    def test_wrong_returned_asset_halts(self):
        with patch.object(post,"call",return_value={"id":"123","username":"circa.100"}):
            with self.assertRaises(SystemExit):
                post.verify_account()

    def test_uncertain_checkpoint_blocks_retry(self):
        self.nxt["publish_attempted"] = True
        post.save(self.pending, self.nxt)
        with patch.object(post, "call", side_effect=[
            {"id":post.EXPECTED_IG_ID,"username":"circa.100"}, {"data":[]}
        ]) as call:
            with self.assertRaisesRegex(SystemExit,"Previous publish outcome is uncertain"):
                post.publish()
            self.assertEqual(call.call_count,2)

    def test_read_only_healthcheck(self):
        with patch.object(post, "call", side_effect=[
            {"id":post.EXPECTED_IG_ID,"username":"circa.100"}, {"data":[]}
        ]) as call:
            post.healthcheck()
            self.assertTrue(all(c.args[0]=="GET" for c in call.call_args_list))
        self.assertTrue(Path(self.pending).exists())
