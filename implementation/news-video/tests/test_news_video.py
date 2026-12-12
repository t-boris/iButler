from __future__ import annotations

import copy
import datetime as dt
import json
import os
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib import news_video


class NewsVideoValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.episode = news_video.make_demo_episode("daily", compact=True)

    def test_narration_script_understands_pause_markers(self) -> None:
        script = news_video._narration_script("Hello.[pause:0.5] Next line.[breath] Done.")
        self.assertEqual(
            [
                {"kind": "text", "text": "Hello."},
                {"kind": "pause", "seconds": 0.5},
                {"kind": "text", "text": "Next line."},
                {"kind": "pause", "seconds": 0.28},
                {"kind": "text", "text": "Done."},
            ],
            script,
        )

    def test_scene_theme_prefers_semantic_topic(self) -> None:
        scene = {
            "headline": "Fed minutes push rates higher",
            "body": "Markets are reacting to the new inflation read.",
            "visual": {"mode": "template"},
        }
        theme = news_video._scene_theme(scene)
        self.assertEqual("Markets / economy", theme["label"])
        self.assertEqual("chart", theme["icon"])

    def test_demo_is_strictly_valid(self) -> None:
        self.assertEqual([], news_video.validate_episode(self.episode, strict=True))

    def test_display_narration_strips_voice_markers(self) -> None:
        self.assertEqual(
            "Первое. Второе — и третье.",
            news_video._display_narration("Первое.[pause:0.28] Второе —[breath] и третье."),
        )

    def test_edge_rate_percent_maps_words_per_minute(self) -> None:
        self.assertEqual("+0%", news_video._edge_rate_percent(175))
        self.assertEqual("+20%", news_video._edge_rate_percent(210))
        self.assertEqual("-50%", news_video._edge_rate_percent(60))
        self.assertEqual("+50%", news_video._edge_rate_percent(400))

    def test_visual_points_must_be_short_strings(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["visual"]["points"] = [123]
        with self.assertRaisesRegex(news_video.ValidationError, "visual.points must be an array of strings"):
            news_video.validate_episode(broken, strict=True)
        broken["scenes"][1]["visual"]["points"] = ["x" * 91]
        with self.assertRaisesRegex(news_video.ValidationError, "at most 90 characters"):
            news_video.validate_episode(broken, strict=True)

    def test_visual_stat_requires_compact_value(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["visual"]["stat"] = {"label": "no value"}
        with self.assertRaisesRegex(news_video.ValidationError, "non-empty value"):
            news_video.validate_episode(broken, strict=True)
        broken["scenes"][1]["visual"]["stat"] = {"value": "x" * 17}
        with self.assertRaisesRegex(news_video.ValidationError, "at most 16 characters"):
            news_video.validate_episode(broken, strict=True)

    def test_episode_id_is_deterministic(self) -> None:
        first = news_video.deterministic_episode_id(self.episode)
        second = news_video.deterministic_episode_id(copy.deepcopy(self.episode))
        self.assertEqual(first, second)

    def test_factual_scene_requires_source(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["source_ids"] = []
        with self.assertRaisesRegex(news_video.ValidationError, "require at least one source"):
            news_video.validate_episode(broken, strict=True)

    def test_confirmed_scene_requires_primary_or_internal_source(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["sources"][0].pop("trust_tier", None)
        with self.assertRaisesRegex(news_video.ValidationError, "primary or internal source"):
            news_video.validate_episode(broken, strict=True)

    def test_unknown_source_is_rejected(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["source_ids"] = ["src-missing"]
        with self.assertRaisesRegex(news_video.ValidationError, "unknown source ids"):
            news_video.validate_episode(broken, strict=True)

    def test_veo_is_restricted_to_intro_outro(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["visual"] = {
            "mode": "veo",
            "veo_prompt": "Decorative particles, no text",
            "veo_duration": 4,
        }
        with self.assertRaisesRegex(news_video.ValidationError, "restricted to intro/outro"):
            news_video.validate_episode(broken, strict=True)

    def test_asset_cannot_escape_episode_directory(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["visual"] = {"mode": "image", "image_path": "../secret.png"}
        with tempfile.TemporaryDirectory() as temp:
            episode_path = Path(temp) / "episode.json"
            episode_path.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaisesRegex(news_video.ValidationError, "escapes the episode directory"):
                news_video.validate_episode(broken, episode_path=episode_path, strict=True)

    def test_non_finite_numbers_are_rejected(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["duration_hint"] = float("nan")
        with self.assertRaisesRegex(news_video.ValidationError, "non-finite"):
            news_video.validate_episode(broken, strict=True)

    def test_profile_total_narration_limit_is_enforced(self) -> None:
        broken = copy.deepcopy(self.episode)
        broken["scenes"][1]["kind"] = "context"
        broken["scenes"][1]["source_ids"] = []
        broken["scenes"][1]["status"] = "context"
        broken["scenes"][1]["duration_hint"] = 90
        extra = copy.deepcopy(broken["scenes"][1])
        extra["id"] = "context-2"
        extra["headline"] = "Extra context"
        extra["narration"] = "Neutral supporting context."
        extra["duration_hint"] = 90
        extra["source_ids"] = []
        extra["status"] = "context"
        extra["kind"] = "context"
        broken["scenes"].extend([extra, copy.deepcopy(extra)])
        with self.assertRaisesRegex(news_video.ValidationError, "limits estimated total narration"):
            news_video.validate_episode(broken, strict=True)

    def test_veo_plan_is_costed_but_makes_no_call(self) -> None:
        requests = news_video.veo_plan(
            self.episode,
            model="veo-3.1-fast-generate-preview",
            cost_per_second=0.10,
        )
        self.assertEqual(["intro", "outro"], [request.scene_id for request in requests])
        self.assertEqual(0.8, sum(request.estimated_cost_usd for request in requests))

    def test_veo_generation_requires_cost_approval_before_api(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            episode_path = Path(temp) / "episode.json"
            episode_path.write_text(json.dumps(self.episode), encoding="utf-8")
            with self.assertRaises(news_video.PaidAPIApprovalRequired):
                news_video.generate_veo_assets(
                    episode_path,
                    output_dir=Path(temp) / "run",
                    max_usd=0.0,
                    paid_api_approval=None,
                )

    def test_veo_pricing_uses_resolution_and_rejects_undercut(self) -> None:
        episode = copy.deepcopy(self.episode)
        episode["scenes"][0]["visual"]["veo_duration"] = 8
        episode["scenes"][0]["visual"]["veo_resolution"] = "4k"
        episode["scenes"][2]["visual"] = {"mode": "template"}
        requests = news_video.veo_plan(episode, model="veo-3.1-fast-generate-preview")
        self.assertEqual(2.4, requests[0].estimated_cost_usd)
        with self.assertRaisesRegex(news_video.ValidationError, "below the published"):
            news_video.veo_plan(
                episode,
                model="veo-3.1-fast-generate-preview",
                cost_per_second=0.10,
            )
        with self.assertRaisesRegex(news_video.ValidationError, "finite positive"):
            news_video.veo_plan(episode, cost_per_second=float("nan"))

    def test_nan_paid_cap_is_rejected_before_veo_api(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            episode_path = Path(temp) / "episode.json"
            episode_path.write_text(json.dumps(self.episode), encoding="utf-8")
            with self.assertRaises(news_video.PaidAPIApprovalRequired):
                news_video.generate_veo_assets(
                    episode_path,
                    output_dir=Path(temp) / "run",
                    max_usd=float("nan"),
                    paid_api_approval="user:test",
                )


class WeekdayConsistencyTests(unittest.TestCase):
    """A weekday spoken next to a date must match the calendar (owner report 2026-12-12)."""

    AS_OF = "2026-12-12T05:00:00-06:00"  # a Saturday in America/Chicago

    def episode_with(self, narration: str = "", *, headline: str | None = None, as_of: str | None = None) -> dict:
        episode = news_video.make_demo_episode("daily", compact=True)
        episode["as_of"] = as_of or self.AS_OF
        episode["window"] = {"from": "2026-12-11T05:00:00-06:00", "to": episode["as_of"]}
        if narration:
            episode["scenes"][0]["narration"] = narration
        if headline is not None:
            episode["scenes"][0]["headline"] = headline
        return episode

    def assert_rejected(self, episode: dict, *fragments: str) -> None:
        with self.assertRaises(news_video.ValidationError) as caught:
            news_video.validate_episode(episode, strict=True)
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))

    def assert_accepted(self, episode: dict) -> None:
        news_video.validate_episode(episode, strict=True)

    def test_real_2026_12_12_intro_is_rejected_with_the_right_weekday(self) -> None:
        episode = self.episode_with(
            "Доброе утро! Сегодня четверг, двенадцатое декабря. [pause:0.3] Погнали."
        )
        self.assert_rejected(episode, "scene intro", "четверг, двенадцатое декабря", "2026-12-12", "суббота")

    def test_real_2026_12_12_outro_genitive_is_rejected(self) -> None:
        episode = self.episode_with("На этом всё на утро четверга, двенадцатого декабря. [pause:0.3] Увидимся.")
        self.assert_rejected(episode, "четверга, двенадцатого декабря", "суббота")

    def test_real_2026_11_26_compound_ordinal_is_rejected(self) -> None:
        episode = self.episode_with(
            "Это главное к утру среды, двадцать шестого ноября.", as_of="2026-11-26T05:00:00-06:00"
        )
        self.assert_rejected(episode, "2026-11-26", "четверг")

    def test_correct_pairs_in_every_form_pass(self) -> None:
        for text in (
            "Доброе утро! Сегодня суббота, двенадцатое декабря.",
            "На этом всё на утро субботы, 12 декабря.",
            "В пятницу, 18-го декабря, сенат голосует.",
            "Во вторник, первого декабря, рынок вырос.",
            "В четверг, двадцать шестого ноября, был День благодарения.",
            "До понедельника 21 декабря осталось девять дней.",
            "Сегодня двенадцатое декабря, суббота.",
        ):
            with self.subTest(text=text):
                self.assert_accepted(self.episode_with(text))

    def test_markers_between_weekday_and_date_do_not_hide_a_slip(self) -> None:
        self.assert_rejected(self.episode_with("Сегодня четверг,[pause:0.2] двенадцатое декабря."), "суббота")

    def test_date_first_order_is_checked(self) -> None:
        self.assert_rejected(self.episode_with("Сегодня двенадцатое декабря, четверг."), "суббота")

    def test_year_boundary_resolves_to_the_nearest_year(self) -> None:
        self.assert_accepted(self.episode_with("В субботу, 2 января, вступит в силу закон."))
        self.assert_rejected(self.episode_with("В пятницу, 2 января, вступит в силу закон."), "2027-01-02", "суббота")

    def test_explicit_year_is_respected(self) -> None:
        self.assert_accepted(self.episode_with("Это случилось в пятницу, 13 ноября 2015 года."))

    def test_today_without_a_date_must_be_the_as_of_weekday(self) -> None:
        self.assert_rejected(self.episode_with("Доброе утро, сегодня пятница."), "today", "суббота")
        self.assert_accepted(self.episode_with("Доброе утро, сегодня суббота."))

    def test_weekday_without_a_date_is_not_checked(self) -> None:
        self.assert_accepted(self.episode_with("В среду ФРС объявит решение по ставке."))

    def test_visible_text_is_checked_but_sources_are_not(self) -> None:
        self.assert_rejected(self.episode_with(headline="Четверг, 12 декабря"), "суббота")
        episode = self.episode_with()
        episode["sources"][0]["title"] = "Четверг, 12 декабря: обзор"
        self.assert_accepted(episode)

    def test_non_russian_episode_is_skipped(self) -> None:
        episode = self.episode_with("Сегодня четверг, двенадцатое декабря.")
        episode["language"] = "en-US"
        self.assert_accepted(episode)


class NewsVideoRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._motion_temp = tempfile.TemporaryDirectory()
        self._original_motion_cache = news_video.MOTION_CACHE_DIR
        news_video.MOTION_CACHE_DIR = Path(self._motion_temp.name)

    def tearDown(self) -> None:
        news_video.MOTION_CACHE_DIR = self._original_motion_cache
        self._motion_temp.cleanup()

    def test_motion_style_follows_scene_theme(self) -> None:
        self.assertEqual("ocean", news_video._motion_style({"kind": "outro", "headline": "x"}))
        self.assertEqual("stars", news_video._motion_style({"kind": "finding", "headline": "Открытие в науке о космосе"}))
        self.assertEqual("smoke", news_video._motion_style({"kind": "story", "headline": "Война: новый удар по фронту"}))
        self.assertEqual("aurora", news_video._motion_style({"kind": "story", "headline": "Новая модель GPT вышла"}))

    def test_motion_loop_is_generated_and_cached(self) -> None:
        loop = news_video._ensure_motion_loop("aurora", width=360, height=640, fps=12)
        self.assertTrue(loop.is_file())
        self.assertGreaterEqual(news_video._duration(loop), news_video.MOTION_LOOP_SECONDS - 0.5)
        first_mtime = loop.stat().st_mtime_ns
        again = news_video._ensure_motion_loop("aurora", width=360, height=640, fps=12)
        self.assertEqual(first_mtime, again.stat().st_mtime_ns)
        with self.assertRaisesRegex(news_video.RenderError, "unknown motion style"):
            news_video._ensure_motion_loop("lava", width=360, height=640, fps=12)

    def test_overwrite_refuses_unowned_nonempty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            episode = news_video.make_demo_episode("daily", compact=True)
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode), encoding="utf-8")
            unrelated = root / "unrelated"
            unrelated.mkdir()
            sentinel = unrelated / "keep.txt"
            sentinel.write_text("do not delete", encoding="utf-8")
            with self.assertRaisesRegex(news_video.RenderError, "refusing to modify"):
                news_video.render_episode(
                    episode_path,
                    output_dir=unrelated,
                    tts="none",
                    overwrite=True,
                )
            self.assertEqual("do not delete", sentinel.read_text(encoding="utf-8"))

    def test_offline_caption_only_render_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            episode = news_video.make_demo_episode("daily", compact=True)
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
            run_dir = root / "run"
            first = news_video.render_episode(
                episode_path,
                output_dir=run_dir,
                tts="none",
            )
            self.assertEqual("rendered", first["status"])
            video = Path(first["video"])
            self.assertTrue(video.is_file())
            self.assertEqual(episode["episode_id"], json.loads((run_dir / "episode.json").read_text(encoding="utf-8"))["episode_id"])
            self.assertTrue((run_dir / "SUCCESS").is_file())
            self.assertTrue((run_dir / "captions.srt").is_file())
            self.assertTrue((run_dir / "credits.md").is_file())
            streams = first["media"]["streams"]
            video_stream = next(stream for stream in streams if stream["codec_type"] == "video")
            audio_stream = next(stream for stream in streams if stream["codec_type"] == "audio")
            self.assertEqual("h264", video_stream["codec_name"])
            self.assertEqual((640, 360), (video_stream["width"], video_stream["height"]))
            self.assertEqual("aac", audio_stream["codec_name"])
            self.assertGreater(first["duration_seconds"], 3.0)

            second = news_video.render_episode(
                episode_path,
                output_dir=run_dir,
                tts="none",
            )
            self.assertEqual(first["sha256"], second["sha256"])

            changed = copy.deepcopy(episode)
            changed["scenes"][1]["headline"] = "Changed content with the same episode id"
            changed_path = root / "changed.json"
            changed_path.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(news_video.RenderError, "different content"):
                news_video.render_episode(changed_path, output_dir=run_dir, tts="none")

    def test_overwrite_preserves_generated_veo_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            episode = news_video.make_demo_episode("daily", compact=True)
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
            run_dir = root / "run"
            first = news_video.render_episode(
                episode_path,
                output_dir=run_dir,
                tts="none",
            )
            video = Path(first["video"])
            assets_dir = run_dir / "assets" / "veo"
            assets_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(video, assets_dir / "intro.mp4")
            shutil.copy2(video, assets_dir / "outro.mp4")

            rerendered = news_video.render_episode(
                episode_path,
                output_dir=run_dir,
                tts="none",
                overwrite=True,
            )
            self.assertTrue((assets_dir / "intro.mp4").is_file())
            self.assertTrue((assets_dir / "outro.mp4").is_file())
            self.assertFalse(any("Veo asset absent" in warning for warning in rerendered["warnings"]))

    def test_diagram_validation_catches_malformed_specs(self) -> None:
        broken = news_video.make_demo_episode("daily", compact=True)
        visual = broken["scenes"][1]["visual"]
        visual["diagram"] = {"type": "sparkline"}
        with self.assertRaisesRegex(news_video.ValidationError, "diagram.type"):
            news_video.validate_episode(broken, strict=True)
        visual["diagram"] = {"type": "bars", "items": [{"label": "one", "value": 1.0}]}
        with self.assertRaisesRegex(news_video.ValidationError, "array of 2-6"):
            news_video.validate_episode(broken, strict=True)
        visual["diagram"] = {"type": "line", "points": [{"label": "a", "value": 1.0}, {"label": "b", "value": "x"}]}
        with self.assertRaisesRegex(news_video.ValidationError, "finite number"):
            news_video.validate_episode(broken, strict=True)
        visual["diagram"] = {"type": "compare", "left": {"title": "A", "items": ["one"]}, "right": {"title": ""}}
        with self.assertRaisesRegex(news_video.ValidationError, "right needs a non-empty title"):
            news_video.validate_episode(broken, strict=True)
        visual["diagram"] = {
            "type": "bars",
            "unit": "%",
            "items": [{"label": "Fable 5", "value": 8}, {"label": "Kimi K3", "value": 6}],
        }
        self.assertEqual([], news_video.validate_episode(broken, strict=True))

    def test_all_diagram_types_render_cards(self) -> None:
        episode = news_video.make_demo_episode("daily", compact=True)
        diagrams = [
            {"type": "bars", "unit": "%", "items": [{"label": "Nvidia", "value": -2.4}, {"label": "Kioxia", "value": -14.0}, {"label": "Micron", "value": -6.1}]},
            {"type": "line", "unit": "%", "points": [{"label": "апр", "value": 74}, {"label": "май", "value": 72}, {"label": "июн", "value": 71}, {"label": "июл", "value": 66}]},
            {"type": "donut", "items": [{"label": "Copilot", "value": 51}, {"label": "Cursor", "value": 27}, {"label": "прочие", "value": 22}]},
            {"type": "timeline", "steps": [{"label": "16 июля", "detail": "релиз Kimi K3"}, {"label": "27 июля", "detail": "обещаны полные веса"}]},
            {"type": "flow", "steps": [{"label": "Эксперимент"}, {"label": "Внедрение"}, {"label": "Измерение"}, {"label": "Фон"}]},
            {"type": "compare", "left": {"title": "Kimi K3", "items": ["терминал", "long-run"]}, "right": {"title": "Fable 5", "items": ["репозитории", "vision"]}},
        ]
        with tempfile.TemporaryDirectory() as temp:
            for index, diagram in enumerate(diagrams):
                scene = copy.deepcopy(episode["scenes"][1])
                scene["visual"]["diagram"] = diagram
                out = Path(temp) / f"card-{diagram['type']}.png"
                news_video.create_scene_card(episode, scene, episode_dir=Path(temp), out_path=out)
                self.assertGreater(out.stat().st_size, 5000, diagram["type"])

    def test_retention_keeps_three_and_preserves_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for i in range(5):
                run = root / f"run-{i}"
                run.mkdir()
                episode = {"episode_id": run.name, "coverage": {"inputs_checked": [f"Research/report-{i}.md"]}}
                (run / "episode.json").write_text(json.dumps(episode), encoding="utf-8")
                (run / "run.json").write_text(json.dumps({"episode_id": run.name}), encoding="utf-8")
                (run / "SUCCESS").write_text("ok", encoding="utf-8")
                os.utime(run / "SUCCESS", ns=(i + 1, i + 1))
            unrelated = root / "unrelated"
            unrelated.mkdir()
            (unrelated / "keep").write_text("keep", encoding="utf-8")
            with mock.patch.object(news_video, "RUNS_ROOT", root):
                with news_video._locked_run_dir(root / "run-0"):
                    news_video._prune_completed_runs(root / "run-4")
                    self.assertTrue((root / "run-0").exists())
                news_video._prune_completed_runs(root / "run-4")
                self.assertEqual(["run-2", "run-3", "run-4"], sorted(p.name for p in root.glob("run-*")))
                self.assertTrue((unrelated / "keep").exists())
                self.assertIn("Research/report-0.md", news_video.covered_research(runs_root=root))

    def test_covered_research_collects_reports_from_rendered_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            runs_root = Path(temp)
            run_dir = runs_root / "daily-2026-07-17-manual"
            run_dir.mkdir()
            (run_dir / "episode.json").write_text(
                json.dumps(
                    {
                        "coverage": {
                            "inputs_checked": [
                                "News/Daily Digests/2026-07-17-morning.md",
                                "Research/AI Generated Research/2026-07-17-kimi.md",
                                "Daily Notes/2026-07-17.md (раздел Events отсутствует)",
                            ]
                        },
                        "sources": [
                            {"id": "a", "title": "t", "url": "vault://Research/AI Generated Research/2026-07-17-stampcam.md"},
                            {"id": "b", "title": "t", "url": "https://example.com"},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (runs_root / "drafts").mkdir()
            (runs_root / "stray.txt").write_text("x", encoding="utf-8")
            covered = news_video.covered_research(days=14, runs_root=runs_root)
            self.assertEqual(
                [
                    "Research/AI Generated Research/2026-07-17-kimi.md",
                    "Research/AI Generated Research/2026-07-17-stampcam.md",
                ],
                covered,
            )
            self.assertEqual([], news_video.covered_research(days=14, runs_root=runs_root / "missing"))

    def test_lecture_profile_allows_long_chaptered_episodes(self) -> None:
        lecture = news_video.make_demo_episode("daily", compact=True)
        lecture["profile"] = "lecture"
        scene = copy.deepcopy(lecture["scenes"][1])
        lecture["scenes"] = [lecture["scenes"][0]]
        for index in range(20):
            chapter = copy.deepcopy(scene)
            chapter["id"] = f"chapter-{index:02d}"
            chapter["headline"] = f"Глава {index + 1}"
            chapter["narration"] = "Разбираем один тезис лекции подробно и с примерами из базы знаний."
            chapter["duration_hint"] = 45
            lecture["scenes"].append(chapter)
        lecture["episode_id"] = news_video.deterministic_episode_id(lecture)
        self.assertEqual([], news_video.validate_episode(lecture, strict=True))
        as_daily = copy.deepcopy(lecture)
        as_daily["profile"] = "daily"
        with self.assertRaisesRegex(news_video.ValidationError, "at most 10 factual scenes"):
            news_video.validate_episode(as_daily, strict=True)

    def test_edge_tts_failure_falls_back_to_macos_voice(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out_path = Path(temp) / "scene.wav"
            scene = {"id": "s1", "narration": "Тестовая фраза.", "duration_hint": 2.0}

            def fake_macos(text: str, path: Path, *, voice: str, rate: int, tempo: float) -> None:
                self.assertEqual(news_video.MACOS_FALLBACK_VOICE, voice)
                self.assertEqual(news_video.TTS_TEMPO, tempo)
                news_video._run([news_video.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                                 "sine=frequency=440:duration=1", str(path)])

            with mock.patch.object(news_video, "_tts_edge", side_effect=news_video.RenderError("offline")):
                with mock.patch.object(news_video, "_tts_macos", side_effect=fake_macos) as macos:
                    seconds, warnings = news_video.make_scene_audio(
                        scene,
                        out_path,
                        tts="edge",
                        voice=news_video.EDGE_TTS_DEFAULT_VOICE,
                        rate=175,
                        approval=None,
                        max_usd=None,
                    )
            macos.assert_called_once()
            self.assertTrue(out_path.is_file())
            self.assertGreaterEqual(seconds, 2.0)
            [fallback] = news_video.voice_fallbacks(warnings)
            self.assertEqual(f"macos {news_video.MACOS_FALLBACK_VOICE}", fallback["used"])

    def test_edge_tts_rejects_non_edge_voice_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(news_video.RenderError, "not an edge-tts voice"):
                news_video._tts_edge("Привет.", Path(temp) / "x.wav", voice="Milena", rate=175)

    def test_openai_tts_nan_cap_is_rejected_before_any_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            episode = news_video.make_demo_episode("daily", compact=True)
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode), encoding="utf-8")
            with mock.patch.object(news_video, "_run") as runner:
                with self.assertRaises(news_video.PaidAPIApprovalRequired):
                    news_video.render_episode(
                        episode_path,
                        output_dir=root / "run",
                        tts="openai",
                        max_usd=float("nan"),
                        paid_api_approval="user:test",
                    )
            runner.assert_not_called()

    def test_publish_is_approval_gated_quiet_hour_safe_and_idempotent(self) -> None:
        original_runs_root = news_video.RUNS_ROOT
        original_staging = news_video.OPENCLAW_MEDIA_STAGING
        try:
            with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"BUTLER_OWNER_TELEGRAM_ID": "900001"}):
                root = Path(temp)
                news_video.RUNS_ROOT = root / "runs"
                news_video.OPENCLAW_MEDIA_STAGING = root / "media-staging"
                episode = news_video.make_demo_episode("daily", compact=True)
                episode_path = root / "episode.json"
                episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
                run_dir = news_video.RUNS_ROOT / episode["episode_id"]
                news_video.render_episode(episode_path, output_dir=run_dir, tts="none")
                daytime = dt.datetime(2026, 7, 17, 15, 0, tzinfo=dt.timezone.utc)
                nighttime = dt.datetime(2026, 7, 18, 4, 0, tzinfo=dt.timezone.utc)

                with self.assertRaises(news_video.DeliveryApprovalRequired):
                    news_video.publish_run(run_dir, approval=None, now=daytime)
                with self.assertRaisesRegex(news_video.DeliveryApprovalRequired, "quiet hours"):
                    news_video.publish_run(run_dir, approval="user:test", now=nighttime)
                with self.assertRaisesRegex(news_video.DeliveryApprovalRequired, "approve-delivery"):
                    # The bypass never waives the approval requirement itself.
                    news_video.publish_run(run_dir, approval=None, allow_quiet_hours=True, now=nighttime)

                preview = news_video.publish_run(run_dir, approval=None, dry_run=True, now=nighttime)
                self.assertEqual("dry-run-no-delivery", preview["status"])
                self.assertFalse((run_dir / "publish" / "telegram.json").exists())

                ok = subprocess.CompletedProcess([], 0, stdout='{"ok":true}', stderr="")
                with mock.patch.object(news_video, "_verify_final"), mock.patch.object(news_video, "_run", side_effect=[ok, ok]) as runner:
                    receipt = news_video.publish_run(
                        run_dir,
                        approval="cron:news-video-morning (Boris scheduled 05:00 delivery)",
                        allow_quiet_hours=True,
                        now=nighttime,
                    )
                self.assertEqual("published", receipt["status"])
                self.assertTrue(receipt["quiet_hours_bypassed"])
                self.assertEqual(2, runner.call_count)

                with mock.patch.object(news_video, "_verify_final"), mock.patch.object(news_video, "_run") as duplicate_runner:
                    duplicate = news_video.publish_run(
                        run_dir,
                        approval="cron:news-video-morning",
                        now=daytime,
                    )
                self.assertEqual("published", duplicate["status"])
                duplicate_runner.assert_not_called()
                self.assertFalse((root / "media-staging" / episode["episode_id"]).exists())
        finally:
            news_video.RUNS_ROOT = original_runs_root
            news_video.OPENCLAW_MEDIA_STAGING = original_staging


class LandscapeFormatTests(unittest.TestCase):
    """Bamberg News is watched on a TV: 16:9 frame, real-time speech, a media
    window that shows maps whole and changes its picture (Boris 2026-08-01)."""

    def test_format_and_tempo_follow_the_profile(self) -> None:
        self.assertEqual((1920, 1080, 30), news_video.episode_format({"profile": "daily"}))
        self.assertEqual((1920, 1080, 30), news_video.episode_format({"profile": "bamberg-daily"}))
        self.assertEqual(news_video.TTS_TEMPO, news_video.episode_tempo({"profile": "daily"}))
        self.assertEqual(1.0, news_video.episode_tempo({"profile": "bamberg-daily"}))

    def test_episode_overrides_beat_profile_defaults(self) -> None:
        episode = {"profile": "bamberg-daily", "format": {"width": 1280, "height": 720, "fps": 25}}
        self.assertEqual((1280, 720, 25), news_video.episode_format(episode))
        self.assertEqual(1.15, news_video.episode_tempo({"profile": "daily", "audio": {"tempo": 1.15}}))
        # Out of range values fall back to the profile instead of breaking audio.
        self.assertEqual(1.0, news_video.episode_tempo({"profile": "bamberg-daily", "audio": {"tempo": 9}}))

    def test_landscape_blocks_do_not_overlap(self) -> None:
        layout = news_video._card_layout(1920, 1080)
        self.assertTrue(layout.landscape)
        self.assertLess(layout.text_right, layout.stage[0], "text column must clear the media window")
        self.assertLess(layout.stage[3], layout.chips_y, "source chips sit below the media window")
        self.assertLess(layout.chips_y + 40, layout.caption_box[1], "chips must clear the caption band")
        self.assertLess(layout.caption_box[3], layout.footer_y)
        for value in (layout.stage[0], layout.stage[1], layout.stage[2], layout.stage[3]):
            self.assertEqual(0, value % 2, "media window doubles as an encoder frame size")
        wave_x, wave_y, _wave_w, wave_h = news_video._caption_wave_geometry(1920, 1080)
        self.assertGreater(wave_x, layout.caption_box[0])
        self.assertGreater(wave_y, layout.caption_box[1])
        self.assertLess(wave_y + wave_h, layout.caption_box[3])

    def test_landscape_card_renders_at_frame_size(self) -> None:
        from PIL import Image

        episode = news_video.make_demo_episode("bamberg-daily", compact=True)
        self.assertGreater(episode["format"]["width"], episode["format"]["height"])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "card.png"
            for scene in episode["scenes"]:
                for kwargs in ({"overlay_only": False}, {"overlay_only": True}, {"background": "transparent"}):
                    news_video.create_scene_card(episode, scene, episode_dir=Path(temp), out_path=out, **kwargs)
                    with Image.open(out) as image:
                        self.assertEqual((episode["format"]["width"], episode["format"]["height"]), image.size)

    def test_slide_plan_fills_the_scene_without_flicker(self) -> None:
        slides, seconds = news_video._slide_plan(3, 24.0)
        self.assertEqual(3, slides)
        timeline = slides * seconds - (slides - 1) * news_video.SLIDE_CROSSFADE_SECONDS
        self.assertAlmostEqual(24.0, timeline, places=3)
        self.assertGreaterEqual(seconds, news_video.MIN_SLIDE_SECONDS)
        # A short scene drops slides rather than flashing them.
        self.assertEqual(1, news_video._slide_plan(4, 3.0)[0])
        self.assertEqual(news_video.MAX_SLIDESHOW_IMAGES, news_video._slide_plan(9, 120.0)[0])

    def test_map_keeps_the_window_but_a_decorative_photo_yields_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "assets" / "maps").mkdir(parents=True)
            (root / "assets" / "broll").mkdir(parents=True)
            map_path = root / "assets" / "maps" / "street.jpg"
            photo_path = root / "assets" / "broll" / "city.jpg"
            for path in (map_path, photo_path):
                path.write_bytes(b"stub")

            map_scene = {"id": "m", "visual": {"mode": "broll", "broll_path": "assets/maps/street.jpg"}}
            assets, fit, in_window = news_video._landscape_media_plan(map_scene, root)
            self.assertEqual([map_path], assets)
            self.assertEqual("contain", fit, "a cropped map is useless")
            self.assertTrue(in_window)

            charted = {
                "id": "c",
                "visual": {
                    "mode": "broll",
                    "broll_path": "assets/broll/city.jpg",
                    "diagram": {"type": "bars", "series": []},
                },
            }
            _assets, fit, in_window = news_video._landscape_media_plan(charted, root)
            self.assertEqual("cover", fit)
            self.assertFalse(in_window, "a real diagram outranks a decorative photo")

            # A map keeps its window even next to a diagram.
            charted["visual"]["broll_path"] = "assets/maps/street.jpg"
            _assets, fit, in_window = news_video._landscape_media_plan(charted, root)
            self.assertEqual("contain", fit)
            self.assertTrue(in_window)

    def test_short_panel_never_produces_an_invalid_diagram(self) -> None:
        from PIL import Image, ImageDraw

        canvas = Image.new("RGBA", (900, 400), (0, 0, 0, 255))
        draw = ImageDraw.Draw(canvas, "RGBA")
        weather = {
            "type": "weather",
            "current": {"temperature": 20.4, "condition": "облачно", "humidity": 79, "pressure": 1014, "wind": 7.2},
            "days": [{"label": "Сегодня", "min": 14, "max": 24}, {"label": "Вс", "min": 13, "max": 29}],
        }
        # The landscape side panel is wide but short; this used to raise.
        news_video._draw_diagram(draw, (20, 20, 860, 220), weather, (93, 225, 255), 1.0)

    def test_slideshow_and_fit_are_validated(self) -> None:
        episode = news_video.make_demo_episode("bamberg-daily", compact=True)
        scene = next(scene for scene in episode["scenes"] if scene["kind"] == "story")
        scene["visual"]["mode"] = "broll"
        scene["visual"]["broll_path"] = "a.jpg"
        scene["visual"]["broll_paths"] = ["a.jpg", "b.jpg"]
        with self.assertRaisesRegex(news_video.ValidationError, "not both"):
            news_video.validate_episode(episode, strict=True)

        scene["visual"].pop("broll_path")
        scene["visual"]["broll_paths"] = [f"{index}.jpg" for index in range(5)]
        with self.assertRaisesRegex(news_video.ValidationError, "at most 4 images"):
            news_video.validate_episode(episode, strict=True)

        scene["visual"]["broll_paths"] = ["a.jpg", "b.mp4"]
        with self.assertRaisesRegex(news_video.ValidationError, "stills only"):
            news_video.validate_episode(episode, strict=True)

        scene["visual"]["broll_paths"] = ["a.jpg", "b.jpg"]
        scene["visual"]["fit"] = "stretch"
        with self.assertRaisesRegex(news_video.ValidationError, "visual.fit"):
            news_video.validate_episode(episode, strict=True)

        scene["visual"]["fit"] = "contain"
        episode["audio"] = {"tempo": 4}
        with self.assertRaisesRegex(news_video.ValidationError, "audio.tempo"):
            news_video.validate_episode(episode, strict=True)


class SceneAudioTimelineTests(unittest.TestCase):
    """BUG-014: narration shorter than its scene plus a stream-copy concat stretched one audio packet per scene;
    Apple's player then dropped sound from the third minute and went silent by the sixth (measured 2026-11-02)."""

    def _clip_inputs(self, root: Path, audio_seconds: float) -> tuple[Path, Path]:
        card, audio = root / "card.png", root / "voice.wav"
        subprocess.run(
            [news_video.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=160x90", "-frames:v", "1", str(card)],
            check=True,
        )
        subprocess.run(
            [news_video.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:r=48000", "-t", f"{audio_seconds:.3f}", str(audio)],
            check=True,
        )
        return card, audio

    def _durations(self, path: Path) -> dict[str, float]:
        out = subprocess.run(
            [news_video.FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "csv=p=0", str(path)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return {
            kind: float(value)
            for kind, value in (line.strip().strip(",").split(",")[:2] for line in out.splitlines() if "," in line)
        }

    def _audio_packets(self, path: Path) -> list[float]:
        out = subprocess.run(
            [news_video.FFPROBE, "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=duration_time", "-of", "csv=p=0", str(path)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return [float(line.strip().strip(",")) for line in out.splitlines() if line.strip().strip(",")]

    def _old_style_scene(self, card: Path, audio: Path, out: Path) -> None:
        """The pre-fix encoder: narration is not padded, so the audio stops 0.4 s before the video."""
        subprocess.run(
            [
                news_video.FFMPEG, "-v", "error", "-y", "-loop", "1", "-framerate", "10", "-i", str(card),
                "-i", str(audio), "-t", "3.0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", str(out),
            ],
            check=True,
        )

    def test_a_scene_pads_short_narration_to_its_own_length(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            card, audio = self._clip_inputs(root, audio_seconds=2.6)
            scene = root / "scene.mp4"
            news_video._render_static_scene(card, audio, scene, duration=3.0, width=160, height=90, fps=10)
            streams = self._durations(scene)
            self.assertAlmostEqual(
                streams["audio"], streams["video"], delta=0.05, msg=f"audio must be as long as the video: {streams}"
            )

    def test_concat_re_anchors_audio_so_scenes_whose_audio_ends_early_still_tile_the_timeline(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            card, audio = self._clip_inputs(root, audio_seconds=2.6)
            scenes = []
            for index in range(3):
                scene = root / f"scene{index}.mp4"
                self._old_style_scene(card, audio, scene)
                scenes.append(scene)
            final = root / "final.mp4"
            news_video._concat_scenes(scenes, final)
            packets = self._audio_packets(final)
            self.assertLessEqual(max(packets), news_video.AUDIO_PACKET_SECONDS * 1.5)
            # 3 x 2.6 s of narration is 366 packets; the two 0.4 s gaps between scenes must be filled with real
            # silence packets (a copy concat leaves 366 packets, two of them stretched by 0.4 s).
            self.assertGreaterEqual(len(packets), 400, f"{len(packets)} packets: the gaps were not filled")
            streams = self._durations(final)
            self.assertAlmostEqual(streams["video"], 9.0, delta=0.05)
            self.assertGreaterEqual(streams["audio"], 8.55, msg=str(streams))  # ends with the last narration

    def test_timeline_check_refuses_a_stretched_packet_and_reads_rows_with_trailing_commas(self) -> None:
        regular = subprocess.CompletedProcess([], 0, stdout="0.000000,0.021333,\n0.021333,0.021333,\n", stderr="")
        stretched = subprocess.CompletedProcess([], 0, stdout="0.000000,0.021333,\n2.666667,0.333333,\n", stderr="")
        with mock.patch.object(news_video, "_run", return_value=regular):
            news_video._check_audio_timeline(Path("/synthetic.mp4"))
        with mock.patch.object(news_video, "_run", return_value=stretched):
            with self.assertRaisesRegex(news_video.RenderError, "2.67s lasts 0.333s"):
                news_video._check_audio_timeline(Path("/synthetic.mp4"))


class EditionSettingsTests(unittest.TestCase):
    """REQ-001 / I-2: One tracked news_video.py driving both Butler and Bamberg via edition.json."""

    NEWS_VIDEO_ROOT = Path(__file__).resolve().parents[1]
    BUTLER_EDITION = NEWS_VIDEO_ROOT / "edition.json"
    BAMBERG_EDITION = NEWS_VIDEO_ROOT.parent / "bamberg-news" / "edition.json"
    SCHEMA_PATH = NEWS_VIDEO_ROOT / "schemas" / "news-video-episode-v1.json"

    def test_unified_schema_covers_all_profiles_diagrams_and_item_value_types(self) -> None:
        schema = json.loads(self.SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            ["daily", "butler-daily", "bamberg-daily", "deep-research", "lecture"],
            schema["properties"]["profile"]["enum"],
        )
        diagram_props = schema["properties"]["scenes"]["items"]["properties"]["visual"]["properties"]["diagram"]["properties"]
        self.assertEqual(
            ["bars", "line", "donut", "timeline", "flow", "compare", "market", "weather"],
            diagram_props["type"]["enum"],
        )
        self.assertEqual(
            ["number", "string"],
            diagram_props["items"]["items"]["properties"]["value"]["type"],
        )

    def test_load_edition_settings_for_butler_and_bamberg_and_resolution_order(self) -> None:
        butler = news_video.load_edition_settings(self.BUTLER_EDITION)
        bamberg = news_video.load_edition_settings(self.BAMBERG_EDITION)

        self.assertEqual("news-video-edition/v1", butler["schema_version"])
        self.assertEqual("butler", butler["edition_id"])
        self.assertEqual("butler", butler["persona"])
        self.assertEqual("butler-daily", butler["default_profile"])
        self.assertEqual("AI BUTLER", butler["branding"]["badge"])
        self.assertEqual("Butler News", butler["notify_label"])
        self.assertEqual("America/Chicago", butler["timezone"])
        self.assertEqual("openai", butler["tts"]["default_provider"])
        self.assertEqual("cedar", butler["tts"]["default_voice"])
        self.assertEqual(1.3, butler["tts"]["tempo"])
        self.assertTrue(butler["output_routing"]["telegram_delivery"])

        self.assertEqual("news-video-edition/v1", bamberg["schema_version"])
        self.assertEqual("bamberg-news", bamberg["edition_id"])
        self.assertEqual("bamberg-news", bamberg["persona"])
        self.assertEqual("bamberg-daily", bamberg["default_profile"])
        self.assertEqual("BAMBERG NEWS", bamberg["branding"]["badge"])
        self.assertEqual("Bamberg News", bamberg["notify_label"])
        self.assertEqual("Europe/Berlin", bamberg["timezone"])
        self.assertEqual("edge", bamberg["tts"]["default_provider"])
        self.assertEqual("ru-RU-DmitryNeural", bamberg["tts"]["default_voice"])
        self.assertEqual(["edge", "macos", "none"], bamberg["tts"]["allowed_providers"])
        self.assertEqual(1.0, bamberg["tts"]["tempo"])
        self.assertEqual(175, bamberg["tts"]["rate"])
        self.assertFalse(bamberg["output_routing"]["telegram_delivery"])
        self.assertEqual("public", bamberg["output_routing"]["youtube_privacy"])

        # Resolution order: env var and workspace override default sibling.
        with mock.patch.dict(os.environ, {"BUTLER_NEWS_VIDEO_EDITION": str(self.BAMBERG_EDITION)}):
            from_env = news_video.load_edition_settings()
        self.assertEqual("bamberg-news", from_env["edition_id"])

        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp)
            (ws / "edition.json").write_text(self.BAMBERG_EDITION.read_text(encoding="utf-8"), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("BUTLER_NEWS_VIDEO_EDITION", None)
                from_ws = news_video.load_edition_settings(workspace=ws)
            self.assertEqual("bamberg-news", from_ws["edition_id"])

        # Missing required fields fail closed.
        with self.assertRaisesRegex(news_video.ValidationError, "missing required field"):
            news_video.load_edition_settings({"edition_id": "broken"})
        with self.assertRaisesRegex(news_video.ValidationError, "allowed_providers"):
            news_video.load_edition_settings({
                "edition_id": "bad-tts",
                "persona": "bad-tts",
                "tts": {"default_provider": "openai", "allowed_providers": ["edge", "macos"]},
                "output_routing": {"telegram_delivery": False},
            })

    def test_authorize_narration_export_uses_edition_persona_and_preserves_legacy_signature(self) -> None:
        recorded: list[dict[str, object]] = []

        class FakeClient:
            def execute(self, kind, persona, target, params, key, principal=None, timeout=60):
                recorded.append({
                    "kind": kind,
                    "persona": persona,
                    "target": target,
                    "params": params,
                    "key": key,
                    "principal": principal,
                })
                return {"id": "op-1", "state": "succeeded"}

        fake_core = mock.Mock()
        fake_core.switched.side_effect = lambda name: name == "exports"
        fake_core.Client.side_effect = FakeClient

        episode = {
            "episode_id": "daily-2026-12-08-morning",
            "profile": "daily",
            "scenes": [{"id": "s1", "narration": "Доброе утро."}],
        }
        bamberg = news_video.load_edition_settings(self.BAMBERG_EDITION)
        butler = news_video.load_edition_settings(self.BUTLER_EDITION)

        with mock.patch.object(news_video, "_core_client", return_value=fake_core):
            # Explicit Bamberg edition works regardless of __file__ path.
            res_bamberg = news_video.authorize_narration_export(
                "edge", "ru-RU-DmitryNeural", episode, edition_settings=bamberg
            )
            self.assertEqual(("edge", "ru-RU-DmitryNeural", True, []), res_bamberg)

            # Explicit Butler edition authorizes OpenAI under persona=butler.
            res_butler = news_video.authorize_narration_export(
                "openai", "cedar", episode, edition_settings=butler
            )
            self.assertEqual(("openai", "cedar", False, []), res_butler)

            # Exact 3-positional-arg backward compatibility (butler-core/tests/test_narration_export.py).
            res_legacy = news_video.authorize_narration_export("openai", "cedar", episode)
            self.assertEqual(("openai", "cedar", False, []), res_legacy)

            # Bamberg episode profile resolves persona=bamberg-news even when edition_settings is omitted.
            bamberg_ep = {**episode, "episode_id": "bamberg-ep-1", "editorial_profile": "bamberg-news/v1"}
            res_inferred = news_video.authorize_narration_export("edge", "ru-RU-DmitryNeural", bamberg_ep)
            self.assertEqual(("edge", "ru-RU-DmitryNeural", True, []), res_inferred)

        self.assertEqual("export.narration.edge", recorded[0]["kind"])
        self.assertEqual(("bamberg-news", "agent:bamberg-news"), (recorded[0]["persona"], recorded[0]["principal"]))
        self.assertEqual("export.narration.openai", recorded[1]["kind"])
        self.assertEqual(("butler", "agent:butler"), (recorded[1]["persona"], recorded[1]["principal"]))
        self.assertEqual(("butler", "agent:butler"), (recorded[2]["persona"], recorded[2]["principal"]))
        self.assertEqual(("bamberg-news", "agent:bamberg-news"), (recorded[3]["persona"], recorded[3]["principal"]))

    def test_branding_tempo_tts_gate_notify_label_and_paths_follow_edition(self) -> None:
        butler = news_video.load_edition_settings(self.BUTLER_EDITION)
        bamberg = news_video.load_edition_settings(self.BAMBERG_EDITION)
        episode = news_video.make_demo_episode("daily", compact=True)
        episode.pop("branding", None)

        # Branding badge falls back to edition badge, while explicit episode branding wins.
        self.assertEqual("AI BUTLER", news_video._edition_badge(episode, edition_settings=butler))
        self.assertEqual("BAMBERG NEWS", news_video._edition_badge(episode, edition_settings=bamberg))
        branded = {**episode, "branding": {"badge": "CUSTOM"}}
        self.assertEqual("CUSTOM", news_video._edition_badge(branded, edition_settings=bamberg))

        # Tempo follows edition settings when episode.audio.tempo is absent.
        self.assertEqual(1.3, news_video.episode_tempo(episode, edition_settings=butler))
        self.assertEqual(1.0, news_video.episode_tempo(episode, edition_settings=bamberg))

        # resolve_run_dir honors workspace + edition.paths.runs_root.
        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp).resolve()
            resolved = news_video.resolve_run_dir(episode, edition_settings=bamberg, workspace=ws)
            self.assertEqual(ws / "runs" / "news-video" / episode["episode_id"], resolved)

            # Card renders cleanly with edition badge fallback.
            card_path = ws / "card.png"
            news_video.create_scene_card(
                episode, episode["scenes"][0], episode_dir=ws, out_path=card_path, edition_settings=bamberg
            )
            self.assertGreater(card_path.stat().st_size, 5000)

            # Allowed providers gate refuses OpenAI under Bamberg edition.
            episode_path = ws / "episode.json"
            episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(news_video.RenderError, "not allowed for edition 'bamberg-news'"):
                news_video.render_episode(
                    episode_path,
                    output_dir=ws / "run",
                    tts="openai",
                    paid_api_approval="user:test",
                    max_usd=1.0,
                    edition_settings=bamberg,
                )

            # Notify label follows edition_settings (Bamberg News vs Butler News).
            calls_log = ws / "notify.log"
            notifier = ws / "notify"
            notifier.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls_log}"\n', encoding="utf-8")
            notifier.chmod(0o755)
            warning = news_video._voice_fallback_warning("s1", "edge ru-RU-DmitryNeural", "edge en-US-AndrewMultilingualNeural", "1006")
            meta = {"episode_id": "ep-daily", "profile": "daily", "scene_count": 3, "warnings": [warning], "voice_fallbacks": news_video.voice_fallbacks([warning])}
            with mock.patch.object(news_video, "OWNER_NOTIFY", notifier):
                run_b = ws / "run-bamberg"
                run_u = ws / "run-butler"
                (run_b / "render").mkdir(parents=True)
                (run_u / "render").mkdir(parents=True)
                self.assertEqual("sent", news_video.notify_voice_degradation(run_b, meta, edition_settings=bamberg))
                self.assertEqual("sent", news_video.notify_voice_degradation(run_u, meta, edition_settings=butler))
            lines = calls_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines[0].startswith("[Bamberg News] ep-daily: ⚠️"), lines[0])
            self.assertTrue(lines[1].startswith("[Butler News] ep-daily: ⚠️"), lines[1])

    def test_output_routing_blocks_telegram_publish_for_bamberg_and_allows_butler(self) -> None:
        butler = news_video.load_edition_settings(self.BUTLER_EDITION)
        bamberg = news_video.load_edition_settings(self.BAMBERG_EDITION)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            episode = news_video.make_demo_episode("daily", compact=True)
            episode["scenes"] = episode["scenes"][:2]
            episode_path = root / "episode.json"
            episode_path.write_text(json.dumps(episode, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(news_video, "RUNS_ROOT", root / "runs"), \
                 mock.patch.object(news_video, "MOTION_CACHE_DIR", root / "motion"):
                run_dir = news_video.RUNS_ROOT / episode["episode_id"]
                news_video.render_episode(episode_path, output_dir=run_dir, tts="none", edition_settings=butler)

                with self.assertRaisesRegex(news_video.RenderError, "Telegram delivery is disabled for this edition"):
                    news_video.publish_run(
                        run_dir,
                        approval="user:test",
                        target="900001",
                        dry_run=True,
                        edition_settings=bamberg,
                    )

                preview = news_video.publish_run(
                    run_dir,
                    approval="user:test",
                    target="900001",
                    dry_run=True,
                    edition_settings=butler,
                )
                self.assertEqual("dry-run-no-delivery", preview["status"])

    def test_news_video_module_remains_standalone_without_sibling_imports(self) -> None:
        """butler-core/tests/test_narration_export.py copies news_video.py standalone into a temp dir."""
        import sys

        with tempfile.TemporaryDirectory() as temp:
            ws = Path(temp)
            (ws / "lib").mkdir()
            (ws / "lib" / "__init__.py").write_text("", encoding="utf-8")
            src = self.NEWS_VIDEO_ROOT / "lib" / "news_video.py"
            (ws / "lib" / "news_video.py").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            code = (
                "import json; from lib import news_video; "
                "cfg = news_video.load_edition_settings(); "
                "print(json.dumps({'edition_id': cfg['edition_id'], 'persona': news_video._narration_persona()}))"
            )
            env = {"PYTHONPATH": str(ws), "HOME": str(Path.home()), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=ws, check=False)
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual({"edition_id": "butler", "persona": "butler"}, json.loads(done.stdout))


if __name__ == "__main__":
    unittest.main()
