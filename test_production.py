"""Regression tests for editorial, ingestion, recovery and media contracts."""
import copy
import datetime as dt
import io
import json
import pathlib
import shutil
import tempfile
import types
import unittest
from unittest.mock import patch, Mock
import urllib.error
import wave

import article_parser
import audio_tools
import checkpoint
import discovery
import gamesforum_pipeline as p
import llm
import memory
import runtime
import sources
import speech


class ProductionTests(unittest.TestCase):
    def test_urls_preserve_article_identifiers(self):
        self.assertEqual(runtime.canonical_url("https://EXAMPLE.com/Article/?id=12&utm_source=x#top"),
                         "https://example.com/Article?id=12")
        self.assertNotEqual(runtime.canonical_url("https://e.test/?id=1"),
                            runtime.canonical_url("https://e.test/?id=2"))

    def test_article_metadata_beats_navigation_and_modified_date(self):
        body = "Actual mobile business reporting. " * 30
        page = '<meta property="article:section" content="Sponsored"><nav>Noise</nav><script type="application/ld+json">' + json.dumps({
            "@graph": [{"@type": "NewsArticle", "headline": "A real headline",
                        "author": {"@type": "Person", "name": "A. Reporter"},
                        "datePublished": "2026-10-01", "dateModified": "2026-10-13",
                        "articleBody": body}]}) + '</script><footer>Other stories</footer>'
        result = article_parser.extract(page, "https://e.test/article", p.strip_tags)
        self.assertEqual(result["published"], dt.date(2026, 10, 1))
        self.assertEqual(result["title"], "A real headline")
        self.assertEqual(result["text"], body.strip())
        self.assertEqual(result["author"], "A. Reporter")
        self.assertEqual(result["content_label"], "Sponsored")

    def test_meta_attributes_and_article_fallback(self):
        page = "<meta content='2026-10-12T03:00:00Z' property='article:published_time'>"
        page += "<meta content='Headline' property='og:title'><nav>Noise</nav>"
        page += "<article><h1>Headline</h1>" + "Evidence. " * 60 + "</article><footer>Noise</footer>"
        result = article_parser.extract(page, "https://e.test", p.strip_tags)
        self.assertEqual(result["published"], dt.date(2026, 10, 12))
        self.assertNotIn("Noise", result["text"])

    def test_atom_prefers_alternate_html_link(self):
        feed = '''<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Title</title>
          <link rel="self" href="https://e.test/api/1" type="application/atom+xml"/>
          <link rel="alternate" href="https://e.test/story?id=1&amp;utm_source=feed"/>
          <published>2026-10-12T00:00:00Z</published></entry></feed>'''
        with patch.object(sources, "http_get", return_value=feed):
            items = sources.from_rss({"name": "Atom", "urls": ["https://e.test/feed"]})
        self.assertEqual(items[0]["url"], "https://e.test/story?id=1")

    def test_full_text_in_feed_supplies_article_text(self):
        # gamigion.com: the page extractor can't read its short WordPress
        # posts, but content:encoded in the feed is the whole post.
        feed = """<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
          <title>Studio raises $49M</title><link>https://www.gamigion.com/studio-raises/</link>
          <pubDate>Fri, 16 Oct 2026 08:00:00 +0000</pubDate>
          <description>Short teaser.</description>
          <content:encoded><![CDATA[<p>The studio raised <b>$49M</b> to expand.</p><p>Second paragraph.</p>]]></content:encoded>
        </item></channel></rss>"""
        with patch.object(sources, "http_get", return_value=feed):
            plain = sources.from_rss({"name": "G", "urls": ["https://gamigion.com/feed"]})
            full = sources.from_rss({"name": "G", "urls": ["https://gamigion.com/feed"],
                                     "full_text_in_feed": True})
        self.assertNotIn("text", plain[0])
        self.assertIn("raised $49M to expand", full[0]["text"])
        self.assertIn("Second paragraph", full[0]["text"])
        self.assertNotIn("<p>", full[0]["text"])

    def test_html_listing_with_relative_links(self):
        # globalgamesforum.com (2026-12): article links are relative and have no leading slash.
        page = ('<a href="allarticles/ai-changing-game-studios">x</a> <a href="/allarticles/second-story-here">y</a>'
                '<a href="articles?page=2">more</a> <a href="allarticles/ai-changing-game-studios">dup</a>')
        src = {"name": "G", "urls": ["https://www.globalgamesforum.com/articles"],
               "link_pattern": r"/?(?:allarticles|industry-features)/[a-z0-9][a-z0-9\-.]{8,}"}
        with patch.object(sources, "http_get", return_value=page):
            items = sources.from_html(src)
        self.assertEqual([i["url"] for i in items],
                         ["https://www.globalgamesforum.com/allarticles/ai-changing-game-studios",
                          "https://www.globalgamesforum.com/allarticles/second-story-here"])

    def test_chunking_preserves_text_and_bounds_long_turns(self):
        text = "First sentence is spoken. " * 180
        turns = [{"speaker": "Dana", "text": text}, {"speaker": "Yoni", "text": "A short reply."}]
        chunks = audio_tools.chunks_for_turns(turns, 350)
        self.assertTrue(all(0 < len(c) <= 350 for c in chunks))
        restored = " ".join(line.split(": ", 1)[1] for c in chunks for line in c.splitlines())
        self.assertEqual(restored.split(), (text + "A short reply.").split())

    def test_audio_decoding_rejects_empty_wrong_rate_and_container(self):
        for pcm, mime in [(b"", "audio/L16"), (b"abc", "audio/L16"),
                          (b"abcd", "audio/L16;rate=44100"), (b"abcd", "audio/mpeg")]:
            with self.assertRaises(ValueError):
                audio_tools.decode_pcm(pcm, mime)
        buff = io.BytesIO()
        with wave.open(buff, "wb") as f:
            f.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            f.writeframes(b"\x00\x01" * 100)
        self.assertEqual(audio_tools.decode_pcm(buff.getvalue(), "audio/wav"), b"\x00\x01" * 100)

    def test_hebrew_speech_glossary_is_case_insensitive_and_does_not_mutate_script(self):
        original = [{"speaker": "Dana", "text": "Tamatem works across MENA with IAP."}]
        spoken = speech.prepare_turns(original, {"Tamatem": "טאמאטם", "MENA": "המזרח התיכון"})
        self.assertEqual(spoken[0]["text"], "טאמאטם works across המזרח התיכון with IAP.")
        self.assertEqual(original[0]["text"], "Tamatem works across MENA with IAP.")
        self.assertEqual(speech.untranslated_hebrew_terms(
            [{"text": "ה-IAP ירד, אבל MENA נשאר."}], "he"), ["MENA", "IAP"])

    def test_audio_cache_requires_content_voice_and_integrity(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(checkpoint, "CHECKPOINT_DIR", pathlib.Path(tmp)):
            first = p.audio_identity("Dana: hello")
            checkpoint.save_chunk("2026-10-13", 1, b"abcd", first)
            self.assertEqual(checkpoint.load_chunk("2026-10-13", 1, first), b"abcd")
            self.assertIsNone(checkpoint.load_chunk("2026-10-13", 1, p.audio_identity("Dana: changed")))
            with patch.object(p, "VOICE_A", "different"):
                self.assertIsNone(checkpoint.load_chunk("2026-10-13", 1, p.audio_identity("Dana: hello")))
            checkpoint._chunk_path("2026-10-13", 1).write_bytes(b"abce")
            self.assertIsNone(checkpoint.load_chunk("2026-10-13", 1, first))

    def test_api_ignores_thought_parts_and_accounts_tokens(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps({"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"thought": True, "text": "not JSON"}, {"text": '{"ok": true}'}]}}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}).encode()
        with patch.object(llm, "GEMINI_API_KEY", "secret-test"), patch.object(llm, "USAGE_LOG", {
                "input_tokens": 0, "output_tokens": 0}), patch("urllib.request.urlopen", return_value=response) as call:
            self.assertEqual(llm.gemini_json("x"), {"ok": True})
            self.assertEqual(llm.USAGE_LOG["input_tokens"], 5)
            self.assertNotIn("secret-test", call.call_args.args[0].full_url)

    def test_permanent_api_errors_do_not_retry(self):
        with patch.object(llm, "GEMINI_API_KEY", "test"), patch("urllib.request.urlopen",
                side_effect=urllib.error.HTTPError("https://api.test", 400, "invalid", {}, io.BytesIO())) as call:
            with self.assertRaises(urllib.error.HTTPError):
                llm.gemini_json("x")
            self.assertEqual(call.call_count, 1)

    def test_daily_quota_429_is_diagnosed_and_not_retried(self):
        body = json.dumps({"error": {"status": "RESOURCE_EXHAUSTED",
            "message": "Quota exceeded",
            "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaMetric": "generate_content_free_tier_requests_per_day",
                    "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}).encode()
        error = urllib.error.HTTPError("https://api.test", 429, "quota", {}, io.BytesIO(body))
        with patch.object(llm, "GEMINI_API_KEY", "test"), patch("urllib.request.urlopen",
                side_effect=error) as call, patch.object(llm, "retry_sleep") as sleep:
            with self.assertRaises(p.GeminiQuotaExhausted) as caught:
                llm.gemini_json("x")
            self.assertIn("requests_per_day", str(caught.exception))
            self.assertEqual(call.call_count, 1)
            sleep.assert_not_called()

    def test_free_tier_request_metric_without_daily_suffix_is_still_terminal(self):
        body = json.dumps({"error": {"status": "RESOURCE_EXHAUSTED",
            "message": "Quota exceeded for metric: generate_content_free_tier_requests, limit: 20",
            "details": []}}).encode()
        error = urllib.error.HTTPError("https://api.test", 429, "quota", {}, io.BytesIO(body))
        with patch.object(llm, "GEMINI_API_KEY", "test"), patch("urllib.request.urlopen",
                side_effect=error) as call, patch.object(llm, "retry_sleep") as sleep:
            with self.assertRaises(p.GeminiQuotaExhausted):
                llm.gemini_json("x")
            self.assertEqual(call.call_count, 1)
            sleep.assert_not_called()

    def test_retired_model_switches_to_googles_replacement(self):
        # The exact 404 a new project's key got on 2026-10-27.
        body = json.dumps({"error": {"status": "NOT_FOUND", "message":
            "This model models/gemini-2.5-flash is no longer available to new users. "
            "Please update your code to use models/gemini-3.8-flash for the latest features."}}).encode()
        retired = urllib.error.HTTPError("https://api.test", 404, "gone", {}, io.BytesIO(body))
        ok = Mock()
        ok.__enter__ = Mock(return_value=io.BytesIO(json.dumps({"candidates": [{"finishReason": "STOP",
            "content": {"parts": [{"text": "{\"a\": 1}"}]}}]}).encode()))
        ok.__exit__ = Mock(return_value=False)
        with patch.object(llm, "GEMINI_API_KEY", "test"), patch.dict(llm._MODEL_SWAPS, clear=True), \
                patch("urllib.request.urlopen", side_effect=[retired, ok]) as call, \
                patch.object(llm, "retry_sleep") as sleep:
            self.assertEqual(llm.gemini_json("x", tries=1, model="gemini-2.5-flash"), {"a": 1})
            self.assertIn("models/gemini-3.8-flash:", call.call_args_list[1].args[0].full_url)
            self.assertEqual(p.live_model("gemini-2.5-flash"), "gemini-3.8-flash")
            sleep.assert_not_called()

    def test_404_without_a_named_replacement_still_fails(self):
        error = urllib.error.HTTPError("https://api.test", 404, "gone", {},
                                       io.BytesIO(b'{"error": {"message": "not found"}}'))
        with patch.object(llm, "GEMINI_API_KEY", "test"), patch.dict(llm._MODEL_SWAPS, clear=True), \
                patch("urllib.request.urlopen", side_effect=error) as call:
            with self.assertRaises(urllib.error.HTTPError):
                llm.gemini_json("x", model="gemini-x")
            self.assertEqual(call.call_count, 1)

    def test_a_spent_daily_quota_moves_to_the_next_model_and_stays_there(self):
        seen = []
        def fake(prompt, schema, tries, timeout, model):
            seen.append(model)
            if model == "primary":
                raise p.GeminiQuotaExhausted("per day")
            return {"ok": model}
        with patch.object(llm, "gemini_json", side_effect=fake), patch.object(llm, "_QUOTA_SPENT", set()), \
                patch.object(llm, "QUOTA_FALLBACKS", ["second", "third"]):
            self.assertEqual(llm.call_model("x", {}, model="primary"), {**{"ok": "second"}, "_model": "second"})
            self.assertEqual(llm.call_model("y", {}, model="primary"), {**{"ok": "second"}, "_model": "second"})
        self.assertEqual(seen, ["primary", "second", "second"])

    def test_a_model_that_keeps_timing_out_is_skipped_for_the_rest_of_the_run(self):
        seen = []
        def fake(prompt, schema, tries, timeout, model):
            seen.append((model, tries))
            if model == "primary":
                raise TimeoutError("The read operation timed out")
            return {"ok": model}
        with patch.object(llm, "gemini_json", side_effect=fake), patch.object(llm, "_QUOTA_SPENT", set()), \
                patch.object(llm, "_UNHEALTHY", set()), patch.object(llm, "_MODEL_FAILS", {}), \
                patch.object(llm, "QUOTA_FALLBACKS", ["second"]):
            self.assertEqual(llm.call_model("a", {}, model="primary", tries=4), {**{"ok": "second"}, "_model": "second"})
            self.assertEqual(llm.call_model("b", {}, model="primary", tries=4), {**{"ok": "second"}, "_model": "second"})
            self.assertEqual(llm.call_model("c", {}, model="primary", tries=4), {**{"ok": "second"}, "_model": "second"})
        # two calls tried the primary (only twice each), then it was skipped
        self.assertEqual(seen, [("primary", 2), ("second", 4), ("primary", 2), ("second", 4), ("second", 4)])

    def test_the_last_model_keeps_its_error_and_all_its_tries(self):
        def fake(prompt, schema, tries, timeout, model):
            raise urllib.error.HTTPError("https://api.test", 503, "busy", {}, io.BytesIO())
        with patch.object(llm, "gemini_json", side_effect=fake) as call, patch.object(llm, "_QUOTA_SPENT", set()), \
                patch.object(llm, "_UNHEALTHY", set()), patch.object(llm, "_MODEL_FAILS", {}), \
                patch.object(llm, "QUOTA_FALLBACKS", ["second"]):
            with self.assertRaises(urllib.error.HTTPError):
                llm.call_model("x", {}, model="primary", tries=4)
        self.assertEqual([c.kwargs["tries"] for c in call.call_args_list], [2, 4])

    def test_a_budget_stop_is_not_mistaken_for_a_dead_model(self):
        def fake(prompt, schema, tries, timeout, model):
            raise RuntimeError("Insufficient run budget for retry")
        with patch.object(llm, "gemini_json", side_effect=fake) as call, patch.object(llm, "_QUOTA_SPENT", set()), \
                patch.object(llm, "_UNHEALTHY", set()), patch.object(llm, "_MODEL_FAILS", {}), \
                patch.object(llm, "QUOTA_FALLBACKS", ["second"]):
            with self.assertRaises(RuntimeError):
                llm.call_model("x", {}, model="primary")
        self.assertEqual(call.call_count, 1)

    def test_every_model_out_of_quota_raises_the_quota_error(self):
        def fake(prompt, schema, tries, timeout, model):
            raise p.GeminiQuotaExhausted("per day")
        with patch.object(llm, "gemini_json", side_effect=fake), patch.object(llm, "_QUOTA_SPENT", set()), \
                patch.object(llm, "QUOTA_FALLBACKS", ["second"]):
            with self.assertRaises(p.GeminiQuotaExhausted):
                llm.call_model("x", {}, model="primary")

    def test_retries_wait_minutes_not_seconds_and_are_capped(self):
        delays = [llm.retry_delay(503, n) for n in range(8)]
        self.assertEqual(delays[:4], [30, 60, 120, 240])
        self.assertEqual(max(delays), 300)
        self.assertEqual(llm.retry_delay(None, 0), llm.retry_delay(503, 0))

    def test_a_failed_filter_graph_falls_back_instead_of_losing_the_voiced_episode(self):
        # 2026-11-11: the full mix died with "Invalid data found when processing
        # input" after 14 minutes of paid speech. Each retry drops one nicety.
        tried = []
        def fake_run(cmd, **k):
            graph = " ".join(cmd)
            tried.append("atempo" in graph and "jingle" in graph and "full"
                         or "jingle" in graph and "no-tempo"
                         or "plain")
            if len(tried) < 3:
                return types.SimpleNamespace(returncode=183, stderr="Invalid data found when processing input")
            pathlib.Path(cmd[-1]).write_bytes(b"mp3")
            return types.SimpleNamespace(returncode=0, stderr="")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(p, "gemini_tts_chunk", return_value=b"\0\0" * 2400), \
                patch.object(p.runtime, "load_profile", return_value={"speech": {"tempo": 0.94}}), \
                patch.object(p, "ASSETS_DIR", pathlib.Path(tmp)), \
                patch.object(p.subprocess, "run", side_effect=fake_run):
            (pathlib.Path(tmp) / "jingle.m4a").write_bytes(b"j")
            mp3 = pathlib.Path(tmp) / "e.mp3"
            p.synthesize_audio([{"speaker": "Dana", "text": "שלום"}], pathlib.Path(tmp) / "e.wav", mp3)
            self.assertTrue(mp3.exists())
        self.assertEqual(tried, ["full", "no-tempo", "plain"])

    def test_every_ffmpeg_variant_failing_raises_with_the_reason(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(p, "gemini_tts_chunk", return_value=b"\0\0" * 2400), \
                patch.object(p.runtime, "load_profile", return_value={"speech": {"tempo": 1.0}}), \
                patch.object(p, "ASSETS_DIR", pathlib.Path(tmp)), \
                patch.object(p.subprocess, "run", return_value=types.SimpleNamespace(
                    returncode=183, stderr="Invalid data found when processing input")):
            with self.assertRaisesRegex(RuntimeError, "Invalid data found"):
                p.synthesize_audio([{"speaker": "Dana", "text": "שלום"}],
                                   pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")

    def test_speech_tempo_is_applied_and_bounded(self):
        captured = {}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(p, "gemini_tts_chunk", return_value=b"\0\0" * 2400), \
                patch.object(p.runtime, "load_profile", return_value={"speech": {"tempo": 0.94}}), \
                patch.object(p, "ASSETS_DIR", pathlib.Path(tmp)), \
                patch.object(p.subprocess, "run", side_effect=lambda cmd, **k: (
                    captured.setdefault("cmd", cmd), pathlib.Path(cmd[-1]).write_bytes(b"mp3"),
                    types.SimpleNamespace(returncode=0, stderr=""))[-1]):
            p.synthesize_audio([{"speaker": "Dana", "text": "שלום"}],
                               pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")
        self.assertIn("atempo=0.94,loudnorm", " ".join(captured["cmd"]))
        with patch.object(p.runtime, "load_profile", return_value={"speech": {"tempo": 0.5}}), \
                patch.object(p, "gemini_tts_chunk", return_value=b"\0\0"), \
                tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                p.synthesize_audio([{"speaker": "Dana", "text": "x"}],
                                   pathlib.Path(tmp) / "e.wav", pathlib.Path(tmp) / "e.mp3")

    def test_request_timeout_cannot_outlive_run_budget(self):
        with patch.object(llm, "_run_started", 100), patch.object(llm.time, "monotonic", return_value=155), \
                patch.object(llm, "RUN_DEADLINE_SEC", 60):
            self.assertEqual(llm.remaining_timeout(300), 5)
            with self.assertRaises(RuntimeError):
                llm.retry_sleep(10)

    def test_every_attempt_is_counted_and_a_spent_budget_skips_the_model(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(llm, "GEMINI_API_KEY", "k"), \
                patch.object(llm, "DAILY_BUDGET", 3), patch.object(llm, "QUOTA_FALLBACKS", ["second"]), \
                patch.object(llm, "_QUOTA_SPENT", set()), patch.object(llm, "_UNHEALTHY", set()):
            usage = pathlib.Path(tmp) / "usage.json"
            llm.configure(usage)
            llm.CALLS.clear()
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read.return_value = json.dumps({"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": '{"ok": true}'}]}}]}).encode()
            with patch("urllib.request.urlopen", return_value=response):
                for _ in range(3):
                    self.assertEqual(llm.call_model("x", {}, model="primary")["_model"], "primary")
                self.assertEqual(llm.budget_left("primary"), 0)
                self.assertEqual(llm.call_model("x", {}, model="primary")["_model"], "second")
                self.assertEqual(llm.call_model("x", {}, model="primary")["_model"], "second")
                self.assertEqual(llm.call_model("x", {}, model="primary")["_model"], "second")
                with self.assertRaises(llm.GeminiQuotaExhausted):
                    llm.call_model("x", {}, model="primary")
            self.assertEqual(dict(llm.CALLS), {"primary": 3, "second": 3})
            self.assertEqual(json.loads(usage.read_text())["calls"], {"primary": 3, "second": 3})
            # A later run on the same quota day starts from what was spent.
            llm.configure(usage)
            self.assertEqual(llm.used_today("primary"), 3)
            llm.configure(None)

    def _tts_ok(self, pcm=b"\0\0" * 100):
        import base64
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"inlineData": {"mimeType": "audio/L16;rate=24000",
                            "data": base64.b64encode(pcm).decode()}}]}}]}).encode()
        return response

    def test_speech_falls_back_to_the_second_model_when_the_first_is_gone(self):
        urls = []

        def fake(req, timeout=None):
            urls.append(req.full_url)
            if "primary-tts" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "gone", {}, io.BytesIO(b"model not found"))
            return self._tts_ok()

        with patch.object(llm, "GEMINI_API_KEY", "k"), patch.object(p, "GEMINI_API_KEY", "k"), \
                patch.object(p, "TTS_MODEL", "primary-tts"), patch.object(llm, "TTS_MODEL", "primary-tts"), \
                patch.object(p, "TTS_FALLBACK_MODEL", "fallback-tts"), \
                patch.dict(p._tts_state, {"fallback_used": False}), patch.dict(llm._MODEL_SWAPS, clear=True), \
                patch.object(p, "_retry_sleep"), patch("urllib.request.urlopen", side_effect=fake):
            self.assertEqual(p.gemini_tts_chunk("Dana: hi"), b"\0\0" * 100)
            self.assertIn("fallback-tts", urls[-1])
            p.gemini_tts_chunk("Dana: again")
            self.assertEqual(sum("primary-tts" in u for u in urls), 1)     # not retried for the rest of the run

    def test_speech_fallback_ignores_other_errors(self):
        with patch.object(p, "TTS_FALLBACK_MODEL", "fallback-tts"), patch.dict(p._tts_state, {"fallback_used": False}):
            self.assertFalse(p._switch_tts_model(503, "overloaded"))
            self.assertFalse(p._switch_tts_model(429, "per-minute rate limit"))
            self.assertTrue(p._switch_tts_model(429, "free tier requests per day exceeded"))

    def test_show_notes_put_the_hebrew_headline_over_each_source(self):
        articles = [{"title": "Rovio layoffs", "url": "https://e.test/a?x=1&y=2", "source": "G"},
                    {"title": "Take-Two Q2", "url": "https://e.test/b", "source": "MG",
                     "_also": [{"title": "Same story", "url": "https://e.test/c", "source": "PG"}]}]
        data = {"digest_summary": [{"title": "t", "key_takeaway": "משהו לבדוק"}], "kept": [0, 1],
                "segments": {"0": {"headline": "פיטורים ברוביו"}, "1": {"headline": "טייק-טו ברבעון"}}}
        notes = p.show_notes(articles, data)
        self.assertIn("<strong>פיטורים ברוביו</strong>", notes)
        self.assertIn("Rovio layoffs", notes)
        self.assertIn("x=1&amp;y=2", notes)
        self.assertIn("Same story", notes)
        self.assertLess(notes.index("פיטורים"), notes.index("Rovio layoffs"))

    def test_quota_day_follows_pacific_midnight(self):
        before = dt.datetime(2026, 11, 14, 7, 59, tzinfo=dt.timezone.utc)
        after = dt.datetime(2026, 11, 14, 8, 1, tzinfo=dt.timezone.utc)
        self.assertEqual(llm.quota_day(before), "2026-11-13")
        self.assertEqual(llm.quota_day(after), "2026-11-14")

    def test_hebrew_acronyms_are_translated_before_review(self):
        turns = [{"speaker": "Dana", "text": "ה-D2C עולה ב-MENA, ו-IAP יורד."}]
        fixed, n = speech.translate_hebrew_terms(turns, "he")
        self.assertEqual(n, 3)
        self.assertEqual(speech.untranslated_hebrew_terms(fixed, "he"), [])
        self.assertIn("במזרח התיכון", fixed[0]["text"])
        self.assertEqual(speech.translate_hebrew_terms(turns, "en"), (turns, 0))

    def test_memory_retry_replaces_same_date(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(memory, "MEMORY_FILE", pathlib.Path(tmp) / "memory.json"):
            memory.append_entry({"date": "2026-10-13", "title": "first"})
            memory.append_entry({"date": "2026-10-13", "title": "updated"})
            self.assertEqual(json.loads(memory.MEMORY_FILE.read_text()), [{"date": "2026-10-13", "title": "updated"}])

    def test_orphan_audio_is_not_publication(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p, "EPISODES", pathlib.Path(tmp)):
            (pathlib.Path(tmp) / "2026-10-12.mp3").write_bytes(b"partial")
            self.assertIsNone(p.episode_published_for(dt.date(2026, 10, 12)))
            (pathlib.Path(tmp) / "2026-10-12.json").write_text("{}")
            self.assertEqual(p.episode_published_for(dt.date(2026, 10, 12)), "2026-10-12")

    def test_profile_rejects_unknown_adapter_and_duplicate_sources(self):
        text = runtime.PROFILE_PATH.read_text()
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "profile.toml"
            path.write_text(text.replace('kind = "html"', 'kind = "typo"', 1))
            with self.assertRaisesRegex(ValueError, "kind"):
                runtime.load_profile(path)
            path.write_text(text.replace('name = "PocketGamer.biz"', 'name = "Gamesforum"', 1))
            with self.assertRaisesRegex(ValueError, "unique"):
                runtime.load_profile(path)

    def test_failed_atomic_write_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "state.json"
            runtime.atomic_write(path, "old")
            with patch.object(runtime.os, "replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    runtime.atomic_write(path, "new")
            self.assertEqual(path.read_text(), "old")
            self.assertEqual(len(list(path.parent.iterdir())), 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg tools unavailable")
    def test_real_audio_render_is_playable_mono_with_jingle(self):
        import math
        import struct
        pcm = b"".join(struct.pack("<h", int(2500 * math.sin(2 * math.pi * 200 * i / 24000)))
                       for i in range(48000))
        turns = [{"speaker": "Dana", "text": "Tamatem reported growth across MENA."},
                 {"speaker": "Yoni", "text": "Their report does not explain the cause."}]
        tts = Mock(return_value=pcm)
        with tempfile.TemporaryDirectory() as tmp, patch.object(p, "gemini_tts_chunk", tts):
            root = pathlib.Path(tmp)
            p.synthesize_audio(turns, root / "a.wav", root / "a.mp3")
            spoken_payload = "\n".join(call.args[0] for call in tts.call_args_list)
            self.assertIn("טאמאטם", spoken_payload)
            self.assertIn("המזרח התיכון וצפון אפריקה", spoken_payload)
            self.assertGreater(p.get_duration(root / "a.mp3"), 5)
            self.assertFalse((root / "a.part.mp3").exists())
            self.assertFalse((root / "a.wav").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
